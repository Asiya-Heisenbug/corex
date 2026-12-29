import secrets
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for
from config import Config
from database import departments, faculty_attendance, faculty_leaves, to_oid, users
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import (
    FACULTY_STAFF, HOD, roles_required,
)
from werkzeug.utils import secure_filename

faculty_leave_bp = Blueprint("faculty_leave", __name__, url_prefix="/faculty/leave")
IST = ZoneInfo(Config.CAMPUS_TIMEZONE)
FACULTY_HUB_ROLES = (FACULTY_STAFF, HOD)
UPLOAD_ROOT = Path(__file__).resolve().parents[2] / "uploads" / "faculty_leave"
MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
ALLOWED_DOCUMENTS = {
    ".pdf": (b"%PDF-", "application/pdf"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
}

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


def _save_supporting_document(file_storage):
    if not file_storage or not file_storage.filename:
        return None, None
    original_name = secure_filename(Path(file_storage.filename).name)
    extension = Path(original_name).suffix.lower()
    allowed = ALLOWED_DOCUMENTS.get(extension)
    if not original_name or not allowed:
        raise ValueError("Supporting document must be a PDF, PNG, or JPG file.")
    content = file_storage.stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise ValueError("Supporting document must be 5 MB or smaller.")
    signature, mime_type = allowed
    if not content.startswith(signature):
        raise ValueError("The uploaded supporting document is not a valid file of the selected type.")
    UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
    stored_name = f"{secrets.token_hex(16)}{extension}"
    destination = UPLOAD_ROOT / stored_name
    with destination.open("wb") as saved:
        saved.write(content)
    return {
        "stored_name": stored_name,
        "original_name": original_name,
        "mime_type": mime_type,
        "size": len(content),
    }, destination


@faculty_leave_bp.route("/", methods=["GET"])
@roles_required(*FACULTY_HUB_ROLES)
def index():
    user = g.current_user
    is_faculty = user["role"] == FACULTY_STAFF
    is_hod = user["role"] == HOD
    if is_hod and request.args.get("view") == "students":
        return redirect(url_for("leave.index", view="students"))

    balances = compute_leave_balances(user["_id"]) if is_faculty else []
    department_id = user.get("department_id")
    col_q = {
        "role": {"$in": [FACULTY_STAFF, HOD]},
        "is_active": True,
        "_id": {"$ne": user["_id"]},
        "department_id": department_id,
    }
    colleagues = list(users.find(col_q, {"name": 1, "email": 1}).sort("name", 1).limit(80)) if is_faculty and department_id else []
    dept_map = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}
    my_requests = []
    if is_faculty:
        my_requests = list(faculty_leaves.find({"user_id": user["_id"]}).sort("created_at", -1))
    handover_docs = list(faculty_leaves.find({
        "substitute_id": user["_id"],
        "status": {"$in": ["pending_hod", "pending_admin", "approved"]},
    }).sort("created_at", -1).limit(20))
    approvals_queue = []
    request_history = []
    faculty_dashboard = None
    if is_hod and department_id:
        faculty_members = list(users.find({
            "role": FACULTY_STAFF,
            "department_id": department_id,
            "is_active": True,
        }, {"name": 1, "email": 1, "employee_id": 1, "designation": 1}).sort("name", 1))
        faculty_ids = [member["_id"] for member in faculty_members]
        member_map = {member["_id"]: member for member in faculty_members}
        scoped_query = {"user_id": {"$in": faculty_ids}, "department_id": department_id}
        faculty_docs = list(faculty_leaves.find(scoped_query).sort("created_at", -1))
        user_map = member_map
        user_map.update({
            person["_id"]: person
            for person in users.find(
                {"_id": {"$in": [doc.get("substitute_id") for doc in faculty_docs if doc.get("substitute_id")]}},
                {"name": 1, "email": 1},
            )
        })

        def _enrich(doc):
            applicant = user_map.get(doc.get("user_id"), {})
            substitute = user_map.get(doc.get("substitute_id"), {})
            return {
                **doc,
                "id": str(doc["_id"]),
                "applicant_name": applicant.get("name") or applicant.get("email") or "Faculty",
                "faculty_identifier": applicant.get("employee_id") or applicant.get("faculty_id") or applicant.get("email") or "-",
                "designation": applicant.get("designation") or "-",
                "department_name": dept_map.get(doc.get("department_id"), "Department"),
                "substitute_name": substitute.get("name") or substitute.get("email") or "None",
                "document_url": url_for("faculty_leave.document", leave_id=str(doc["_id"])) if doc.get("supporting_document") else "",
                "document_name": (doc.get("supporting_document") or {}).get("original_name", ""),
            }

        enriched_docs = [_enrich(doc) for doc in faculty_docs]
        approvals_queue = [doc for doc in enriched_docs if doc.get("status") in ("pending_hod", "pending_admin")]
        status_filter = request.args.get("status", "").strip()
        history_query = request.args.get("q", "").strip().casefold()
        request_history = [
            doc for doc in enriched_docs
            if (not status_filter or doc.get("status") == status_filter)
            and (
                not history_query
                or history_query in " ".join((
                    doc["applicant_name"], doc["faculty_identifier"], doc.get("leave_type", ""),
                    doc.get("reason", ""),
                )).casefold()
            )
        ]

        today_iso = datetime.now(IST).date().isoformat()
        attendance_docs = list(faculty_attendance.find({
            "department_id": department_id,
            "user_id": {"$in": faculty_ids},
            "date_str": today_iso,
        })) if faculty_ids else []
        attendance_by_id = {doc.get("user_id"): doc for doc in attendance_docs}
        approved_today = {
            doc.get("user_id"): doc.get("leave_type")
            for doc in faculty_docs
            if doc.get("status") == "approved"
            and doc.get("kind") == "leave"
            and doc.get("start_date", "") <= today_iso <= doc.get("end_date", "")
        }
        team_rows = []
        counters = {"present": 0, "absent": 0, "on_leave": 0, "on_duty": 0}
        for member in faculty_members:
            record = attendance_by_id.get(member["_id"])
            status = record.get("status") if record else ""
            if member["_id"] in approved_today and not status:
                status = "on_duty" if approved_today[member["_id"]] == "OD" else "on_leave"
            if status in ("present", "late"):
                counters["present"] += 1
            elif status in counters:
                counters[status] += 1
            team_rows.append({
                "name": member.get("name") or member.get("email") or "Faculty",
                "faculty_identifier": member.get("employee_id") or member.get("faculty_id") or member.get("email") or "-",
                "designation": member.get("designation") or "-",
                "department": dept_map.get(department_id, "Department"),
                "status": status or "not_marked",
            })

        month_prefix = datetime.now(IST).strftime("%Y-%m")
        year_prefix = datetime.now(IST).strftime("%Y")
        year_records = list(faculty_attendance.find({
            "department_id": department_id,
            "user_id": {"$in": faculty_ids},
            "date_str": {"$regex": f"^{year_prefix}-"},
        }, {"date_str": 1, "status": 1})) if faculty_ids else []
        trend_by_day = {}
        month_totals = {}
        for record in year_records:
            record_date = record.get("date_str", "")
            day = record_date[-2:]
            month_name = record.get("date_str", "")[5:7]
            month_counts = month_totals.setdefault(month_name, [0, 0])
            if record.get("status") in ("present", "late", "on_duty"):
                month_counts[0] += 1
            if record.get("status") in ("present", "late", "on_duty", "absent", "on_leave"):
                month_counts[1] += 1
            if record_date.startswith(month_prefix + "-"):
                day_counts = trend_by_day.setdefault(day, [0, 0])
                if record.get("status") in ("present", "late", "on_duty"):
                    day_counts[0] += 1
                if record.get("status") in ("present", "late", "on_duty", "absent", "on_leave"):
                    day_counts[1] += 1
        daily_trend = [
            {
                "label": day,
                "percentage": round(values[0] * 100 / values[1], 1) if values[1] else 0,
                "records": values[1],
            }
            for day, values in sorted(trend_by_day.items())
        ]
        monthly_trend = [
            {
                "label": datetime.strptime(month, "%m").strftime("%b"),
                "percentage": round(values[0] * 100 / values[1], 1) if values[1] else 0,
                "records": values[1],
            }
            for month, values in sorted(month_totals.items())
        ]
        faculty_dashboard = {
            "total": len(faculty_members),
            **counters,
            "pending": sum(doc.get("status") in ("pending_hod", "pending_admin") for doc in faculty_docs),
            "approved": sum(doc.get("status") == "approved" for doc in faculty_docs),
            "rejected": sum(doc.get("status") == "rejected" for doc in faculty_docs),
            "team_rows": team_rows,
            "daily_trend": daily_trend,
            "monthly_trend": monthly_trend,
            "month_label": datetime.now(IST).strftime("%B %Y"),
        }
    else:
        user_map = {}

    if not is_hod:
        user_map = {
            person["_id"]: person
            for person in users.find(
                {"_id": {"$in": [doc.get("substitute_id") for doc in handover_docs if doc.get("substitute_id")]}},
                {"name": 1, "email": 1},
            )
        }

    def enrich_personal(doc):
        substitute = user_map.get(doc.get("substitute_id"), {})
        return {
            **doc,
            "id": str(doc["_id"]),
            "applicant_name": user.get("name") or user.get("email") or "Faculty",
            "department_name": dept_map.get(doc.get("department_id"), "Department"),
            "substitute_name": substitute.get("name") or substitute.get("email") or "None",
            "document_url": url_for("faculty_leave.document", leave_id=str(doc["_id"])) if doc.get("supporting_document") else "",
            "document_name": (doc.get("supporting_document") or {}).get("original_name", ""),
        }

    my_requests = [enrich_personal(doc) for doc in my_requests]
    handover_requests = [enrich_personal(doc) for doc in handover_docs]
    today_iso = datetime.now(IST).date().isoformat()
    return render_template(
        "modules/faculty_leave.html",
        user=user,
        is_faculty=is_faculty,
        is_hod=is_hod,
        balances=balances,
        colleagues=colleagues,
        my_requests=my_requests,
        handover_requests=handover_requests,
        approvals_queue=approvals_queue,
        request_history=request_history,
        faculty_dashboard=faculty_dashboard,
        status_filter=request.args.get("status", ""),
        history_query=request.args.get("q", ""),
        today_iso=today_iso,
        leave_quotas=LEAVE_QUOTAS,
    )


