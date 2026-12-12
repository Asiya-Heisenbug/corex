from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, g, redirect, render_template, request, url_for
from database import notifications, to_oid
from services.permissions import login_required

notifications_bp = Blueprint("notifications", __name__, url_prefix="/notifications")
IST = ZoneInfo("Asia/Kolkata")


def _fmt(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d/%m/%Y %I:%M %p")


@notifications_bp.route("/", methods=["GET"])
@login_required
def list_notifications():
    user = g.current_user
    rows = list(
        notifications.find({"recipient_id": user["_id"]})
        .sort("created_at", -1)
        .limit(100)
    )
    items = [
        {
            "id": str(n["_id"]),
            "title": n.get("title", ""),
            "message": n.get("message", ""),
            "when": _fmt(n["created_at"]),
            "is_read": n.get("is_read", False),
            "target_url": n.get("target_url") or "",
        }
        for n in rows
    ]
    notifications.update_many(
        {"recipient_id": user["_id"], "is_read": False},
        {"$set": {"is_read": True}},
    )
    return render_template("modules/notifications.html", items=items)


@notifications_bp.route("/<notification_id>/open", methods=["GET"])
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