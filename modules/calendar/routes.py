import calendar as pycal
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from database import academic_calendar, events, to_oid
from services.audit import log_action
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, HOD, SUPER_ADMIN, login_required,
)

calendar_bp = Blueprint("calendar", __name__, url_prefix="/calendar")
IST = ZoneInfo("Asia/Kolkata")
MANAGERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, EVENT_COORDINATOR)
CATEGORIES = (
    ("academic", "Academic"),
    ("holiday", "Holiday"),
    ("exam", "Examination"),
    ("deadline", "Important Deadline"),
)
CAT_BADGES = {
    "holiday": "calendar-badge-holiday",
    "exam": "calendar-badge-exam",
    "deadline": "status-pending",
    "academic": "",
    "event": "status-approved",
}


def _utc(v):
    if v.tzinfo is None:
        return v.replace(tzinfo=timezone.utc)
    return v.astimezone(timezone.utc)


def _local(v):
    return _utc(v).astimezone(IST)


@calendar_bp.route("/", methods=["GET"])
@login_required
def index():
    user = g.current_user
    now_local = datetime.now(IST)
    try:
        year = int(request.args.get("year", now_local.year))
        month = int(request.args.get("month", now_local.month))
    except ValueError:
        year, month = now_local.year, now_local.month
    month = max(1, min(12, month))
    view_mode = request.args.get("view", "month")
    if view_mode not in ("month", "year"):
        view_mode = "month"
    cat_filter = request.args.get("category", "").strip()

    if view_mode == "year":
        start_local = datetime(year, 1, 1, tzinfo=IST)
        end_local = datetime(year + 1, 1, 1, tzinfo=IST)
    else:
        start_local = datetime(year, month, 1, tzinfo=IST)
        next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
        end_local = datetime(next_y, next_m, 1, tzinfo=IST)

    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)

    cal_query = {
        "start_at": {"$gte": start_utc, "$lt": end_utc},
        "is_archived": {"$ne": True},
    }
    if cat_filter and cat_filter != "event":
        cal_query["category"] = cat_filter

    entries = []
    if cat_filter != "event":
        for row in academic_calendar.find(cal_query).sort("start_at", 1):
            loc = _local(row["start_at"])
            entries.append({
                "id": str(row["_id"]),
                "title": row["title"],
                "category": row.get("category", "academic"),
                "category_label": dict(CATEGORIES).get(row.get("category", "academic"), "Academic"),
                "badge": CAT_BADGES.get(row.get("category", "academic"), ""),
                "date": loc.strftime("%d-%m-%Y"),
                "day": loc.day,
                "month_name": loc.strftime("%B"),
                "description": row.get("description", ""),
                "can_delete": user["role"] in MANAGERS,
                "is_event": False,
                "url": "",
            })

    if not cat_filter or cat_filter == "event":
        for ev in events.find({
            "status": "approved",
            "start_at": {"$gte": start_utc, "$lt": end_utc},
        }).sort("start_at", 1):
            loc = _local(ev["start_at"])
            entries.append({
                "id": str(ev["_id"]),
                "title": ev["title"],
                "category": "event",
                "category_label": "College Event",
                "badge": "status-approved",
                "date": loc.strftime("%d-%m-%Y · %I:%M %p"),
                "day": loc.day,
                "month_name": loc.strftime("%B"),
                "description": f"Venue: {ev.get('venue_code', '-')}",
                "can_delete": False,
                "is_event": True,
                "url": url_for("events.event_detail", event_id=str(ev["_id"])),
            })

    entries.sort(key=lambda x: (x["month_name"], x["day"]))

    # Month grid data
    by_day = {}
    for item in entries:
        by_day.setdefault(item["day"], []).append(item)

    month_weeks = pycal.monthcalendar(year, month) if view_mode == "month" else []
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)

    # Upcoming deadlines & holidays (next 90 days)
    upcoming_deadlines = [
        {
            "title": d["title"],
            "date": _local(d["start_at"]).strftime("%d-%m-%Y"),
            "category": dict(CATEGORIES).get(d.get("category", "deadline"), "Deadline"),
        }
        for d in academic_calendar.find({
            "category": {"$in": ["deadline", "holiday", "exam"]},
            "start_at": {"$gte": datetime.now(timezone.utc)},
            "is_archived": {"$ne": True},
        }).sort("start_at", 1).limit(8)
    ]

    return render_template(
        "modules/calendar.html",
        view_mode=view_mode,
        year=year,
        month=month,
        month_name=pycal.month_name[month],
        prev_y=prev_y,
        prev_m=prev_m,
        next_y=next_y,
        next_m=next_m,
        month_weeks=month_weeks,
        by_day=by_day,
        entries=entries,
        upcoming_deadlines=upcoming_deadlines,
        categories=CATEGORIES,
        cat_filter=cat_filter,
        can_manage=user["role"] in MANAGERS,
    )


@calendar_bp.route("/add", methods=["POST"])
@login_required
def add_entry():
    user = g.current_user
    if user["role"] not in MANAGERS:
        abort(403)
    title = request.form.get("title", "").strip()[:120]
    category = request.form.get("category", "academic").strip()
    date_str = request.form.get("date", "").strip()
    description = request.form.get("description", "").strip()[:300]
    if len(title) < 2 or category not in dict(CATEGORIES):
        flash("Provide a valid title and category.")
        return redirect(url_for("calendar.index"))
    try:
        parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid date format.")
        return redirect(url_for("calendar.index"))

    start_at = datetime.combine(parsed, time(9, 0), tzinfo=IST).astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    res = academic_calendar.insert_one({
        "title": title,
        "category": category,
        "start_at": start_at,
        "end_at": start_at,
        "description": description,
        "created_by": user["_id"],
        "created_at": now,
    })
    log_action(user["_id"], "add_calendar_entry", "calendar", "academic_calendar", res.inserted_id)
    flash("Calendar entry added.")
    return redirect(url_for("calendar.index", year=parsed.year, month=parsed.month))


@calendar_bp.route("/<entry_id>/delete", methods=["POST"])
@login_required
def delete_entry(entry_id):
    user = g.current_user
    if user["role"] not in MANAGERS:
        abort(403)
    try:
        oid = to_oid(entry_id)
    except ValueError:
        abort(404)
    result = academic_calendar.update_one(
        {"_id": oid, "is_archived": {"$ne": True}},
        {"$set": {
            "is_archived": True,
            "archived_at": datetime.now(timezone.utc),
            "archived_by": user["_id"],
        }},
    )
    if result.matched_count == 0:
        abort(404)
    log_action(user["_id"], "archive_calendar_entry", "calendar", "academic_calendar", oid)
    flash("Calendar entry archived.")
    return redirect(url_for("calendar.index"))
