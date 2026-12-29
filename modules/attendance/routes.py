import csv
import io
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for
from database import (
    attendance_assignments, attendance_corrections, attendance_records, attendance_sessions,
    departments, latecomers, leave_requests, users, to_oid,
)
from services.audit import log_action
from services.notifications import create_notification
from services.timetable import get_department_schedule
from services.permissions import (
    CAMPUS_ADMIN, FACULTY_STAFF, HOD, STUDENT, SUPER_ADMIN, login_required, roles_required,
)

attendance_bp = Blueprint("attendance", __name__, url_prefix="/attendance")
IST = ZoneInfo("Asia/Kolkata")
MARKERS = (HOD, FACULTY_STAFF)
STATUS_CHOICES = ("present", "absent", "od")
ADMIN_ROLES = (CAMPUS_ADMIN, SUPER_ADMIN)


def _parse_attendance_date(value):
    raw = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
            return parsed.isoformat(), parsed
        except ValueError:
            continue
    return None, None


def _faculty_can_mark(user, department_id):
    if user.get("role") != FACULTY_STAFF:
        return False
    if not department_id or department_id != user.get("department_id"):
        return False
    query = {
        "faculty_id": user["_id"],
        "department_id": department_id,
        "is_active": True,
    }
    return attendance_assignments.find_one(query, {"_id": 1}) is not None


