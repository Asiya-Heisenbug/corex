import calendar
import csv
import io
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for
from config import Config
from database import departments, faculty_attendance, to_oid, users
from services.audit import log_action
from services.permissions import (
    CAMPUS_ADMIN, FACULTY_STAFF, HOD, SUPER_ADMIN, roles_required,
)

faculty_attendance_bp = Blueprint("faculty_attendance", __name__, url_prefix="/faculty/attendance")
IST = ZoneInfo(Config.CAMPUS_TIMEZONE)

FACULTY_HUB_ROLES = (FACULTY_STAFF, HOD, CAMPUS_ADMIN, SUPER_ADMIN)
LATE_CUTOFF = time(9, 15)


def _today_ist():
    return datetime.now(IST)


def _month_bounds(ym_str):
    try:
        year, month = map(int, ym_str.split("-"))
        if not (1 <= month <= 12):
            raise ValueError
    except Exception:
        now = _today_ist()
        year, month = now.year, now.month
    first_wd, num_days = calendar.monthrange(year, month)
    # Convert Python weekday (0=Mon..6=Sun) to Sun-first or Mon-first; let's use Mon-first (0..6)
    return year, month, first_wd, num_days


@faculty_attendance_bp.route("/", methods=["GET"])
@roles_required(*FACULTY_HUB_ROLES)
def index():
    user = g.current_user
    now_ist = _today_ist()
    today_str = now_ist.strftime("%Y-%m-%d")
    is_manager = user["role"] in (HOD, CAMPUS_ADMIN, SUPER_ADMIN)
    faculty_options = []
    if is_manager:
        faculty_query = {"role": FACULTY_STAFF, "is_active": True}
        if user["role"] == HOD:
            if user.get("department_id"):
                faculty_query["department_id"] = user["department_id"]
            else:
                faculty_query["_id"] = None
        faculty_options = list(users.find(
            faculty_query,
            {"name": 1, "email": 1, "department_id": 1},
        ).sort("name", 1))
    selected_faculty = user
    requested_faculty_id = request.args.get("faculty_id", "").strip()
    if is_manager and faculty_options:
        if requested_faculty_id:
            try:
                selected_oid = to_oid(requested_faculty_id)
            except ValueError:
                abort(400)
            selected_faculty = next(
                (person for person in faculty_options if person["_id"] == selected_oid),
                None,
            )
            if not selected_faculty:
                abort(403)
        else:
            selected_faculty = faculty_options[0]
    elif requested_faculty_id and is_manager:
        abort(403)
    elif is_manager:
        selected_faculty = {"_id": None, "name": "No faculty available"}

    ym = request.args.get("month") or now_ist.strftime("%Y-%m")
    year, month, first_wd, num_days = _month_bounds(ym)
    ym_norm = f"{year:04d}-{month:02d}"

    attendance_query = {"user_id": selected_faculty["_id"]}
    if selected_faculty.get("department_id"):
        attendance_query["department_id"] = selected_faculty["department_id"]
    has_selected_faculty = selected_faculty["_id"] is not None
    today_rec = faculty_attendance.find_one({**attendance_query, "date_str": today_str}) if has_selected_faculty else None

    month_recs = list(faculty_attendance.find({
        **attendance_query,
        "date_str": {"$regex": f"^{ym_norm}-"},
    })) if has_selected_faculty else []
    rec_by_day = {r["date_str"]: r for r in month_recs}

    cells = [None] * first_wd
    counts = {"present": 0, "late": 0, "on_duty": 0, "on_leave": 0, "absent": 0}
    for day in range(1, num_days + 1):
        ds = f"{ym_norm}-{day:02d}"
        rec = rec_by_day.get(ds)
        st = rec["status"] if rec else ""
        if st in counts:
            counts[st] += 1
        cells.append({
            "day": day,
            "date_str": ds,
            "status": st,
            "is_today": ds == today_str,
            "in_time": rec["check_in_at"].astimezone(IST).strftime("%I:%M %p") if rec and rec.get("check_in_at") else "",
            "out_time": rec["check_out_at"].astimezone(IST).strftime("%I:%M %p") if rec and rec.get("check_out_at") else "",
        })

    worked = counts["present"] + counts["late"] + counts["on_duty"]
    total_marked = worked + counts["on_leave"] + counts["absent"]
    pct = round((worked / total_marked) * 100) if total_marked else 100

    # HOD / Admin department presence board
    team_board = []
    if is_manager:
        team_q = {"role": FACULTY_STAFF, "is_active": True}
        if user["role"] == HOD:
            if user.get("department_id"):
                team_q["department_id"] = user["department_id"]
            else:
                team_q["_id"] = None
        dept_map = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}
        staff_list = list(users.find(team_q, {"name": 1, "email": 1, "role": 1, "department_id": 1}).sort("name", 1).limit(120))
        today_all = {r["user_id"]: r for r in faculty_attendance.find({"date_str": today_str})}
        for s in staff_list:
            r = today_all.get(s["_id"])
            team_board.append({
                "id": str(s["_id"]),
                "name": s.get("name") or s.get("email"),
                "role": s.get("role"),
                "department": dept_map.get(s.get("department_id"), "Institutional"),
                "status": r["status"] if r else "not_marked",
                "in_time": r["check_in_at"].astimezone(IST).strftime("%I:%M %p") if r and r.get("check_in_at") else "—",
                "out_time": r["check_out_at"].astimezone(IST).strftime("%I:%M %p") if r and r.get("check_out_at") else "—",
            })

    return render_template(
        "modules/faculty_attendance.html",
        user=user,
        today_str=today_str,
        today_rec=today_rec,
        ym=ym_norm,
        month_label=f"{calendar.month_name[month]} {year}",
        cells=cells,
        counts=counts,
        pct=pct,
        team_board=team_board,
        is_manager=is_manager,
        faculty_options=faculty_options,
        selected_faculty=selected_faculty,
        can_self_attend=user["role"] == FACULTY_STAFF and selected_faculty["_id"] == user["_id"],
    )