@faculty_leave_bp.route("/apply", methods=["POST"])
@roles_required(FACULTY_STAFF)
def apply():
    user = g.current_user
    department_id = user.get("department_id")
    if not department_id:
        flash("Your faculty account is not assigned to a department.", "err")
        return redirect(url_for("faculty_leave.index"))
    hods = list(users.find({
        "role": HOD,
        "department_id": department_id,
        "is_active": True,
    }, {"_id": 1}))
    if not hods:
        flash("No active HOD is assigned to your department. Contact your department office.", "err")
        return redirect(url_for("faculty_leave.index"))

    kind = request.form.get("kind", "leave")
    if kind not in ("leave", "permission"):
        flash("Choose a valid faculty leave request type.", "err")
        return redirect(url_for("faculty_leave.index"))

    leave_type = "PERMISSION" if kind == "permission" else request.form.get("leave_type", "CL")
    if kind == "leave" and leave_type not in LEAVE_QUOTAS:
        flash("Choose a valid faculty leave category.", "err")
        return redirect(url_for("faculty_leave.index"))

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

    try:
        sub_oid = to_oid(sub_raw) if sub_raw else None
    except ValueError:
        flash("Choose a valid substitute faculty member.", "err")
        return redirect(url_for("faculty_leave.index"))
    if sub_oid:
        substitute = users.find_one({
            "_id": sub_oid,
            "role": {"$in": [FACULTY_STAFF, HOD]},
            "department_id": department_id,
            "is_active": True,
        }, {"_id": 1})
        if not substitute:
            flash("Substitute faculty must be active and belong to your department.", "err")
            return redirect(url_for("faculty_leave.index"))

    supporting_document = None
    document_path = None
    upload = request.files.get("supporting_document")
    if kind == "leave" and leave_type == "ML" and (not upload or not upload.filename):
        flash("Upload a supporting medical document for medical leave.", "err")
        return redirect(url_for("faculty_leave.index"))
    try:
        supporting_document, document_path = _save_supporting_document(upload)
    except ValueError as error:
        flash(str(error), "err")
        return redirect(url_for("faculty_leave.index"))

    init_status = "pending_hod"
    code = f"LV-{datetime.now(IST).strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
    now_utc = datetime.now(timezone.utc)

    request_doc = {
        "request_code": code,
        "user_id": user["_id"],
        "department_id": department_id,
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
    }
    if supporting_document:
        request_doc["supporting_document"] = supporting_document
    try:
        res = faculty_leaves.insert_one(request_doc)
    except Exception:
        if document_path and document_path.exists():
            document_path.unlink()
        raise

    if sub_oid:
        create_notification(
            sub_oid,
            "Class Handover Request",
            f"{user.get('name')} requested you as substitute on {start_date}.",
            "faculty_leave",
            res.inserted_id,
            url_for("faculty_leave.index"),
        )

    for hod in hods:
        create_notification(
            hod["_id"],
            "New Faculty Leave / Permission",
            f"{user.get('name')} applied for {leave_type} ({start_date}).",
            "faculty_leave",
            res.inserted_id,
            url_for("faculty_leave.index", view="faculty"),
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
@roles_required(HOD)
def review(leave_id):
    user = g.current_user
    try:
        leave_oid = to_oid(leave_id)
    except ValueError:
        abort(404)
    doc = faculty_leaves.find_one({"_id": leave_oid})
    if not doc:
        abort(404)
    department_id = user.get("department_id")
    if not department_id or doc.get("department_id") != department_id:
        abort(403)
    applicant = users.find_one({
        "_id": doc.get("user_id"),
        "role": FACULTY_STAFF,
        "department_id": department_id,
    }, {"_id": 1})
    if not applicant or doc.get("user_id") == user["_id"]:
        abort(403)
    if doc.get("status") not in ("pending_hod", "pending_admin"):
        abort(409)

    decision = request.form.get("decision")
    remark = request.form.get("remark", "").strip()[:250]
    if decision == "reject" and not remark:
        flash("Enter a reason when rejecting a faculty request.", "err")
        return redirect(url_for("faculty_leave.index", view="faculty"))
    now_utc = datetime.now(timezone.utc)

    if decision == "reject":
        new_status = "rejected"
    elif decision == "approve":
        new_status = "approved"
    else:
        abort(400)

    changed = faculty_leaves.update_one(
        {"_id": doc["_id"], "status": doc["status"], "department_id": department_id},
        {"$set": {
            "status": new_status,
            "review_by": user["_id"],
            "review_remark": remark,
            "updated_at": now_utc,
        }},
    )
    if changed.modified_count != 1:
        abort(409)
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
@roles_required(FACULTY_STAFF)
def cancel(leave_id):
    user = g.current_user
    try:
        leave_oid = to_oid(leave_id)
    except ValueError:
        abort(404)
    doc = faculty_leaves.find_one({"_id": leave_oid, "user_id": user["_id"]})
    if not doc:
        abort(404)
    if doc["status"] not in ("pending_hod", "pending_admin"):
        flash("Only pending requests can be cancelled.", "err")
        return redirect(url_for("faculty_leave.index"))
    changed = faculty_leaves.update_one(
        {"_id": doc["_id"], "user_id": user["_id"], "status": doc["status"]},
        {"$set": {"status": "cancelled", "updated_at": datetime.now(timezone.utc)}},
    )
    if changed.modified_count != 1:
        flash("This request has already been processed.", "err")
    else:
        log_action(user["_id"], "cancel_leave", "faculty_leave", "faculty_leaves", doc["_id"])
        flash(f"Request {doc['request_code']} cancelled.", "ok")
    return redirect(url_for("faculty_leave.index"))


@faculty_leave_bp.route("/<leave_id>/document", methods=["GET"])
@roles_required(FACULTY_STAFF, HOD)
def document(leave_id):
    try:
        leave_oid = to_oid(leave_id)
    except ValueError:
        abort(404)
    doc = faculty_leaves.find_one({"_id": leave_oid})
    if not doc or not doc.get("supporting_document"):
        abort(404)
    user = g.current_user
    if user["role"] == FACULTY_STAFF:
        if doc.get("user_id") != user["_id"]:
            abort(403)
    else:
        department_id = user.get("department_id")
        if not department_id or doc.get("department_id") != department_id:
            abort(403)
        applicant = users.find_one({
            "_id": doc.get("user_id"),
            "role": FACULTY_STAFF,
            "department_id": department_id,
        }, {"_id": 1})
        if not applicant:
            abort(403)
    metadata = doc["supporting_document"]
    stored_name = secure_filename(metadata.get("stored_name", ""))
    if not stored_name or stored_name != metadata.get("stored_name"):
        abort(404)
    root = UPLOAD_ROOT.resolve()
    path = (root / stored_name).resolve()
    if path.parent != root or not path.is_file():
        abort(404)
    return send_file(
        path,
        mimetype=metadata.get("mime_type", "application/octet-stream"),
        as_attachment=True,
        download_name=metadata.get("original_name", "supporting-document"),
    )
