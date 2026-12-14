"""Business rules shared by the route modules."""
import json
import re
from datetime import datetime, timedelta

from flask import current_app

from .utils import ApiError, to_hhmm, to_minutes

BOOKING_SELECT = """
SELECT b.*, h.name AS hall_name, h.capacity AS hall_capacity, h.block_id AS block_id,
       bl.name AS block_name, u.name AS user_name, u.email AS user_email,
       u.department AS user_department
FROM bookings b
JOIN halls h   ON h.id  = b.hall_id
JOIN blocks bl ON bl.id = h.block_id
JOIN users u   ON u.id  = b.user_id
"""


def now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(current_app.config["TIMEZONE"]))
    except Exception:
        return datetime.now()


def log_audit(db, booking_id, actor_id, action, details=None):
    db.execute(
        "INSERT INTO audit_logs (booking_id,actor_id,action,details) VALUES (?,?,?,?)",
        (booking_id, actor_id, action, details),
    )


def serialize_hall(row):
    d = dict(row)
    d["facilities"] = json.loads(d.get("facilities") or "[]")
    d["photos"] = [
        f"/api/admin/hall-photos/{filename}"
        for filename in json.loads(d.get("photos") or "[]")
        if isinstance(filename, str)
        and re.fullmatch(r"hall_\d+_[a-f0-9]+\.(jpg|png|webp)", filename)
    ]
    d["is_active"] = bool(d["is_active"])
    return d


def serialize_booking(row, include_user=True):
    r = dict(row)
    out = {
        "id": r["id"],
        "title": r["title"],
        "purpose": r["purpose"],
        "attendees": r["attendees"],
        "date": r["booking_date"],
        "start_time": r["start_time"],
        "end_time": r["end_time"],
        "status": r["status"],
        "admin_remark": r["admin_remark"],
        "cancel_reason": r["cancel_reason"],
        "decided_at": r["decided_at"],
        "cancelled_at": r["cancelled_at"],
        "completed_at": r.get("completed_at"),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "version": r.get("version", 1),
        "department": r.get("department"),
        "series_id": r.get("series_id"),
        "recurrence_rule": r.get("recurrence_rule"),
        "hall": {
            "id": r["hall_id"],
            "name": r["hall_name"],
            "capacity": r["hall_capacity"],
            "block_id": r["block_id"],
            "block_name": r["block_name"],
        },
    }
    if include_user:
        out["requested_by"] = {
            "id": r["user_id"],
            "name": r["user_name"],
            "email": r["user_email"],
            "department": r["user_department"],
        }
    return out


def fetch_booking(db, booking_id):
    row = db.execute(BOOKING_SELECT + " WHERE b.id = ?", (booking_id,)).fetchone()
    if row is None:
        raise ApiError("Booking not found", 404, "not_found")
    return row


def fetch_hall(db, hall_id, must_be_active=False):
    row = db.execute("SELECT * FROM halls WHERE id = ?", (hall_id,)).fetchone()
    if row is None:
        raise ApiError("Hall not found", 404, "not_found")
    if must_be_active and not row["is_active"]:
        raise ApiError("This hall is currently not available for booking", 409, "hall_inactive")
    return row


def validate_slot(d, start, end):
    """d: datetime.date, start/end: 'HH:MM'. Raises ApiError if the slot breaks any rule."""
    cfg = current_app.config
    s, e = to_minutes(start), to_minutes(end)
    open_m, close_m = to_minutes(cfg["OPEN_TIME"]), to_minutes(cfg["CLOSE_TIME"])
    step = cfg["SLOT_MINUTES"]

    if e <= s:
        raise ApiError("end_time must be after start_time", 422, "validation_error")
    if s < open_m or e > close_m:
        raise ApiError(
            f"Halls can only be booked between {cfg['OPEN_TIME']} and {cfg['CLOSE_TIME']}",
            422,
            "outside_hours",
        )
    if s % step or e % step:
        raise ApiError(f"Times must be on {step}-minute boundaries", 422, "validation_error")
    if e - s < cfg["MIN_DURATION_MINUTES"]:
        raise ApiError(
            f"Minimum booking length is {cfg['MIN_DURATION_MINUTES']} minutes", 422, "validation_error"
        )
    if e - s > cfg["MAX_DURATION_MINUTES"]:
        raise ApiError(
            f"Maximum booking length is {cfg['MAX_DURATION_MINUTES'] // 60} hours", 422, "validation_error"
        )

    n = now()
    today = n.date()
    if d < today:
        raise ApiError("Cannot book a date in the past", 422, "past_date")
    if d > today + timedelta(days=cfg["MAX_ADVANCE_DAYS"]):
        raise ApiError(
            f"Bookings can be made at most {cfg['MAX_ADVANCE_DAYS']} days in advance", 422, "too_far_ahead"
        )
    if d == today and s < n.hour * 60 + n.minute:
        raise ApiError("That start time has already passed today", 422, "past_time")


