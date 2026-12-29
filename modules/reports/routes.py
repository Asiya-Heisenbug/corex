import calendar as pycal
import csv
import io
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, Response, g, render_template, request
from database import (
    complaints, connect_comments, connect_posts, departments, event_attendance,
    event_registrations, event_volunteers, events, gate_passes, hall_bookings, latecomers,
)
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, SUPER_ADMIN, roles_required,
)

reports_bp = Blueprint("reports", __name__, url_prefix="/reports")
IST = ZoneInfo("Asia/Kolkata")
ALLOWED_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, EVENT_COORDINATOR, FACULTY_STAFF)


def _period_bounds(period, year, month):
    if period == "year":
        start_local = datetime(year, 1, 1, tzinfo=IST)
        end_local = datetime(year + 1, 1, 1, tzinfo=IST)
        label = f"Year {year}"
    else:
        start_local = datetime(year, month, 1, tzinfo=IST)
        next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
        end_local = datetime(next_y, next_m, 1, tzinfo=IST)
        label = f"{pycal.month_name[month]} {year}"
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), label


def _collect_analytics(user, start_utc, end_utc):
    role = user.get("role")
    dept_scope = {}
    owner_scope = {}
    include_operational_metrics = role in (SUPER_ADMIN, CAMPUS_ADMIN, HOD)
    if role == HOD:
        dept_scope = {"department_id": user["department_id"]} if user.get("department_id") else {"_id": None}
    elif role in (FACULTY_STAFF, EVENT_COORDINATOR):
        owner_scope = {"organizer_id": user["_id"]}

    # Events & Registrations
    ev_query = {**dept_scope, **owner_scope, "start_at": {"$gte": start_utc, "$lt": end_utc}}
    ev_list = list(events.find(ev_query, {"_id": 1, "status": 1, "department_id": 1, "capacity": 1}))
    ev_ids = [e["_id"] for e in ev_list]
    total_events = len(ev_list)
    approved_events = sum(1 for e in ev_list if e.get("status") == "approved")

    reg_count = event_registrations.count_documents({"event_id": {"$in": ev_ids}}) if ev_ids else 0
    att_count = event_attendance.count_documents({"event_id": {"$in": ev_ids}}) if ev_ids else 0
    vol_count = event_volunteers.count_documents({"event_id": {"$in": ev_ids}, "status": "accepted"}) if ev_ids else 0
    att_rate = round((att_count / reg_count) * 100, 1) if reg_count else 0.0

    # Feedback engagement
    fb_docs = list(event_registrations.find({"event_id": {"$in": ev_ids}, "feedback": {"$ne": None}}, {"feedback": 1})) if ev_ids else []
    scores = [f["feedback"].get("overall") for f in fb_docs if isinstance(f.get("feedback"), dict) and isinstance(f["feedback"].get("overall"), int)]
    avg_rating = round(sum(scores) / len(scores), 2) if scores else 0.0

    # Latecomers
    late_total = (
        latecomers.count_documents({**dept_scope, "arrival_at": {"$gte": start_utc, "$lt": end_utc}})
        if include_operational_metrics else 0
    )

    # Gate passes / Leave statistics
    gp_base = {**dept_scope, "created_at": {"$gte": start_utc, "$lt": end_utc}}
    gp_total = gate_passes.count_documents(gp_base) if include_operational_metrics else 0
    gp_approved = gate_passes.count_documents({**gp_base, "status": {"$in": ["APPROVED", "EXITED", "CLOSED"]}}) if include_operational_metrics else 0
    gp_pending = gate_passes.count_documents({**gp_base, "status": {"$regex": "^PENDING"}}) if include_operational_metrics else 0

    # Hall bookings & Complaints
    bookings_total = hall_bookings.count_documents({
        **dept_scope,
        "start_at": {"$gte": start_utc, "$lt": end_utc},
        "status": {"$ne": "cancelled"},
    }) if include_operational_metrics else 0
    complaints_open = complaints.count_documents({
        **dept_scope,
        "status": {"$nin": ["resolved", "closed", "withdrawn", "rejected"]},
    }) if include_operational_metrics else 0

    # Campus Connect readership
    post_scope = {}
    if role == HOD:
        post_scope = {
            "$or": [
                {"channel": "announcements"},
                {"channel": "department", "department_id": user.get("department_id")},
            ],
        }
    elif role not in (SUPER_ADMIN, CAMPUS_ADMIN):
        post_scope = {"_id": None}
    post_query = {
        **post_scope,
        "created_at": {"$gte": start_utc, "$lt": end_utc},
        "status": "active",
    }
    if include_operational_metrics:
        visible_posts = list(connect_posts.find(post_query, {"_id": 1}))
        posts_count = len(visible_posts)
        comments_count = connect_comments.count_documents({
            "post_id": {"$in": [post["_id"] for post in visible_posts]},
            "created_at": {"$gte": start_utc, "$lt": end_utc},
        }) if visible_posts else 0
    else:
        posts_count = 0
        comments_count = 0

    # Department-wise performance
    dept_map = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}
    dept_rows = []
    for did, dname in sorted(dept_map.items(), key=lambda x: x[1]):
        if role not in (SUPER_ADMIN, CAMPUS_ADMIN, HOD):
            continue
        if role == HOD and did != user.get("department_id"):
            continue
        d_events = sum(1 for e in ev_list if e.get("department_id") == did)
        d_late = (
            latecomers.count_documents({"department_id": did, "arrival_at": {"$gte": start_utc, "$lt": end_utc}})
            if include_operational_metrics else 0
        )
        if d_events or d_late:
            dept_rows.append({"department": dname, "events": d_events, "latecomers": d_late})

    return {
        "total_events": total_events,
        "approved_events": approved_events,
        "registrations": reg_count,
        "attendance": att_count,
        "attendance_rate": att_rate,
        "volunteers": vol_count,
        "feedback_count": len(scores),
        "avg_rating": avg_rating,
        "latecomers": late_total,
        "gate_total": gp_total,
        "gate_approved": gp_approved,
        "gate_pending": gp_pending,
        "bookings": bookings_total,
        "complaints_open": complaints_open,
        "connect_posts": posts_count,
        "connect_comments": comments_count,
        "dept_rows": dept_rows,
    }


