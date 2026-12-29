from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from database import notifications, to_oid
from services.permissions import login_required

notifications_bp = Blueprint("notifications", __name__, url_prefix="/notifications")
IST = ZoneInfo("Asia/Kolkata")
MODULE_LABELS = {
    "events": "Events",
    "connect": "Campus Connect",
    "calendar": "Academic Calendar",
    "gate_pass": "Gate Pass",
    "complaints": "Complaints",
    "hall_booking": "Hall Booking",
    "latecomers": "Latecomers",
    "system": "System",
    "leave": "Leave & Permission",
    "attendance": "Attendance",
    "volunteer": "Volunteer Requests",
}


def _fmt(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d-%m-%Y %I:%M %p")


@notifications_bp.route("/", methods=["GET"])
@login_required
def list_notifications():
    user = g.current_user
    module_filter = request.args.get("module", "").strip()
    unread_only = request.args.get("unread", "") == "1"

    query = {"recipient_id": user["_id"]}
    if module_filter:
        query["module"] = module_filter
    if unread_only:
        query["is_read"] = False

    rows = list(notifications.find(query).sort("created_at", -1).limit(120))
    unread_total = notifications.count_documents({"recipient_id": user["_id"], "is_read": False})
    modules_present = sorted({m for m in notifications.distinct("module", {"recipient_id": user["_id"]}) if m})

    items = [
        {
            "id": str(n["_id"]),
            "title": n.get("title", ""),
            "message": n.get("message", ""),
            "module": n.get("module") or "system",
            "module_label": MODULE_LABELS.get(n.get("module") or "system", (n.get("module") or "System").replace("_", " ").title()),
            "when": _fmt(n["created_at"]),
            "is_read": bool(n.get("is_read", False)),
            "target_url": n.get("target_url") or "",
        }
        for n in rows
    ]
    return render_template(
        "modules/notifications.html",
        items=items,
        unread_total=unread_total,
        module_filter=module_filter,
        unread_only=unread_only,
        modules_present=modules_present,
        module_labels=MODULE_LABELS,
    )


@notifications_bp.route("/<notification_id>/open", methods=["POST"])
@login_required
def open_notification(notification_id):
    user = g.current_user
    try:
        oid = to_oid(notification_id)
    except ValueError:
        abort(404)
    item = notifications.find_one({"_id": oid, "recipient_id": user["_id"]})
    if item is None:
        abort(404)
    notifications.update_one({"_id": oid}, {"$set": {"is_read": True}})
    target = item.get("target_url") or url_for("notifications.list_notifications")
    if not target.startswith("/") or target.startswith("//"):
        target = url_for("notifications.list_notifications")
    return redirect(target)


@notifications_bp.route("/<notification_id>/read", methods=["POST"])
@login_required
def mark_read(notification_id):
    user = g.current_user
    try:
        oid = to_oid(notification_id)
    except ValueError:
        abort(404)
    notifications.update_one({"_id": oid, "recipient_id": user["_id"]}, {"$set": {"is_read": True}})
    return redirect(url_for("notifications.list_notifications"))


@notifications_bp.route("/mark-all-read", methods=["POST"])
@login_required
def mark_all_read():
    user = g.current_user
    notifications.update_many({"recipient_id": user["_id"], "is_read": False}, {"$set": {"is_read": True}})
    flash("All notifications marked as read.")
    return redirect(url_for("notifications.list_notifications"))


@notifications_bp.route("/clear-read", methods=["POST"])
@login_required
def clear_read():
    user = g.current_user
    notifications.delete_many({"recipient_id": user["_id"], "is_read": True})
    flash("Read notifications cleared.")
    return redirect(url_for("notifications.list_notifications"))