@attendance_bp.route("/", methods=["GET"])
@roles_required(*(MARKERS + (STUDENT,) + ADMIN_ROLES))
def index():
    user = g.current_user
    role = user.get("role")
    can_mark = role == FACULTY_STAFF
    can_request_correction = role == HOD or role == FACULTY_STAFF
    can_decide_corrections = role == HOD
    can_view_analytics = role in (HOD, CAMPUS_ADMIN, SUPER_ADMIN)
    can_assign_attendance = role == HOD
    has_attendance_assignment = False
    assigned_slots = []
    faculty_assignments = []
    assignable_faculty = []
    now_local = datetime.now(IST)
    today_local = now_local.date()
    requested_date = request.args.get("date", now_local.strftime("%Y-%m-%d")).strip()
    selected_date, selected_dt = _parse_attendance_date(requested_date)
    if selected_date is None:
        selected_date = today_local.isoformat()
        selected_dt = today_local
    can_mark_selected_day = selected_dt == today_local
    dept_filter = request.args.get("department_id", "").strip()
    if role in (FACULTY_STAFF, HOD):
        dept_filter = str(user["department_id"]) if user.get("department_id") else ""
    dept_list = list(departments.find({}).sort("name", 1))
    dept_map = {d["_id"]: d["name"] for d in dept_list}
    schedule = None
    schedule_dept = dept_filter
    if not schedule_dept and user.get("department_id"):
        schedule_dept = str(user["department_id"])
    schedule_name = next(
        (d["name"] for d in dept_list if str(d["_id"]) == schedule_dept),
        None,
    )
    if schedule_name:
        schedule = get_department_schedule(schedule_name, datetime.combine(selected_dt, datetime.min.time()).strftime("%A"))

    if can_assign_attendance:
        department_id = user.get("department_id")
        if department_id:
            assignable_faculty = list(users.find(
                {"role": FACULTY_STAFF, "department_id": department_id, "is_active": True},
                {"name": 1, "email": 1},
            ).sort("name", 1))
            assignments_by_faculty = {}
            for assignment in attendance_assignments.find({"department_id": department_id}):
                faculty = users.find_one({
                    "_id": assignment.get("faculty_id"),
                    "role": FACULTY_STAFF,
                    "department_id": department_id,
                }, {"name": 1, "email": 1})
                if not faculty:
                    continue
                faculty_key = faculty["_id"]
                row = assignments_by_faculty.get(faculty_key)
                if row is None:
                    assignments_by_faculty[faculty_key] = {
                        "id": str(faculty_key),
                        "faculty": faculty.get("name") or faculty.get("email") or "-",
                        "is_active": assignment.get("is_active", True),
                    }
                else:
                    row["is_active"] = row["is_active"] or assignment.get("is_active", True)
            faculty_assignments = sorted(
                assignments_by_faculty.values(),
                key=lambda row: row["faculty"].casefold(),
            )

    if role == FACULTY_STAFF:
        has_attendance_assignment = _faculty_can_mark(user, user.get("department_id"))
        if has_attendance_assignment:
            assigned_slots = list((schedule or {}).get("slots", []))

    # Student / Personal Attendance Summary
    my_records = list(attendance_records.find({"user_id": user["_id"]}).sort("date", -1).limit(60))
    if role == STUDENT and my_records:
        applications = leave_requests.find({
            "applicant_id": user["_id"],
            "status": "approved",
            "attendance_status": {"$in": ["excused", "od"]},
        }, {"from_date": 1, "to_date": 1, "attendance_status": 1})
        for application in applications:
            for record in my_records:
                if (
                    record.get("status") == "absent"
                    and application.get("from_date", "") <= record.get("date", "") <= application.get("to_date", "")
                ):
                    record["status"] = application["attendance_status"]
    counted_records = [r for r in my_records if r.get("status") != "excused"]
    total_classes = len(counted_records)
    present_count = sum(1 for r in counted_records if r.get("status") in ("present", "od", "late"))
    absences = [r for r in counted_records if r.get("status") == "absent"]
    att_pct = round((present_count / total_classes) * 100, 1) if total_classes else 100.0

    # Late-entry records for student
    my_late_count = 0
    if role == STUDENT and user.get("roll_no"):
        my_late_count = latecomers.count_documents({"student_id": user["roll_no"].upper()})

    # Staff / Admin: daily sessions & department-wise attendance
    sessions = []
    dept_analytics = []
    members = []
    corrections = []
    if role in MARKERS or role in ADMIN_ROLES:
        s_query = {"date": selected_date}
        if role == HOD:
            s_query["department_id"] = user.get("department_id")
            if not user.get("department_id"):
                s_query["_id"] = None
        elif role == FACULTY_STAFF:
            s_query["department_id"] = user.get("department_id")
            s_query["marked_by"] = user["_id"]
            if not user.get("department_id"):
                s_query["_id"] = None
        elif dept_filter:
            try:
                s_query["department_id"] = to_oid(dept_filter)
            except ValueError:
                pass
        for s in attendance_sessions.find(s_query).sort("created_at", -1).limit(30):
            recs = list(attendance_records.find({"session_id": s["_id"]}))
            p_cnt = sum(1 for r in recs if r.get("status") in ("present", "od", "late"))
            sessions.append({
                "id": str(s["_id"]),
                "subject": s.get("subject_name", "-"),
                "date": s.get("date", "-"),
                "period": s.get("period", "-"),
                "department": dept_map.get(s.get("department_id"), "-"),
                "faculty": s.get("marked_by_name", "-"),
                "present": p_cnt,
                "total": len(recs),
            })

        # Department-wise analytics are restricted to HOD and administrators.
        if can_view_analytics:
            analytics_depts = dept_list
            if role == HOD:
                analytics_depts = [d for d in dept_list if d["_id"] == user.get("department_id")]
            elif dept_filter:
                try:
                    selected_oid = to_oid(dept_filter)
                    analytics_depts = [d for d in dept_list if d["_id"] == selected_oid]
                except ValueError:
                    pass
            for d in analytics_depts:
                d_recs = list(attendance_records.find({"department_id": d["_id"]}, {"status": 1}))
                if d_recs:
                    d_pres = sum(1 for r in d_recs if r.get("status") in ("present", "od", "late"))
                    dept_analytics.append({
                        "department": d["name"],
                        "total": len(d_recs),
                        "pct": round((d_pres / len(d_recs)) * 100, 1),
                    })

        # Members to mark
        if role == FACULTY_STAFF:
            if user.get("department_id"):
                u_query = {
                    "is_active": True,
                    "role": STUDENT,
                    "department_id": user["department_id"],
                }
                members = list(users.find(
                    u_query,
                    {"name": 1, "roll_no": 1, "department_id": 1},
                ).sort("name", 1).limit(80))

        # Pending correction requests
        c_query = {"status": "pending"}
        if role in (HOD, FACULTY_STAFF):
            c_query["department_id"] = user.get("department_id")
            if not user.get("department_id"):
                c_query["_id"] = None
        for c in attendance_corrections.find(c_query).sort("created_at", 1).limit(30):
            corrections.append({
                "id": str(c["_id"]),
                "user_name": c.get("user_name", "-"),
                "date": c.get("date", "-"),
                    "department": dept_map.get(c.get("department_id"), "-"),
                "reason": c.get("reason", ""),
                "requested_status": c.get("requested_status", "present"),
            })

    my_corrections = list(attendance_corrections.find({"user_id": user["_id"]}).sort("created_at", -1).limit(10))

    return render_template(
        "modules/attendance.html",
        role=role,
        can_mark=can_mark,
        selected_date=selected_date,
        dept_filter=dept_filter,
        departments=dept_list,
        dept_map=dept_map,
        total_classes=total_classes,
        present_count=present_count,
        att_pct=att_pct,
        absences=absences,
        my_records=my_records,
        my_late_count=my_late_count,
        sessions=sessions,
        dept_analytics=dept_analytics,
        members=members,
        corrections=corrections,
        my_corrections=my_corrections,
        status_choices=STATUS_CHOICES,
        can_request_correction=can_request_correction,
        can_decide_corrections=can_decide_corrections,
        schedule=schedule,
        can_view_analytics=can_view_analytics,
        can_assign_attendance=can_assign_attendance,
        assignable_faculty=assignable_faculty,
        faculty_assignments=faculty_assignments,
        has_attendance_assignment=has_attendance_assignment,
        assigned_slots=assigned_slots,
        can_mark_selected_day=can_mark_selected_day,
        today_date=today_local.isoformat(),
    )


