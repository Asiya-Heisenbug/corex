import secrets
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from config import Config
from database import departments, faculty_attendance, faculty_leaves, to_oid, users
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN, FACULTY_STAFF, HOD, SUPER_ADMIN, roles_required,
)

faculty_leave_bp = Blueprint("faculty_leave", __name__, url_prefix="/faculty/leave")
IST = ZoneInfo(Config.CAMPUS_TIMEZONE)
FACULTY_HUB_ROLES = (FACULTY_STAFF, HOD, CAMPUS_ADMIN, SUPER_ADMIN)

LEAVE_QUOTAS = {
    "CL": {"label": "Casual Leave", "total": 12},
    "ML": {"label": "Medical Leave", "total": 10},
    "EL": {"label": "Earned Leave", "total": 15},
    "OD": {"label": "On Duty / Academic", "total": 10},
    "COMP": {"label": "Compensatory Off", "total": 5},
}


def compute_leave_balances(user_id):
    year_prefix = f"{datetime.now(IST).year}-"
    used = {k: 0.0 for k in LEAVE_QUOTAS}
    rows = faculty_leaves.find({
        "user_id": user_id,
        "kind": "leave",
        "status": "approved",
        "start_date": {"$regex": f"^{year_prefix}"},
    })
    for r in rows:
        lt = r.get("leave_type", "CL")
        if lt in used:
            used[lt] += float(r.get("days_count", 1) or 1)
    balances = []
    for code, meta in LEAVE_QUOTAS.items():
        u = used[code]
        rem = max(0, meta["total"] - u)
        balances.append({
            "code": code,
            "label": meta["label"],
            "total": meta["total"],
            "used": int(u) if u.is_integer() else u,
            "remaining": int(rem) if float(rem).is_integer() else rem,
        })
    return balances


def _sync_attendance_for_leave(leave_doc, actor_id):
    if leave_doc.get("kind") != "leave":
        return
    try:
        d0 = date.fromisoformat(leave_doc["start_date"])
        d1 = date.fromisoformat(leave_doc["end_date"])
    except Exception:
        return
    att_status = "on_duty" if leave_doc.get("leave_type") == "OD" else "on_leave"
    now_utc = datetime.now(timezone.utc)
    cur = d0
    while cur <= d1:
        ds = cur.isoformat()
        faculty_attendance.update_one(
            {"user_id": leave_doc["user_id"], "date_str": ds},
            {"$set": {
                "user_id": leave_doc["user_id"],
                "department_id": leave_doc.get("department_id"),
                "date_str": ds,
                "status": att_status,
                "mode": "auto_leave",
                "leave_id": leave_doc["_id"],
                "marked_by": actor_id,
                "updated_at": now_utc,
            }},
            upsert=True,
        )
        cur += timedelta(days=1)


@faculty_leave_bp.route("/", methods=["GET"])
@roles_required(*FACULTY_HUB_ROLES)
def index():
    user = g.current_user
    balances = compute_leave_balances(user["_id"])

    # Colleagues for substitution dropdown
    col_q = {"role": {"$in": [FACULTY_STAFF, HOD]}, "is_active": True, "_id": {"$ne": user["_id"]}}
    if user.get("department_id"):
        col_q["department_id"] = user["department_id"]
    colleagues = list(users.find(col_q, {"name": 1, "email": 1}).sort("name", 1).limit(80))
    user_map = {u["_id"]: (u.get("name") or u.get("email")) for u in users.find({"role": {"$in": [FACULTY_STAFF, HOD, CAMPUS_ADMIN, SUPER_ADMIN]}}, {"name": 1, "email": 1})}
    dept_map = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}

    def _enrich(doc):
        doc["id"] = str(doc["_id"])
        doc["applicant_name"] = user_map.get(doc["user_id"], "Faculty")
        doc["department_name"] = dept_map.get(doc.get("department_id"), "Institutional")
        doc["substitute_name"] = user_map.get(doc.get("substitute_id"), "None") if doc.get("substitute_id") else "None"
        return doc

    my_requests = [_enrich(r) for r in faculty_leaves.find({"user_id": user["_id"]}).sort("created_at", -1).limit(30)]
    handover_requests = [_enrich(r) for r in faculty_leaves.find({
        "substitute_id": user["_id"],
        "status": {"$in": ["pending_hod", "pending_admin", "approved"]},
    }).sort("created_at", -1).limit(20)]

    approvals_queue = []
    if user["role"] == HOD:
        aq = {"status": "pending_hod", "user_id": {"$ne": user["_id"]}}
        if user.get("department_id"):
            aq["department_id"] = user["department_id"]
        approvals_queue = [_enrich(r) for r in faculty_leaves.find(aq).sort("created_at", -1).limit(40)]
    elif user["role"] in (CAMPUS_ADMIN, SUPER_ADMIN):
        approvals_queue = [_enrich(r) for r in faculty_leaves.find({
            "status": {"$in": ["pending_hod", "pending_admin"]},
        }).sort("created_at", -1).limit(50)]

    today_iso = datetime.now(IST).date().isoformat()
    return render_template(
        "modules/faculty_leave.html",
        user=user,
        balances=balances,
        colleagues=colleagues,
        my_requests=my_requests,
        handover_requests=handover_requests,
        approvals_queue=approvals_queue,
        today_iso=today_iso,
        leave_quotas=LEAVE_QUOTAS,
    )


