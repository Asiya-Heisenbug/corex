import os
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for
from werkzeug.utils import secure_filename
from database import attendance_records, departments, leave_requests, users, to_oid
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import (
    FACULTY_STAFF, HOD, STUDENT, roles_required,
)

leave_bp = Blueprint("leave", __name__, url_prefix="/leave")
IST = ZoneInfo("Asia/Kolkata")
APPROVERS = (FACULTY_STAFF,)
STUDENT_LEAVE_TYPES = (
    ("leave", "Leave"),
    ("medical", "Medical Leave"),
    ("od", "On-Duty (OD)"),
    ("cl", "Casual Leave (CL)"),
    ("off_duty", "Off Duty"),
    ("permission", "Short-Duration Permission"),
)
LEAVE_TYPES = STUDENT_LEAVE_TYPES
ANNUAL_QUOTA = {"leave": 12, "cl": 12, "od": 15, "off_duty": 10, "permission": 24}
UPLOAD_ROOT = Path(__file__).resolve().parents[2] / "uploads" / "student_leave"
MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
ALLOWED_DOCUMENTS = {
    ".pdf": (b"%PDF-", "application/pdf"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
}


def _fmt(v):
    if not v:
        return "-"
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(IST).strftime("%d-%m-%Y")


def _display_request_date(value):
    raw = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%d-%m-%Y")
        except ValueError:
            continue
    return raw or "-"


def _leave_approver_ids(applicant):
    role = applicant.get("role")
    department_id = applicant.get("department_id")
    if role == STUDENT and department_id:
        query = {
            "is_active": True,
            "department_id": department_id,
            "role": FACULTY_STAFF,
        }
    else:
        return []
    return [
        approver["_id"]
        for approver in users.find(query, {"_id": 1})
        if approver["_id"] != applicant["_id"]
    ]


def _can_approve(user, doc):
    if doc.get("applicant_id") == user["_id"]:
        return False
    if (
        user.get("role") == FACULTY_STAFF
        and doc.get("applicant_role") == STUDENT
        and user.get("department_id")
        and doc.get("department_id") == user.get("department_id")
    ):
        return True
    return False


def _leave_calendar_query(user):
    role = user.get("role")
    query = {"status": "approved"}
    query["applicant_role"] = STUDENT
    if role in (HOD, FACULTY_STAFF) and user.get("department_id"):
        query["department_id"] = user["department_id"]
        return query, "department"
    query["applicant_id"] = user["_id"]
    return query, "personal"


def _attendance_status_for(doc):
    if doc.get("applicant_role") != STUDENT or doc.get("start_time") or doc.get("end_time"):
        return None
    return {
        "leave": "excused",
        "medical": "excused",
        "cl": "excused",
        "off_duty": "excused",
        "od": "od",
    }.get(doc.get("leave_type"))


def _student_dashboard_data(user):
    department_id = user.get("department_id")
    empty = {
        "student_stats": {
            "total": 0, "present": 0, "absent": 0, "od": 0, "on_leave": 0,
            "pending": 0, "approved": 0, "rejected": 0, "unmarked": 0,
        },
        "donut_style": "background: conic-gradient(#94a3b8 0% 100%)",
        "attendance_students": [],
        "leave_history": [],
        "pending_apps": [],
        "years": [],
        "sections": [],
        "trend": [],
        "monthly_trend": [],
        "year_groups": [],
        "section_groups": [],
        "low_attendance": [],
        "attendance_filter": "",
        "attendance_query": "",
        "year_filter": "",
        "section_filter": "",
        "status_filter": "",
        "type_filter": "",
        "history_query": "",
        "date_from": "",
        "date_to": "",
    }
    if not department_id:
        if user.get("role") != STUDENT:
            return empty

    if user.get("role") == STUDENT:
        students = []
        requests = list(leave_requests.find({
            "applicant_id": user["_id"],
            "applicant_role": STUDENT,
        }).sort("created_at", -1))
    else:
        students = list(users.find(
            {"role": STUDENT, "is_active": True, "department_id": department_id},
            {"name": 1, "email": 1, "roll_no": 1, "year": 1, "academic_year": 1, "section": 1},
        ).sort("name", 1))
        requests = list(leave_requests.find(
            {"department_id": department_id, "applicant_role": STUDENT},
        ).sort("created_at", -1))
    student_ids = [student["_id"] for student in students]
    request_user_ids = {doc.get("applicant_id") for doc in requests if doc.get("applicant_id")}
    historical_users = {
        record["_id"]: record
        for record in users.find({
            "_id": {"$in": list(request_user_ids)},
            "role": STUDENT,
            **({"department_id": department_id} if user.get("role") != STUDENT else {}),
        }, {"name": 1, "email": 1, "roll_no": 1, "year": 1, "academic_year": 1, "section": 1})
    } if request_user_ids else {}
    if user.get("role") != STUDENT:
        requests = [doc for doc in requests if doc.get("applicant_id") in historical_users]
    today = datetime.now(IST).date()
    today_str = today.isoformat()
    records = list(attendance_records.find(
        {"department_id": department_id, "user_id": {"$in": student_ids}},
        {"user_id": 1, "date": 1, "status": 1},
    )) if student_ids else []
    status_by_student = {}
    all_records_by_student = {}
    daily_records = {}
    trend_start = today - timedelta(days=13)
    trend_by_date = {}
    monthly_by_period = {}
    year_prefix = today.strftime("%Y")
    year_totals = {}
    section_totals = {}
    for record in records:
        student_id = record.get("user_id")
        status = record.get("status", "")
        record_date = str(record.get("date", ""))
        all_records_by_student.setdefault(student_id, []).append(status)
        if record_date == today_str:
            status_by_student.setdefault(student_id, []).append(status)
        if record_date >= trend_start.isoformat() and record_date <= today_str:
            daily_records.setdefault(record_date, []).append(status)
        if record_date.startswith(year_prefix + "-"):
            totals = monthly_by_period.setdefault(record_date[:7], [0, 0])
            if status in ("present", "late", "od"):
                totals[0] += 1
            if status in ("present", "late", "od", "absent"):
                totals[1] += 1

    approved_today = {}
    for doc in leave_requests.find({
        "department_id": department_id,
        "applicant_role": STUDENT,
        "applicant_id": {"$in": student_ids},
        "status": "approved",
        "from_date": {"$lte": today_str},
        "to_date": {"$gte": today_str},
    }, {"applicant_id": 1, "leave_type": 1, "start_time": 1, "end_time": 1}) if student_ids else []:
        if not doc.get("start_time") and not doc.get("end_time"):
            approved_today[doc.get("applicant_id")] = doc.get("leave_type")

    pending_student_ids = {
        doc.get("applicant_id") for doc in requests if doc.get("status") == "pending"
    }
    attendance_students = []
    counters = {"present": 0, "absent": 0, "od": 0, "on_leave": 0}
    individual_percentages = {}
    for student in students:
        student_id = student["_id"]
        statuses = status_by_student.get(student_id, [])
        leave_type = approved_today.get(student_id)
        if leave_type == "od" or "od" in statuses:
            today_status = "od"
        elif leave_type or "excused" in statuses:
            today_status = "on_leave"
        elif any(value in ("present", "late") for value in statuses):
            today_status = "partial" if "absent" in statuses else "present"
        elif "absent" in statuses:
            today_status = "absent"
        else:
            today_status = "not_marked"

        if today_status in ("present", "partial"):
            counters["present"] += 1
        elif today_status in counters:
            counters[today_status] += 1

        valid_statuses = [
            value for value in all_records_by_student.get(student_id, [])
            if value in ("present", "late", "od", "absent")
        ]
        if valid_statuses:
            attended = sum(value in ("present", "late", "od") for value in valid_statuses)
            individual_percentages[student_id] = (attended, len(valid_statuses))
            percentage = round(attended * 100 / len(valid_statuses), 1)
        else:
            percentage = None

        year = str(student.get("year") or student.get("academic_year") or "-")
        section = str(student.get("section") or "-")
        for key, totals in ((year, year_totals), (section, section_totals)):
            aggregate = totals.setdefault(key, [0, 0])
            if student_id in individual_percentages:
                attended, total = individual_percentages[student_id]
                aggregate[0] += attended
                aggregate[1] += total
        attendance_students.append({
            "id": str(student_id),
            "name": student.get("name") or student.get("email") or "Student",
            "roll_no": student.get("roll_no") or "-",
            "year": year,
            "section": section,
            "status": today_status,
            "attendance_pct": percentage,
            "has_pending": student_id in pending_student_ids,
        })

    stats = {
        "total": len(students),
        **counters,
        "unmarked": max(len(students) - sum(counters.values()), 0),
        "pending": sum(doc.get("status") == "pending" for doc in requests),
        "approved": sum(doc.get("status") == "approved" for doc in requests),
        "rejected": sum(doc.get("status") == "rejected" for doc in requests),
    }
    if stats["total"]:
        present_edge = round(stats["present"] * 100 / stats["total"], 2)
        absent_edge = present_edge + round(stats["absent"] * 100 / stats["total"], 2)
        od_edge = absent_edge + round(stats["od"] * 100 / stats["total"], 2)
        leave_edge = od_edge + round(stats["on_leave"] * 100 / stats["total"], 2)
    else:
        present_edge = absent_edge = od_edge = leave_edge = 0
    donut_style = (
        "background: conic-gradient("
        f"#16a34a 0% {present_edge}%, "
        f"#ef4444 {present_edge}% {absent_edge}%, "
        f"#2563eb {absent_edge}% {od_edge}%, "
        f"#9333ea {od_edge}% {leave_edge}%, "
        f"#94a3b8 {leave_edge}% 100%)"
    )

    def grouped_data(totals):
        return [
            {
                "label": label,
                "percentage": round(values[0] * 100 / values[1], 1) if values[1] else 0,
                "records": values[1],
            }
            for label, values in sorted(totals.items())
        ]

    trend = []
    for offset in range(14):
        day = trend_start + timedelta(days=offset)
        day_records = daily_records.get(day.isoformat(), [])
        eligible = sum(value in ("present", "late", "od", "absent") for value in day_records)
        attended = sum(value in ("present", "late", "od") for value in day_records)
        trend.append({
            "label": day.strftime("%d %b"),
            "percentage": round(attended * 100 / eligible, 1) if eligible else 0,
            "records": eligible,
        })
    monthly_trend = [
        {
            "label": datetime.strptime(period, "%Y-%m").strftime("%b"),
            "percentage": round(values[0] * 100 / values[1], 1) if values[1] else 0,
            "records": values[1],
        }
        for period, values in sorted(monthly_by_period.items())
    ]
    low_attendance = sorted(
        (row for row in attendance_students if row["attendance_pct"] is not None),
        key=lambda row: row["attendance_pct"],
    )[:5]

    year_filter = request.args.get("year", "").strip()
    section_filter = request.args.get("section", "").strip()
    attendance_filter = request.args.get("att_status", "").strip()
    attendance_query = request.args.get("att_q", "").strip().casefold()
    filtered_students = []
    for row in attendance_students:
        if year_filter and row["year"] != year_filter:
            continue
        if section_filter and row["section"] != section_filter:
            continue
        if attendance_filter == "pending" and not row["has_pending"]:
            continue
        if attendance_filter and attendance_filter != "pending" and row["status"] != attendance_filter:
            continue
        if attendance_query and attendance_query not in (row["name"] + " " + row["roll_no"]).casefold():
            continue
        filtered_students.append(row)

    status_filter = request.args.get("status", "").strip()
    type_filter = request.args.get("leave_type", "").strip()
    history_query = request.args.get("q", "").strip().casefold()
    date_from = request.args.get("from_date", "").strip()
    date_to = request.args.get("to_date", "").strip()
    all_history = []
    for doc in requests:
        applicant = historical_users.get(doc.get("applicant_id"), {})
        if user.get("role") != STUDENT and not applicant:
            continue
        all_history.append({
            "id": str(doc["_id"]),
            "applicant": applicant.get("name") or doc.get("applicant_name") or "Student",
            "roll_no": applicant.get("roll_no") or "-",
            "year": applicant.get("year") or applicant.get("academic_year") or "-",
            "section": applicant.get("section") or "-",
            "type_label": dict(LEAVE_TYPES).get(doc.get("leave_type"), "Leave"),
            "leave_type": doc.get("leave_type"),
            "from_date": doc.get("from_date", "-"),
            "to_date": doc.get("to_date", "-"),
            "duration": doc.get("duration_note", ""),
            "reason": doc.get("reason", ""),
            "status": doc.get("status", "pending"),
            "remark": doc.get("rejection_reason", ""),
            "created_at": doc.get("created_at"),
            "document_url": url_for("leave.student_document", req_id=str(doc["_id"])) if doc.get("supporting_document") else "",
            "document_name": (doc.get("supporting_document") or {}).get("original_name", ""),
        })

    leave_history = []
    for row in all_history:
        if status_filter and row["status"] != status_filter:
            continue
        if type_filter and row["leave_type"] != type_filter:
            continue
        if date_from and row["to_date"] < date_from:
            continue
        if date_to and row["from_date"] > date_to:
            continue
        search_text = " ".join((row["applicant"], row["roll_no"], row["reason"])).casefold()
        if history_query and history_query not in search_text:
            continue
        leave_history.append(row)

    pending_apps = [
        row for row in all_history
        if row["status"] == "pending" and user.get("role") == FACULTY_STAFF
    ]
    return {
        "student_stats": stats,
        "donut_style": donut_style,
        "attendance_students": filtered_students,
        "leave_history": leave_history,
        "pending_apps": pending_apps,
        "years": sorted({row["year"] for row in attendance_students if row["year"] != "-"}),
        "sections": sorted({row["section"] for row in attendance_students if row["section"] != "-"}),
        "trend": trend,
        "monthly_trend": monthly_trend,
        "year_groups": grouped_data(year_totals),
        "section_groups": grouped_data(section_totals),
        "low_attendance": low_attendance,
        "attendance_filter": attendance_filter,
        "attendance_query": request.args.get("att_q", ""),
        "year_filter": year_filter,
        "section_filter": section_filter,
        "status_filter": status_filter,
        "type_filter": type_filter,
        "history_query": request.args.get("q", ""),
        "date_from": date_from,
        "date_to": date_to,
    }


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


@leave_bp.route("/", methods=["GET"])
@roles_required(STUDENT, FACULTY_STAFF, HOD)
def index():
    user = g.current_user
    role = user.get("role")
    is_student = role == STUDENT
    is_faculty = role == FACULTY_STAFF
    is_hod = role == HOD
    if is_hod and request.args.get("view") == "faculty":
        return redirect(url_for("faculty_leave.index", view="faculty"))
    dept_map = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}
    student_data = _student_dashboard_data(user)
    my_docs = list(leave_requests.find({
        "applicant_id": user["_id"],
        "applicant_role": STUDENT,
    }).sort("created_at", -1)) if is_student else []
    used_counts = {key: 0 for key in ANNUAL_QUOTA}
    for doc in my_docs:
        if doc.get("status") == "approved" and doc.get("leave_type") in used_counts:
            used_counts[doc["leave_type"]] += 1
    balances = [
        {
            "type": label,
            "used": used_counts[key],
            "total": ANNUAL_QUOTA[key],
            "remaining": max(ANNUAL_QUOTA[key] - used_counts[key], 0),
        }
        for key, label in LEAVE_TYPES if key in ANNUAL_QUOTA
    ] if is_student else []

    calendar_query, calendar_scope = _leave_calendar_query(user)
    leave_cal = [
        {
            "applicant": d.get("applicant_name", "-"),
            "type_label": dict(LEAVE_TYPES).get(d.get("leave_type"), "Leave"),
            "from_date": d.get("from_date", "-"),
            "to_date": d.get("to_date", "-"),
            "department": dept_map.get(d.get("department_id"), "-"),
        }
        for d in leave_requests.find(calendar_query).sort("from_date", -1).limit(50)
    ]

    return render_template(
        "modules/leave.html",
        user=user,
        role=role,
        page_title=(
            "Leave & Permission"
            if is_student
            else "Student Leave & Permission Management"
            if is_faculty
            else "Student Leave Monitoring"
        ),
        leave_types=LEAVE_TYPES,
        balances=balances,
        student_data=student_data,
        leave_cal=leave_cal,
        calendar_scope=calendar_scope,
        department_name=dept_map.get(user.get("department_id"), "Unassigned department"),
        can_apply=is_student,
        can_approve_students=is_faculty,
        is_student=is_student,
        is_faculty=is_faculty,
        is_hod=is_hod,
        year_filter=student_data["year_filter"],
        section_filter=student_data["section_filter"],
        status_filter=student_data["status_filter"],
        type_filter=student_data["type_filter"],
        history_query=student_data["history_query"],
    )