@attendance_bp.route("/mark", methods=["POST"])
@roles_required(*MARKERS)
def mark_session():
    user = g.current_user
    if user.get("role") == HOD:
        abort(403)
    date_str, parsed_date = _parse_attendance_date(request.form.get("date", "").strip())
    subject = request.form.get("subject_name", "").strip()[:100]
    period = request.form.get("period", "").strip()[:20]

    if not date_str or len(subject) < 2 or not period:
        flash("Select a class period and subject, and provide a valid date.")
        return redirect(url_for("attendance.index"))
    if parsed_date != datetime.now(IST).date():
        flash("Attendance can be recorded only for today's date.")
        return redirect(url_for("attendance.index"))

    dept_id = user.get("department_id")
    if not dept_id or not _faculty_can_mark(user, dept_id):
        abort(403)
    department = departments.find_one({"_id": dept_id}, {"name": 1})
    if not department:
        abort(403)
    schedule = get_department_schedule(
        department["name"],
        parsed_date.strftime("%A"),
    )
    if not any(
        slot.get("period") == period and slot.get("subject") == subject
        for slot in schedule.get("slots", [])
    ):
        flash("Choose a period and subject from your department's timetable for today.")
        return redirect(url_for("attendance.index"))

    eligible_students = list(users.find(
        {"is_active": True, "role": STUDENT, "department_id": dept_id},
        {"_id": 1},
    ).sort("name", 1).limit(80))
    eligible_ids = {student["_id"] for student in eligible_students}
    submitted_statuses = {}
    for key, value in request.form.items():
        if not key.startswith("status_"):
            continue
        if value not in STATUS_CHOICES:
            abort(400)
        try:
            student_id = to_oid(key[len("status_"):])
        except ValueError:
            abort(400)
        if student_id not in eligible_ids:
            abort(403)
        submitted_statuses[student_id] = value
    if not submitted_statuses:
        flash("Mark attendance for at least one student.")
        return redirect(url_for("attendance.index"))

    now = datetime.now(timezone.utc)
    existing = attendance_sessions.find_one({
        "date": date_str,
        "subject_name": subject,
        "period": period,
        "department_id": dept_id,
    })
    if existing:
        sess_id = existing["_id"]
        attendance_sessions.update_one(
            {"_id": sess_id},
            {"$set": {
                "marked_by": user["_id"],
                "marked_by_name": user.get("name") or user.get("email"),
                "updated_at": now,
            }},
        )
    else:
        sess = attendance_sessions.insert_one({
            "date": date_str,
            "subject_name": subject,
            "period": period,
            "department_id": dept_id,
            "marked_by": user["_id"],
            "marked_by_name": user.get("name") or user.get("email"),
            "created_at": now,
            "updated_at": now,
        })
        sess_id = sess.inserted_id

    count = 0
    for uid, val in submitted_statuses.items():
        attendance_records.update_one(
            {"session_id": sess_id, "user_id": uid},
            {"$set": {
                "session_id": sess_id,
                "user_id": uid,
                "department_id": dept_id,
                "date": date_str,
                "subject_name": subject,
                "status": val,
                "marked_by": user["_id"],
                "marked_at": now,
            }},
            upsert=True,
        )
        count += 1

    log_action(user["_id"], "mark_attendance", "attendance", "attendance_sessions", sess_id, {"count": count})
    flash(f"Attendance saved for {count} member(s).")
    return redirect(url_for("attendance.index", date=date_str))