@faculty_attendance_bp.route("/checkin", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def checkin():
    user = g.current_user
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    existing = faculty_attendance.find_one({"user_id": user["_id"], "date_str": today_str})
    if existing and existing.get("check_in_at"):
        flash("You have already checked in today.", "ok")
        return redirect(url_for("faculty_attendance.index"))

    status = "late" if now_ist.time() > LATE_CUTOFF else "present"
    note = request.form.get("location_note", "").strip()[:120] or "Campus Check-In"
    faculty_attendance.update_one(
        {"user_id": user["_id"], "date_str": today_str},
        {"$set": {
            "user_id": user["_id"],
            "department_id": user.get("department_id"),
            "date_str": today_str,
            "status": status,
            "check_in_at": now_utc,
            "mode": "self_checkin",
            "location_note": note,
            "updated_at": now_utc,
        }},
        upsert=True,
    )
    log_action(user["_id"], "faculty_checkin", "faculty_attendance", "faculty_attendance", user["_id"], {"status": status})
    flash(f"Checked in at {now_ist.strftime('%I:%M %p')} ({status.title()}).", "ok")
    return redirect(url_for("faculty_attendance.index"))


@faculty_attendance_bp.route("/checkout", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def checkout():
    user = g.current_user
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    rec = faculty_attendance.find_one({"user_id": user["_id"], "date_str": today_str})
    if not rec or not rec.get("check_in_at"):
        flash("Check in first before checking out.", "err")
        return redirect(url_for("faculty_attendance.index"))

    faculty_attendance.update_one(
        {"_id": rec["_id"]},
        {"$set": {"check_out_at": now_utc, "updated_at": now_utc}},
    )
    log_action(user["_id"], "faculty_checkout", "faculty_attendance", "faculty_attendance", rec["_id"])
    flash(f"Checked out at {now_ist.strftime('%I:%M %p')}.", "ok")
    return redirect(url_for("faculty_attendance.index"))


@faculty_attendance_bp.route("/team-mark", methods=["POST"])
@roles_required(HOD, CAMPUS_ADMIN, SUPER_ADMIN)
def team_mark():
    user = g.current_user
    try:
        target_id = to_oid(request.form.get("user_id"))
    except ValueError:
        abort(404)
    target_query = {"_id": target_id, "role": FACULTY_STAFF, "is_active": True}
    if user["role"] == HOD:
        department_id = user.get("department_id")
        if not department_id:
            abort(403)
        target_query["department_id"] = department_id
    target = users.find_one(target_query, {"_id": 1, "department_id": 1})
    if not target:
        abort(403)
    status = request.form.get("status", "present")
    if status not in ("present", "late", "on_duty", "on_leave", "absent"):
        abort(400)
    today_str = _today_ist().strftime("%Y-%m-%d")
    now_utc = datetime.now(timezone.utc)
    faculty_attendance.update_one(
        {"user_id": target_id, "date_str": today_str},
        {"$set": {
            "user_id": target_id,
            "department_id": target.get("department_id"),
            "date_str": today_str,
            "status": status,
            "mode": "hod_marked",
            "marked_by": user["_id"],
            "updated_at": now_utc,
        }},
        upsert=True,
    )
    log_action(user["_id"], "hod_mark_attendance", "faculty_attendance", "faculty_attendance", target_id, {"status": status})
    flash("Faculty attendance status updated.", "ok")
    return redirect(url_for("faculty_attendance.index"))


@faculty_attendance_bp.route("/export.csv", methods=["GET"])
@roles_required(HOD, CAMPUS_ADMIN, SUPER_ADMIN)
def export_csv():
    user = g.current_user
    ym = request.args.get("month") or _today_ist().strftime("%Y-%m")
    team_q = {"role": FACULTY_STAFF, "is_active": True}
    if user["role"] == HOD:
        if not user.get("department_id"):
            team_q["_id"] = None
        else:
            team_q["department_id"] = user["department_id"]
    staff_map = {u["_id"]: u for u in users.find(team_q, {"name": 1, "email": 1})}
    recs = list(faculty_attendance.find({
        "user_id": {"$in": list(staff_map.keys())},
        "date_str": {"$regex": f"^{ym}-"},
    }).sort("date_str", 1))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Faculty", "Email", "Status", "Check-In (IST)", "Check-Out (IST)", "Mode"])
    for r in recs:
        u = staff_map.get(r["user_id"], {})
        ci = r["check_in_at"].astimezone(IST).strftime("%I:%M %p") if r.get("check_in_at") else ""
        co = r["check_out_at"].astimezone(IST).strftime("%I:%M %p") if r.get("check_out_at") else ""
        writer.writerow([r["date_str"], u.get("name", ""), u.get("email", ""), r.get("status", ""), ci, co, r.get("mode", "")])

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=faculty_attendance_{ym}.csv"},
    )