@reports_bp.route("/", methods=["GET"])
@roles_required(*ALLOWED_ROLES)
def index():
    now_local = datetime.now(IST)
    period = request.args.get("period", "month")
    if period not in ("month", "year"):
        period = "month"
    try:
        year = int(request.args.get("year", now_local.year))
        month = int(request.args.get("month", now_local.month))
    except ValueError:
        year, month = now_local.year, now_local.month
    month = max(1, min(12, month))

    start_utc, end_utc, label = _period_bounds(period, year, month)
    data = _collect_analytics(g.current_user, start_utc, end_utc)
    role = g.current_user.get("role")
    if role in (SUPER_ADMIN, CAMPUS_ADMIN):
        scope_label = "Campus-wide"
    elif role == HOD:
        scope_label = "Department-wide"
    elif role == FACULTY_STAFF:
        scope_label = "Your events"
    elif role == EVENT_COORDINATOR:
        scope_label = "Your events"
    else:
        scope_label = "Assigned scope"

    return render_template(
        "modules/reports.html",
        role=g.current_user.get("role"),
        scope_label=scope_label,
        period=period,
        year=year,
        month=month,
        period_label=label,
        months=[(i, pycal.month_name[i]) for i in range(1, 13)],
        data=data,
    )


@reports_bp.route("/export.csv", methods=["GET"])
@roles_required(*ALLOWED_ROLES)
def export_csv():
    now_local = datetime.now(IST)
    period = request.args.get("period", "month")
    try:
        year = int(request.args.get("year", now_local.year))
        month = int(request.args.get("month", now_local.month))
    except ValueError:
        year, month = now_local.year, now_local.month
    month = max(1, min(12, month))

    start_utc, end_utc, label = _period_bounds(period, year, month)
    data = _collect_analytics(g.current_user, start_utc, end_utc)

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["COREX Reports & Analytics", label])
    w.writerow([])
    w.writerow(["Metric", "Value"])
    for key in (
        "total_events", "approved_events", "registrations", "attendance",
        "attendance_rate", "volunteers", "feedback_count", "avg_rating",
        "latecomers", "gate_total", "gate_approved", "gate_pending",
        "bookings", "complaints_open", "connect_posts", "connect_comments",
    ):
        w.writerow([key.replace("_", " ").title(), data[key]])
    w.writerow([])
    w.writerow(["Department", "Events", "Latecomers"])
    for row in data["dept_rows"]:
        w.writerow([row["department"], row["events"], row["latecomers"]])

    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = f"attachment; filename=corex_report_{period}_{year}_{month}.csv"
    return resp
