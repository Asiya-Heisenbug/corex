from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from database import departments, leave_requests, users, to_oid
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, STUDENT, SUPER_ADMIN, login_required,
)

leave_bp = Blueprint("leave", __name__, url_prefix="/leave")
IST = ZoneInfo("Asia/Kolkata")
APPROVERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF)
LEAVE_TYPES = (
    ("leave", "Leave"),
    ("od", "On-Duty (OD)"),
    ("cl", "Casual Leave (CL)"),
    ("off_duty", "Off Duty"),
    ("permission", "Short-Duration Permission"),
)
ANNUAL_QUOTA = {"leave": 12, "cl": 12, "od": 15, "off_duty": 10, "permission": 24}


def _fmt(v):
    if not v:
        return "-"
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(IST).strftime("%d %b %Y")


def _can_approve(user, doc):
    if doc.get("applicant_id") == user["_id"]:
        return False
    role = user.get("role")
    if role in (SUPER_ADMIN, CAMPUS_ADMIN):
        return True
    if role == HOD and doc.get("department_id") == user.get("department_id"):
        return True
    if role == FACULTY_STAFF and doc.get("applicant_role") == STUDENT:
        return True
    return False


@leave_bp.route("/", methods=["GET"])
@login_required
def index():
    user = g.current_user
    role = user.get("role")
    is_approver = role in APPROVERS
    dept_map = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}

    # My leave & permission history
    my_docs = list(leave_requests.find({"applicant_id": user["_id"]}).sort("created_at", -1).limit(50))
    used_counts = {k: 0 for k, _ in LEAVE_TYPES}
    for d in my_docs:
        if d.get("status") == "approved" and d.get("leave_type") in used_counts:
            used_counts[d["leave_type"]] += 1

    balances = [
        {
            "type": lbl,
            "used": used_counts[k],
            "total": ANNUAL_QUOTA[k],
            "remaining": max(ANNUAL_QUOTA[k] - used_counts[k], 0),
        }
        for k, lbl in LEAVE_TYPES
    ]

    # Pending applications for approvers
    pending_apps = []
    if is_approver:
        p_query = {"status": "pending"}
        if role == HOD and user.get("department_id"):
            p_query["department_id"] = user["department_id"]
        elif role == FACULTY_STAFF:
            p_query["applicant_role"] = STUDENT
            if user.get("department_id"):
                p_query["department_id"] = user["department_id"]
        for doc in leave_requests.find(p_query).sort("created_at", 1).limit(50):
            if _can_approve(user, doc):
                pending_apps.append({
                    "id": str(doc["_id"]),
                    "applicant": doc.get("applicant_name", "-"),
                    "role": doc.get("applicant_role", "").replace("_", " ").title(),
                    "department": dept_map.get(doc.get("department_id"), "-"),
                    "type_label": dict(LEAVE_TYPES).get(doc.get("leave_type"), "Leave"),
                    "from_date": doc.get("from_date", "-"),
                    "to_date": doc.get("to_date", "-"),
                    "duration": doc.get("duration_note", ""),
                    "reason": doc.get("reason", ""),
                    "substitute": doc.get("substitute_name") or "-",
                })

    # Leave calendar (upcoming approved leaves)
    leave_cal = [
        {
            "applicant": d.get("applicant_name", "-"),
            "type_label": dict(LEAVE_TYPES).get(d.get("leave_type"), "Leave"),
            "from_date": d.get("from_date", "-"),
            "to_date": d.get("to_date", "-"),
            "department": dept_map.get(d.get("department_id"), "-"),
        }
        for d in leave_requests.find({"status": "approved"}).sort("from_date", -1).limit(15)
    ]

    faculty_list = (
        list(users.find({"role": {"$in": [FACULTY_STAFF, HOD]}, "is_active": True, "_id": {"$ne": user["_id"]}}, {"name": 1}).sort("name", 1))
        if role in (FACULTY_STAFF, HOD, EVENT_COORDINATOR) else []
    )

    my_history = [
        {
            "id": str(d["_id"]),
            "type_label": dict(LEAVE_TYPES).get(d.get("leave_type"), "Leave"),
            "leave_type": d.get("leave_type"),
            "from_date": d.get("from_date", "-"),
            "to_date": d.get("to_date", "-"),
            "duration": d.get("duration_note", ""),
            "reason": d.get("reason", ""),
            "substitute": d.get("substitute_name") or "-",
            "status": d.get("status", "pending"),
            "rejection_reason": d.get("rejection_reason", ""),
            "decided_by": d.get("decided_by_name") or "-",
        }
        for d in my_docs
    ]

    return render_template(
        "modules/leave.html",
        leave_types=LEAVE_TYPES,
        balances=balances,
        my_history=my_history,
        pending_apps=pending_apps,
        leave_cal=leave_cal,
        faculty_list=faculty_list,
        is_approver=is_approver,
    )


