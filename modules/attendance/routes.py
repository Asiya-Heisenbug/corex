import csv
import io
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for
from database import (
    attendance_corrections, attendance_records, attendance_sessions,
    departments, latecomers, users, to_oid,
)
from services.audit import log_action
from services.notifications import create_notification
from services.timetable import get_department_schedule
from services.permissions import (
    CAMPUS_ADMIN, FACULTY_STAFF, HOD, STUDENT, SUPER_ADMIN, login_required, roles_required,
)

attendance_bp = Blueprint("attendance", __name__, url_prefix="/attendance")
IST = ZoneInfo("Asia/Kolkata")
MARKERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF)
STATUS_CHOICES = ("present", "absent", "late", "od")


@attendance_bp.route("/", methods=["GET"])
@roles_required(*(MARKERS + (STUDENT,)))
def index():
    user = g.current_user
    role = user.get("role")
    can_mark = role in MARKERS
    now_local = datetime.now(IST)
    selected_date = request.args.get("date", now_local.strftime("%Y-%m-%d")).strip()
    dept_filter = request.args.get("department_id", "").strip()
    if not dept_filter and role in (FACULTY_STAFF, HOD) and user.get("department_id"):
        dept_filter = str(user["department_id"])
    dept_list = list(departments.find({}).sort("name", 1))
    dept_map = {d["_id"]: d["name"] for d in dept_list}

    # Student / Personal Attendance Summary
    my_records = list(attendance_records.find({"user_id": user["_id"]}).sort("date", -1).limit(60))
    total_classes = len(my_records)
    present_count = sum(1 for r in my_records if r.get("status") in ("present", "od", "late"))
    absences = [r for r in my_records if r.get("status") == "absent"]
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
    if can_mark:
        s_query = {"date": selected_date}
        if role == HOD and user.get("department_id"):
            s_query["department_id"] = user["department_id"]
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

        # Department-wise analytics
        for d in dept_list:
            if role == HOD and d["_id"] != user.get("department_id"):
                continue
            d_recs = list(attendance_records.find({"department_id": d["_id"]}, {"status": 1}))
            if d_recs:
                d_pres = sum(1 for r in d_recs if r.get("status") in ("present", "od", "late"))
                dept_analytics.append({
                    "department": d["name"],
                    "total": len(d_recs),
                    "pct": round((d_pres / len(d_recs)) * 100, 1),
                })

        # Members to mark
        u_query = {"is_active": True, "role": {"$in": [STUDENT, FACULTY_STAFF]}}
        if role == HOD and user.get("department_id"):
            u_query["department_id"] = user["department_id"]
        elif dept_filter:
            try:
                u_query["department_id"] = to_oid(dept_filter)
            except ValueError:
                pass
        members = list(users.find(u_query, {"name": 1, "roll_no": 1, "role": 1, "department_id": 1}).sort("name", 1).limit(80))

        # Pending correction requests
        c_query = {"status": "pending"}
        for c in attendance_corrections.find(c_query).sort("created_at", 1).limit(30):
            corrections.append({
                "id": str(c["_id"]),
                "user_name": c.get("user_name", "-"),
                "date": c.get("date", "-"),
                "reason": c.get("reason", ""),
                "requested_status": c.get("requested_status", "present"),
            })

    my_corrections = list(attendance_corrections.find({"user_id": user["_id"]}).sort("created_at", -1).limit(10))

    return render_template(
        "modules/attendance.html",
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
    )


@attendance_bp.route("/mark", methods=["POST"])
@roles_required(*MARKERS)
def mark_session():
    user = g.current_user
    date_str = request.form.get("date", "").strip()
    subject = request.form.get("subject_name", "").strip()[:100]
    period = request.form.get("period", "1").strip()[:20]
    dept_raw = request.form.get("department_id", "").strip()

    if not date_str or len(subject) < 2:
        flash("Date and subject/session name are required.")
        return redirect(url_for("attendance.index"))

    dept_id = user.get("department_id")
    if dept_raw:
        try:
            dept_id = to_oid(dept_raw)
        except ValueError:
            pass

    now = datetime.now(timezone.utc)
    sess = attendance_sessions.insert_one({
        "date": date_str,
        "subject_name": subject,
        "period": period,
        "department_id": dept_id,
        "marked_by": user["_id"],
        "marked_by_name": user.get("name") or user.get("email"),
        "created_at": now,
    })

    count = 0
    for key, val in request.form.items():
        if not key.startswith("status_") or val not in STATUS_CHOICES:
            continue
        uid_str = key.replace("status_", "", 1)
        try:
            uid = to_oid(uid_str)
        except ValueError:
            continue
        attendance_records.update_one(
            {"session_id": sess.inserted_id, "user_id": uid},
            {"$set": {
                "session_id": sess.inserted_id,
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

    log_action(user["_id"], "mark_attendance", "attendance", "attendance_sessions", sess.inserted_id, {"count": count})
    flash(f"Attendance saved for {count} member(s).")
    return redirect(url_for("attendance.index", date=date_str))


@attendance_bp.route("/correction", methods=["POST"])
@login_required
def request_correction():
    user = g.current_user
    date_str = request.form.get("date", "").strip()
    requested_status = request.form.get("requested_status", "present").strip()
    reason = request.form.get("reason", "").strip()[:300]
    if not date_str or len(reason) < 3 or requested_status not in STATUS_CHOICES:
        flash("Provide a valid date, status, and reason.")
        return redirect(url_for("attendance.index"))

    res = attendance_corrections.insert_one({
        "user_id": user["_id"],
        "user_name": user.get("name") or user.get("email"),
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
@roles_required(*MARKERS)
def decide_correction(corr_id):
    user = g.current_user
    try:
        oid = to_oid(corr_id)
    except ValueError:
        abort(404)
    doc = attendance_corrections.find_one({"_id": oid})
    if doc is None:
        abort(404)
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
@roles_required(*MARKERS)
def export_csv():
    rows = list(attendance_records.find({}).sort("date", -1).limit(500))
    u_map = {u["_id"]: u.get("name", "-") for u in users.find({}, {"name": 1})}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Subject", "Member", "Status"])
    for r in rows:
        w.writerow([r.get("date", "-"), r.get("subject_name", "-"), u_map.get(r.get("user_id"), "-"), r.get("status", "-")])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = "attachment; filename=attendance_report.csv"
    return resp