@leave_bp.route("/apply", methods=["POST"])
@roles_required(STUDENT)
def apply():
    user = g.current_user
    if not user.get("department_id"):
        flash("Your student account is not assigned to a department. Contact your department office.")
        return redirect(url_for("leave.index"))
    approver_ids = _leave_approver_ids(user)
    if not approver_ids:
        flash("No active faculty approver is assigned to your department. Contact your department office.")
        return redirect(url_for("leave.index"))

    leave_type = request.form.get("leave_type", "leave").strip()
    from_date = request.form.get("from_date", "").strip()
    to_date = request.form.get("to_date", "").strip() or from_date
    duration_note = request.form.get("duration_note", "").strip()[:60]
    start_time = request.form.get("start_time", "").strip()
    end_time = request.form.get("end_time", "").strip()
    reason = request.form.get("reason", "").strip()[:400]

    if leave_type not in dict(LEAVE_TYPES):
        flash("Invalid leave or permission type.")
        return redirect(url_for("leave.index"))
    if not from_date or len(reason) < 3:
        flash("Date and reason are required.")
        return redirect(url_for("leave.index"))
    try:
        try:
            from_dt = datetime.strptime(from_date, "%d-%m-%Y").date()
        except ValueError:
            from_dt = datetime.strptime(from_date, "%Y-%m-%d").date()
        try:
            to_dt = datetime.strptime(to_date, "%d-%m-%Y").date()
        except ValueError:
            to_dt = datetime.strptime(to_date, "%Y-%m-%d").date()
    except ValueError:
        flash("Use valid From and To dates in DD-MM-YYYY format.")
        return redirect(url_for("leave.index"))
    if to_dt < from_dt:
        flash("To date cannot be before From date.")
        return redirect(url_for("leave.index"))
    if from_dt < datetime.now(IST).date():
        flash("Leave or permission requests must start today or on a future date.")
        return redirect(url_for("leave.index"))
    if (start_time and not end_time) or (end_time and not start_time):
        flash("Provide both start and end time, or leave both blank for a full-day request.")
        return redirect(url_for("leave.index"))
    if start_time and end_time:
        try:
            start_dt = datetime.strptime(start_time, "%H:%M")
            end_dt = datetime.strptime(end_time, "%H:%M")
        except ValueError:
            flash("Use valid start and end times.")
            return redirect(url_for("leave.index"))
        if end_dt <= start_dt:
            flash("End time must be after start time.")
            return redirect(url_for("leave.index"))
        if not duration_note:
            minutes = int((end_dt - start_dt).total_seconds() // 60)
            hours, mins = divmod(minutes, 60)
            duration_note = f"{hours}h" + (f" {mins}m" if mins else "")
    elif not duration_note:
        duration_note = "Full day" if from_dt == to_dt else f"{(to_dt - from_dt).days + 1} days"

    supporting_document = None
    document_path = None
    upload = request.files.get("supporting_document")
    if leave_type == "medical" and (not upload or not upload.filename):
        flash("Upload a supporting medical document for medical leave.")
        return redirect(url_for("leave.index"))
    try:
        supporting_document, document_path = _save_supporting_document(upload)
    except ValueError as error:
        flash(str(error))
        return redirect(url_for("leave.index"))

    now = datetime.now(timezone.utc)
    from_date = from_dt.isoformat()
    to_date = to_dt.isoformat()
    request_doc = {
        "applicant_id": user["_id"],
        "applicant_name": user.get("name") or user.get("email"),
        "applicant_role": user.get("role", ""),
        "department_id": user.get("department_id"),
        "leave_type": leave_type,
        "from_date": from_date,
        "to_date": to_date,
        "duration_note": duration_note,
        "start_time": start_time,
        "end_time": end_time,
        "reason": reason,
        "substitute_id": None,
        "substitute_name": "",
        "status": "pending",
        "rejection_reason": "",
        "decided_by": None,
        "decided_by_name": "",
        "created_at": now,
        "updated_at": now,
    }
    if supporting_document:
        request_doc["supporting_document"] = supporting_document
    try:
        res = leave_requests.insert_one(request_doc)
    except Exception:
        if document_path and document_path.exists():
            document_path.unlink()
        raise
    log_action(user["_id"], "apply_leave", "leave", "leave_requests", res.inserted_id, {"type": leave_type})

    applicant_name = user.get("name") or user.get("email")
    request_message = (
        f"{applicant_name} submitted a {dict(LEAVE_TYPES)[leave_type]} request "
        f"for {_display_request_date(from_date)}."
    )
    for approver_id in approver_ids:
        create_notification(
            approver_id,
            "Leave request awaiting review",
            request_message,
            "leave",
            res.inserted_id,
            url_for("leave.index"),
        )

    flash(f"{dict(LEAVE_TYPES)[leave_type]} application submitted.")
    return redirect(url_for("leave.index"))


@leave_bp.route("/<req_id>/decide", methods=["POST"])
@roles_required(FACULTY_STAFF)
def decide(req_id):
    user = g.current_user
    try:
        oid = to_oid(req_id)
    except ValueError:
        abort(404)
    doc = leave_requests.find_one({"_id": oid, "applicant_role": STUDENT})
    if doc is None:
        abort(404)
    if not _can_approve(user, doc):
        abort(403)
    applicant = users.find_one({
        "_id": doc.get("applicant_id"),
        "role": STUDENT,
        "department_id": user.get("department_id"),
    }, {"_id": 1})
    if not applicant:
        abort(403)
    decision = request.form.get("decision", "")
    if decision not in ("approved", "rejected"):
        abort(400)
    reason = request.form.get("rejection_reason", "").strip()[:300]
    if decision == "rejected" and not reason:
        flash("Enter a reason when rejecting a student request.")
        return redirect(url_for("leave.index"))
    now = datetime.now(timezone.utc)
    attendance_status = _attendance_status_for(doc) if decision == "approved" else None
    updates = {
        "status": decision,
        "rejection_reason": reason if decision == "rejected" else "",
        "decided_by": user["_id"],
        "decided_by_name": user.get("name") or user.get("email"),
        "decided_at": now,
        "updated_at": now,
    }
    if attendance_status:
        updates["attendance_status"] = attendance_status
    status_query = {"_id": oid, "status": "pending", "applicant_role": STUDENT}
    result = leave_requests.update_one(
        {**status_query, "department_id": user.get("department_id")},
        {"$set": updates},
    )
    if result.matched_count == 0:
        flash("This application has already been processed.")
        return redirect(url_for("leave.index"))

    if attendance_status:
        attendance_records.update_many(
            {
                "user_id": doc["applicant_id"],
                "date": {"$gte": doc.get("from_date", ""), "$lte": doc.get("to_date", "")},
                "status": "absent",
            },
            {"$set": {
                "status": attendance_status,
                "leave_request_id": oid,
                "updated_at": now,
            }},
        )
    type_lbl = dict(LEAVE_TYPES).get(doc.get("leave_type"), "Leave")
    create_notification(
        doc["applicant_id"],
        f"{type_lbl} {decision}",
        f"Your {type_lbl} request ({_display_request_date(doc.get('from_date'))} to {_display_request_date(doc.get('to_date'))}) was {decision}."
        + (f" Reason: {reason}" if decision == "rejected" and reason else ""),
        "leave",
        oid,
        url_for("leave.index"),
    )
    log_action(user["_id"], f"{decision}_leave", "leave", "leave_requests", oid)
    flash(f"Application marked as {decision}.")
    return redirect(url_for("leave.index"))


@leave_bp.route("/<req_id>/cancel", methods=["POST"])
@roles_required(STUDENT)
def cancel(req_id):
    try:
        oid = to_oid(req_id)
    except ValueError:
        abort(404)
    doc = leave_requests.find_one({
        "_id": oid,
        "applicant_id": g.current_user["_id"],
        "applicant_role": STUDENT,
        "status": "pending",
    })
    if not doc:
        abort(404)
    changed = leave_requests.update_one(
        {
            "_id": oid,
            "applicant_id": g.current_user["_id"],
            "applicant_role": STUDENT,
            "status": "pending",
        },
        {"$set": {"status": "cancelled", "updated_at": datetime.now(timezone.utc)}},
    )
    if changed.modified_count != 1:
        flash("This application has already been processed.")
    else:
        log_action(g.current_user["_id"], "cancel_leave", "leave", "leave_requests", oid)
        flash("Application cancelled.")
    return redirect(url_for("leave.index"))


@leave_bp.route("/<req_id>/document", methods=["GET"])
@roles_required(STUDENT, FACULTY_STAFF, HOD)
def student_document(req_id):
    try:
        oid = to_oid(req_id)
    except ValueError:
        abort(404)
    doc = leave_requests.find_one({"_id": oid, "applicant_role": STUDENT})
    if not doc or not doc.get("supporting_document"):
        abort(404)
    user = g.current_user
    if user.get("role") == STUDENT:
        if doc.get("applicant_id") != user["_id"]:
            abort(403)
    elif not user.get("department_id") or doc.get("department_id") != user.get("department_id"):
        abort(403)
    elif not users.find_one({
        "_id": doc.get("applicant_id"),
        "role": STUDENT,
        "department_id": user.get("department_id"),
    }, {"_id": 1}):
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