@leave_bp.route("/apply", methods=["POST"])
@login_required
def apply():
    user = g.current_user
    leave_type = request.form.get("leave_type", "leave").strip()
    from_date = request.form.get("from_date", "").strip()
    to_date = request.form.get("to_date", "").strip() or from_date
    duration_note = request.form.get("duration_note", "").strip()[:60]
    reason = request.form.get("reason", "").strip()[:400]
    sub_id_raw = request.form.get("substitute_id", "").strip()

    if leave_type not in dict(LEAVE_TYPES):
        flash("Invalid leave or permission type.")
        return redirect(url_for("leave.index"))
    if not from_date or len(reason) < 3:
        flash("Date and reason are required.")
        return redirect(url_for("leave.index"))

    sub_id = None
    sub_name = ""
    if sub_id_raw:
        try:
            sub_doc = users.find_one({"_id": to_oid(sub_id_raw), "is_active": True}, {"name": 1})
            if sub_doc:
                sub_id = sub_doc["_id"]
                sub_name = sub_doc.get("name", "")
        except ValueError:
            pass

    now = datetime.now(timezone.utc)
    res = leave_requests.insert_one({
        "applicant_id": user["_id"],
        "applicant_name": user.get("name") or user.get("email"),
        "applicant_role": user.get("role", ""),
        "department_id": user.get("department_id"),
        "leave_type": leave_type,
        "from_date": from_date,
        "to_date": to_date,
        "duration_note": duration_note,
        "reason": reason,
        "substitute_id": sub_id,
        "substitute_name": sub_name,
        "status": "pending",
        "rejection_reason": "",
        "decided_by": None,
        "decided_by_name": "",
        "created_at": now,
        "updated_at": now,
    })
    log_action(user["_id"], "apply_leave", "leave", "leave_requests", res.inserted_id, {"type": leave_type})
    flash(f"{dict(LEAVE_TYPES)[leave_type]} application submitted.")
    return redirect(url_for("leave.index"))


@leave_bp.route("/<req_id>/decide", methods=["POST"])
@login_required
def decide(req_id):
    user = g.current_user
    try:
        oid = to_oid(req_id)
    except ValueError:
        abort(404)
    doc = leave_requests.find_one({"_id": oid})
    if doc is None:
        abort(404)
    if not _can_approve(user, doc):
        abort(403)
    decision = request.form.get("decision", "")
    if decision not in ("approved", "rejected"):
        abort(400)
    reason = request.form.get("rejection_reason", "").strip()[:300]
    now = datetime.now(timezone.utc)
    leave_requests.update_one(
        {"_id": oid},
        {"$set": {
            "status": decision,
            "rejection_reason": reason if decision == "rejected" else "",
            "decided_by": user["_id"],
            "decided_by_name": user.get("name") or user.get("email"),
            "decided_at": now,
            "updated_at": now,
        }},
    )
    type_lbl = dict(LEAVE_TYPES).get(doc.get("leave_type"), "Leave")
    create_notification(
        doc["applicant_id"],
        f"{type_lbl} {decision}",
        f"Your {type_lbl} request ({doc.get('from_date')} to {doc.get('to_date')}) was {decision}."
        + (f" Reason: {reason}" if decision == "rejected" and reason else ""),
        "leave",
        oid,
        url_for("leave.index"),
    )
    log_action(user["_id"], f"{decision}_leave", "leave", "leave_requests", oid)
    flash(f"Application marked as {decision}.")
    return redirect(url_for("leave.index"))