@faculty_leave_bp.route("/apply", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def apply():
    user = g.current_user
    kind = request.form.get("kind", "leave")
    if kind not in ("leave", "permission"):
        kind = "leave"

    leave_type = "PERMISSION" if kind == "permission" else request.form.get("leave_type", "CL")
    if kind == "leave" and leave_type not in LEAVE_QUOTAS:
        leave_type = "CL"

    start_date = request.form.get("start_date", "").strip()
    end_date = request.form.get("end_date", "").strip() or start_date
    from_time = request.form.get("from_time", "").strip()
    to_time = request.form.get("to_time", "").strip()
    reason = request.form.get("reason", "").strip()[:600]
    sub_raw = request.form.get("substitute_id", "").strip()

    if not start_date or not reason:
        flash("Date and reason are required.", "err")
        return redirect(url_for("faculty_leave.index"))

    try:
        d0 = date.fromisoformat(start_date)
        d1 = date.fromisoformat(end_date)
        if d1 < d0:
            flash("End date cannot be earlier than start date.", "err")
            return redirect(url_for("faculty_leave.index"))
    except ValueError:
        flash("Invalid date format.", "err")
        return redirect(url_for("faculty_leave.index"))

    days_count = 1 if kind == "permission" else ((d1 - d0).days + 1)

    if kind == "leave":
        bal = {b["code"]: b["remaining"] for b in compute_leave_balances(user["_id"])}
        if days_count > bal.get(leave_type, 0):
            flash(f"Insufficient {leave_type} balance ({bal.get(leave_type, 0)} days remaining).", "err")
            return redirect(url_for("faculty_leave.index"))
    elif not from_time or not to_time:
        flash("From and To times are required for short permission.", "err")
        return redirect(url_for("faculty_leave.index"))

    sub_oid = to_oid(sub_raw) if sub_raw else None
    init_status = "pending_admin" if user["role"] == HOD else "pending_hod"
    code = f"LV-{datetime.now(IST).strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
    now_utc = datetime.now(timezone.utc)

    res = faculty_leaves.insert_one({
        "request_code": code,
        "user_id": user["_id"],
        "department_id": user.get("department_id"),
        "kind": kind,
        "leave_type": leave_type,
        "start_date": start_date,
        "end_date": end_date,
        "days_count": days_count,
        "from_time": from_time,
        "to_time": to_time,
        "reason": reason,
        "substitute_id": sub_oid,
        "substitute_status": "pending" if sub_oid else "none",
        "status": init_status,
        "created_at": now_utc,
        "updated_at": now_utc,
    })

    if sub_oid:
        create_notification(
            sub_oid,
            "Class Handover Request",
            f"{user.get('name')} requested you as substitute on {start_date}.",
            "faculty_leave",
            res.inserted_id,
            url_for("faculty_leave.index"),
        )

    # Notify HOD or Campus Admin
    if init_status == "pending_hod" and user.get("department_id"):
        for hod in users.find({"role": HOD, "department_id": user["department_id"], "is_active": True}, {"_id": 1}):
            create_notification(
                hod["_id"],
                "New Faculty Leave / Permission",
                f"{user.get('name')} applied for {leave_type} ({start_date}).",
                "faculty_leave",
                res.inserted_id,
                url_for("faculty_leave.index"),
            )
    else:
        for adm in users.find({"role": {"$in": [CAMPUS_ADMIN, SUPER_ADMIN]}, "is_active": True}, {"_id": 1}).limit(5):
            create_notification(
                adm["_id"],
                "Faculty Leave Approval Needed",
                f"{user.get('name')} applied for {leave_type} ({start_date}).",
                "faculty_leave",
                res.inserted_id,
                url_for("faculty_leave.index"),
            )

    log_action(user["_id"], "apply_leave", "faculty_leave", "faculty_leaves", res.inserted_id, {"code": code})
    flash(f"Request {code} submitted.", "ok")
    return redirect(url_for("faculty_leave.index"))


@faculty_leave_bp.route("/<leave_id>/handover", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def respond_handover(leave_id):
    user = g.current_user
    doc = faculty_leaves.find_one({"_id": to_oid(leave_id), "substitute_id": user["_id"]})
    if not doc:
        abort(404)
    decision = request.form.get("decision")
    if decision not in ("accepted", "declined"):
        abort(400)
    faculty_leaves.update_one(
        {"_id": doc["_id"]},
        {"$set": {"substitute_status": decision, "updated_at": datetime.now(timezone.utc)}},
    )
    create_notification(
        doc["user_id"],
        f"Handover {decision.title()}",
        f"{user.get('name')} {decision} your class substitution for {doc['start_date']}.",
        "faculty_leave",
        doc["_id"],
        url_for("faculty_leave.index"),
    )
    flash(f"Handover {decision}.", "ok")
    return redirect(url_for("faculty_leave.index"))


@faculty_leave_bp.route("/<leave_id>/review", methods=["POST"])
@roles_required(HOD, CAMPUS_ADMIN, SUPER_ADMIN)
def review(leave_id):
    user = g.current_user
    doc = faculty_leaves.find_one({"_id": to_oid(leave_id)})
    if not doc:
        abort(404)
    if user["role"] == HOD and doc.get("department_id") != user.get("department_id"):
        abort(403)

    decision = request.form.get("decision")
    remark = request.form.get("remark", "").strip()[:250]
    now_utc = datetime.now(timezone.utc)

    if decision == "reject":
        new_status = "rejected"
    elif decision == "approve":
        # HOD can finalize short permissions or <= 2 day CL/OD; longer leaves escalate to Admin unless reviewer is Admin
        if user["role"] == HOD and doc["kind"] == "leave" and (doc["days_count"] > 2 or doc["leave_type"] in ("ML", "EL")):
            new_status = "pending_admin"
        else:
            new_status = "approved"
    else:
        abort(400)

    faculty_leaves.update_one(
        {"_id": doc["_id"]},
        {"$set": {
            "status": new_status,
            "review_by": user["_id"],
            "review_remark": remark,
            "updated_at": now_utc,
        }},
    )
    if new_status == "approved":
        _sync_attendance_for_leave(doc, user["_id"])

    create_notification(
        doc["user_id"],
        f"Leave Request {new_status.replace('_', ' ').title()}",
        f"Your request {doc['request_code']} is now {new_status.replace('_', ' ')}.",
        "faculty_leave",
        doc["_id"],
        url_for("faculty_leave.index"),
    )
    log_action(user["_id"], f"leave_{new_status}", "faculty_leave", "faculty_leaves", doc["_id"])
    flash(f"Request {doc['request_code']} marked as {new_status.replace('_', ' ')}.", "ok")
    return redirect(url_for("faculty_leave.index"))


@faculty_leave_bp.route("/<leave_id>/cancel", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def cancel(leave_id):
    user = g.current_user
    doc = faculty_leaves.find_one({"_id": to_oid(leave_id), "user_id": user["_id"]})
    if not doc:
        abort(404)
    if doc["status"] not in ("pending_hod", "pending_admin"):
        flash("Only pending requests can be cancelled.", "err")
        return redirect(url_for("faculty_leave.index"))
    faculty_leaves.update_one(
        {"_id": doc["_id"]},
        {"$set": {"status": "cancelled", "updated_at": datetime.now(timezone.utc)}},
    )
    flash(f"Request {doc['request_code']} cancelled.", "ok")
    return redirect(url_for("faculty_leave.index"))