@attendance_bp.route("/assignment", methods=["POST"])
@roles_required(HOD)
def assign_attendance():
    user = g.current_user
    department_id = user.get("department_id")
    if not department_id:
        abort(403)
    faculty_id = request.form.get("faculty_id", "").strip()
    if not faculty_id:
        flash("Select a faculty member.")
        return redirect(url_for("attendance.index"))
    try:
        faculty_oid = to_oid(faculty_id)
    except ValueError:
        abort(404)
    faculty = users.find_one({
        "_id": faculty_oid,
        "role": FACULTY_STAFF,
        "department_id": department_id,
        "is_active": True,
    })
    if not faculty:
        abort(403)
    already_assigned = _faculty_can_mark(faculty, department_id)
    attendance_assignments.update_one(
        {
            "faculty_id": faculty_oid,
            "department_id": department_id,
            "period": {"$exists": False},
            "subject_name": {"$exists": False},
        },
        {"$set": {
            "faculty_id": faculty_oid,
            "department_id": department_id,
            "is_active": True,
            "assigned_by": user["_id"],
            "updated_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )
    if not already_assigned:
        create_notification(
            faculty_oid,
            "Attendance marking assigned",
            "You can now mark attendance for students in your department using the department timetable.",
            "attendance",
            None,
            url_for("attendance.index"),
        )
    flash("Faculty attendance access assigned.")
    return redirect(url_for("attendance.index"))


@attendance_bp.route("/assignment/<faculty_id>/deactivate", methods=["POST"])
@roles_required(HOD)
def deactivate_assignment(faculty_id):
    user = g.current_user
    try:
        faculty_oid = to_oid(faculty_id)
    except ValueError:
        abort(404)
    department_id = user.get("department_id")
    if not department_id:
        abort(403)
    assignment = attendance_assignments.find_one({
        "faculty_id": faculty_oid,
        "department_id": department_id,
    })
    if not assignment:
        abort(403)
    attendance_assignments.update_many(
        {"faculty_id": faculty_oid, "department_id": department_id},
        {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc)}},
    )
    flash("Faculty attendance access removed.")
    return redirect(url_for("attendance.index"))


@attendance_bp.route("/correction", methods=["POST"])
@login_required
def request_correction():
    user = g.current_user
    if user.get("role") not in MARKERS:
        abort(403)
    date_str, parsed_date = _parse_attendance_date(request.form.get("date", "").strip())
    requested_status = request.form.get("requested_status", "present").strip()
    reason = request.form.get("reason", "").strip()[:300]
    if not date_str or len(reason) < 3 or requested_status not in STATUS_CHOICES:
        flash("Provide a valid DD-MM-YYYY date, status, and reason.")
        return redirect(url_for("attendance.index"))

    res = attendance_corrections.insert_one({
        "user_id": user["_id"],
        "user_name": user.get("name") or user.get("email"),
        "department_id": user.get("department_id"),
        "date": date_str,
        "requested_status": requested_status,
        "reason": reason,
        "status": "pending",
        "created_at": datetime.now(timezone.utc),
    })
    log_action(user["_id"], "request_attendance_correction", "attendance", "attendance_corrections", res.inserted_id)
    flash("Attendance correction request submitted.")
    return redirect(url_for("attendance.index"))


@attendance_bp.route("/correction/<corr_id>/decide", methods=["POST"])
@roles_required(HOD)
def decide_correction(corr_id):
    user = g.current_user
    try:
        oid = to_oid(corr_id)
    except ValueError:
        abort(404)
    doc = attendance_corrections.find_one({"_id": oid})
    if doc is None:
        abort(404)
    department_id = user.get("department_id")
    if not department_id or doc.get("department_id") != department_id:
        abort(403)
    decision = request.form.get("decision", "")
    if decision not in ("approved", "rejected"):
        abort(400)
    attendance_corrections.update_one(
        {"_id": oid},
        {"$set": {"status": decision, "decided_by": user["_id"], "decided_at": datetime.now(timezone.utc)}},
    )
    if decision == "approved":
        attendance_records.update_many(
            {"user_id": doc["user_id"], "date": doc["date"]},
            {"$set": {"status": doc.get("requested_status", "present")}},
        )
    create_notification(
        doc["user_id"],
        f"Attendance correction {decision}",
        f"Your attendance correction request for {doc.get('date')} was {decision}.",
        "attendance",
        oid,
        url_for("attendance.index"),
    )
    flash(f"Correction request {decision}.")
    return redirect(url_for("attendance.index"))


@attendance_bp.route("/export.csv", methods=["GET"])
@roles_required(*(MARKERS + ADMIN_ROLES))
def export_csv():
    user = g.current_user
    if user.get("role") == FACULTY_STAFF:
        if not attendance_assignments.find_one({
            "faculty_id": user["_id"],
            "department_id": user.get("department_id"),
            "is_active": True,
        }, {"_id": 1}):
            abort(403)
    requested_date = request.args.get("date", datetime.now(IST).strftime("%Y-%m-%d")).strip()
    date_str, parsed_date = _parse_attendance_date(requested_date)
    if not date_str:
        abort(400)

    dept_filter = request.args.get("department_id", "").strip()
    u_query = {"is_active": True, "role": STUDENT}
    if user.get("role") in (HOD, FACULTY_STAFF):
        department_id = user.get("department_id")
        if not department_id:
            u_query["_id"] = None
        else:
            u_query["department_id"] = department_id
    elif dept_filter:
        try:
            u_query["department_id"] = to_oid(dept_filter)
        except ValueError:
            abort(400)

    students = list(users.find(u_query, {"name": 1, "roll_no": 1}).sort("name", 1))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", parsed_date.strftime("%d-%m-%Y")])
    w.writerow([])
    w.writerow(["Student Name", "Roll Number", "Status", "Attendance Percentage"])
    for student in students:
        records = list(attendance_records.find({"user_id": student["_id"]}).sort("date", -1))
        day_records = [r for r in records if r.get("date") == date_str]
        status = day_records[0].get("status", "not marked") if day_records else "not marked"
        attended = sum(1 for r in records if r.get("status") in ("present", "od", "late"))
        percentage = round((attended / len(records)) * 100, 1) if records else 0.0
        w.writerow([
            student.get("name", "-"),
            student.get("roll_no", "-"),
            status.capitalize(),
            f"{percentage}%",
        ])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = "attachment; filename=attendance_report.csv"
    return resp