def find_conflicts(db, hall_id, date_str, start, end, statuses=("APPROVED",), exclude_id=None):
    marks = ",".join("?" * len(statuses))
    sql = (
        f"SELECT b.id, b.title, b.start_time, b.end_time, b.status FROM bookings b "
        f"JOIN halls h ON h.id=b.hall_id "
        f"WHERE b.hall_id=? AND b.booking_date=? AND b.status IN ({marks}) "
        "AND datetime(b.booking_date || ' ' || b.start_time) "
        "< datetime(? || ' ' || ?, '+' || h.buffer_minutes || ' minutes') "
        "AND datetime(b.booking_date || ' ' || b.end_time, '+' || h.buffer_minutes || ' minutes') "
        "> datetime(? || ' ' || ?)"
    )
    params = [hall_id, date_str, *statuses, date_str, end, date_str, start]
    if exclude_id is not None:
        sql += " AND b.id != ?"
        params.append(exclude_id)
    return [dict(r) for r in db.execute(sql + " ORDER BY b.start_time", params).fetchall()]


def find_blocked_slots(db, hall_id, date_str, start, end):
    """Check maintenance and other administratively blocked time ranges."""
    rows = db.execute(
        "SELECT bs.id, bs.reason, bs.start_at, bs.end_at FROM blocked_slots bs "
        "JOIN halls h ON h.id=bs.hall_id "
        "WHERE bs.hall_id=? "
        "AND datetime(bs.start_at) < datetime(? || ' ' || ?, '+' || h.buffer_minutes || ' minutes') "
        "AND datetime(bs.end_at) > datetime(? || ' ' || ?, '-' || h.buffer_minutes || ' minutes') "
        "ORDER BY bs.start_at",
        (hall_id, date_str, end, date_str, start),
    ).fetchall()
    return [dict(r) for r in rows]


def find_seat_reservations(db, hall_id, date_str, start, end):
    rows = db.execute(
        "SELECT sr.id,sr.start_time,sr.end_time FROM seat_reservations sr "
        "JOIN halls h ON h.id=sr.hall_id "
        "WHERE sr.hall_id=? AND sr.booking_date=? AND sr.status='confirmed' "
        "AND datetime(sr.booking_date || ' ' || sr.start_time) "
        "< datetime(? || ' ' || ?, '+' || h.buffer_minutes || ' minutes') "
        "AND datetime(sr.booking_date || ' ' || sr.end_time, '+' || h.buffer_minutes || ' minutes') "
        "> datetime(? || ' ' || ?)",
        (hall_id, date_str, date_str, end, date_str, start),
    ).fetchall()
    return [dict(row) for row in rows]


def free_ranges(busy, open_time, close_time):
    """busy: list of (start,end) 'HH:MM'. Returns merged free ranges within opening hours."""
    cursor = to_minutes(open_time)
    close_m = to_minutes(close_time)
    out = []
    for s, e in sorted((to_minutes(a), to_minutes(b)) for a, b in busy):
        if s > cursor:
            out.append({"start_time": to_hhmm(cursor), "end_time": to_hhmm(min(s, close_m))})
        cursor = max(cursor, e)
    if cursor < close_m:
        out.append({"start_time": to_hhmm(cursor), "end_time": to_hhmm(close_m)})
    return out


def slot_grid(date_obj, bookings):
    """Fixed-size slot list (free / pending / booked / past) - handy for any calendar UI."""
    cfg = current_app.config
    step = cfg["SLOT_MINUTES"]
    n = now()
    slots = []
    for m in range(to_minutes(cfg["OPEN_TIME"]), to_minutes(cfg["CLOSE_TIME"]), step):
        s, e = to_hhmm(m), to_hhmm(m + step)
        status = "free"
        overlapping = [b for b in bookings if b["start_time"] < e and b["end_time"] > s]
        if any(b["status"] == "APPROVED" for b in overlapping):
            status = "booked"
        elif any(b["status"] == "blocked" for b in overlapping):
            status = "blocked"
        elif overlapping:
            status = "pending"
        if status == "free" and (
            date_obj < n.date() or (date_obj == n.date() and m + step <= n.hour * 60 + n.minute)
        ):
            status = "past"
        slots.append({"start_time": s, "end_time": e, "status": status})
    return slots
