"""Booking requests, approvals, rejections, cancellations."""
from datetime import timedelta
import json
import uuid

from flask import Blueprint, current_app, g, request

from ..auth import admin_required, hod_required, login_required, optional_user
from ..db import get_db, transaction
from ..notifications import (
    notify,
    notify_campus_admins,
    notify_hods,
)
from ..services import (
    BOOKING_SELECT,
    fetch_booking,
    fetch_hall,
    find_conflicts,
    find_blocked_slots,
    find_seat_reservations,
    now,
    log_audit,
    serialize_booking,
    validate_slot,
)
from ..utils import (
    ApiError,
    get_json,
    ok,
    pagination,
    parse_date,
    parse_time,
    require_fields,
    to_int,
)

bp = Blueprint("bookings", __name__, url_prefix="/api/bookings")

BOOKING_STATUSES = (
    "PENDING_HOD", "PENDING_ADMIN", "APPROVED",
    "REJECTED_BY_HOD", "REJECTED_BY_ADMIN", "CANCELLED",
)
OPEN_STATUSES = ("PENDING_HOD", "PENDING_ADMIN", "APPROVED")
PENDING_STATUSES = ("PENDING_HOD", "PENDING_ADMIN")
STATUS_ALIASES = {
    "pending": "PENDING_HOD",
    "pending_hod": "PENDING_HOD",
    "pending_admin": "PENDING_ADMIN",
    "approved": "APPROVED",
    "rejected": "REJECTED_BY_ADMIN",
    "cancelled": "CANCELLED",
    "completed": "APPROVED",
}


@bp.post("/waitlist")
@login_required
def join_waitlist():
    _ensure_can_book()
    data = get_json()
    require_fields(data, "hall_id", "date", "start_time", "end_time")
    db = get_db()
    hall = fetch_hall(db, to_int(data["hall_id"], "hall_id"), must_be_active=True)
    d = parse_date(data["date"])
    start = parse_time(data["start_time"], "start_time")
    end = parse_time(data["end_time"], "end_time")
    validate_slot(d, start, end)
    cur = db.execute(
        "INSERT INTO waitlist (hall_id,user_id,booking_date,start_time,end_time) VALUES (?,?,?,?,?)",
        (hall["id"], g.user["id"], d.isoformat(), start, end),
    )
    return ok({"id": cur.lastrowid, "hall_id": hall["id"], "date": d.isoformat(),
               "start_time": start, "end_time": end, "status": "waiting"}, 201)


def _is_admin():
    return g.user["role"] in ("admin", "campus_admin", "super_admin")


def _ensure_can_book():
    if g.user["role"] in ("student", "security", "maintenance"):
        raise ApiError("This account has view-only access", 403, "forbidden")


def _require_role(role, message):
    if g.user["role"] != role:
        raise ApiError(message, 403, "forbidden")


def _booking_department(booking):
    return booking["department"] or booking["user_department"]


def _describe(b):
    """Human sentence used in notifications. b = row from BOOKING_SELECT."""
    return (
        f"{b['hall_name']} ({b['block_name']}) on {b['booking_date']} "
        f"from {b['start_time']} to {b['end_time']}"
    )


def _read_slot_fields(data, hall_row):
    """Shared by create + update. Returns cleaned dict."""
    d = parse_date(data.get("date") or data.get("booking_date"), "date")
    start = parse_time(data.get("start_time"), "start_time")
    end = parse_time(data.get("end_time"), "end_time")
    validate_slot(d, start, end)
    attendees = to_int(data.get("attendees"), "attendees", minimum=1, required=False)
    if attendees and attendees > hall_row["capacity"]:
        raise ApiError(
            f"{hall_row['name']} seats {hall_row['capacity']} people; you entered {attendees}",
            422,
            "capacity_exceeded",
        )
    return {"date": d.isoformat(), "start": start, "end": end, "attendees": attendees}


def _insert_booking(db, hall, fields, data, title, status, auto, series_id, recurrence_rule):
    expires_at = None
    if not auto:
        expires_at = db.execute(
            "SELECT datetime('now', ?)",
            (f"+{current_app.config['PENDING_REQUEST_TTL_HOURS']} hours",),
        ).fetchone()[0]
    cur = db.execute(
        "INSERT INTO bookings (hall_id,user_id,title,purpose,attendees,booking_date,start_time,end_time,"
        "status,decided_by,decided_at,department,facilities_requested,expires_at,series_id,recurrence_rule) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?, ?,?,?,?,?)",
        (
            hall["id"], g.user["id"], title,
            (data.get("purpose") or "").strip() or None,
            fields["attendees"], fields["date"], fields["start"], fields["end"], status,
            g.user["id"] if auto else None,
            now().strftime("%Y-%m-%d %H:%M:%S") if auto else None,
            g.user.get("department"),
            json.dumps(data.get("facilities_requested") or []),
            expires_at,
            series_id,
            recurrence_rule,
        ),
    )
    booking_id = cur.lastrowid
    log_audit(db, booking_id, g.user["id"], "submitted", status)
    booking = fetch_booking(db, booking_id)
    where = _describe(booking)
    if auto:
        notify(db, g.user["id"], booking_id, "booking_approved", "Booking confirmed",
               f"Your booking for {where} is confirmed.")
    else:
        notify(db, g.user["id"], booking_id, "booking_submitted", "Booking request submitted",
               f"Your request for {where} has been submitted and is awaiting approval.")
        if status == "PENDING_HOD":
            notify_hods(
                db, booking_id, _booking_department(booking), "approval_needed", "HOD action needed",
                f"{g.user['name']} requested {where} for \"{booking['title']}\".",
            )
        else:
            notify_campus_admins(
                db, booking_id, "approval_needed", "New booking request",
                f"{g.user['name']} requested {where} for \"{booking['title']}\".",
            )
    return booking


# ------------------------------------------------------------------ create
@bp.post("")
@login_required
def create_booking():
    _ensure_can_book()
    data = get_json()
    require_fields(data, "hall_id", "title", "start_time", "end_time")
    if not (data.get("date") or data.get("booking_date")):
        raise ApiError("Missing required field(s): date", 422, "validation_error", {"missing": ["date"]})
    title = str(data["title"]).strip()
    if not title:
        raise ApiError("title cannot be empty", 422, "validation_error")

    db = get_db()
    with transaction(db):
        hall = fetch_hall(db, to_int(data["hall_id"], "hall_id"), must_be_active=True)
        f = _read_slot_fields(data, hall)
        facilities = data.get("facilities_requested") or []
        if not isinstance(facilities, list) or not all(isinstance(item, str) for item in facilities):
            raise ApiError("facilities_requested must be an array of strings", 422, "validation_error")
        recurrence = data.get("recurrence")
        occurrences = 1
        recurrence_rule = None
        if recurrence is not None:
            if not isinstance(recurrence, dict) or recurrence.get("frequency") != "weekly":
                raise ApiError("Only weekly recurrence is supported", 422, "validation_error")
            occurrences = to_int(recurrence.get("weeks"), "recurrence.weeks", minimum=1, maximum=52)
            if "skip_conflicts" in recurrence and not isinstance(recurrence["skip_conflicts"], bool):
                raise ApiError("recurrence.skip_conflicts must be a boolean", 422, "validation_error")
            recurrence_rule = "weekly"
        skip_conflicts = bool(recurrence and recurrence.get("skip_conflicts", False))
        role = g.user["role"]
        auto = role in ("admin", "campus_admin", "super_admin") and current_app.config["AUTO_APPROVE_ADMIN"]
        if auto:
            status = "APPROVED"
        else:
            status = "PENDING_HOD"
        series_id = str(uuid.uuid4()) if occurrences > 1 else None
        created, skipped = [], []
        first_date = parse_date(f["date"])
        for offset in range(occurrences):
            occurrence_fields = dict(f)
            occurrence_fields["date"] = (first_date + timedelta(days=7 * offset)).isoformat()
            validate_slot(parse_date(occurrence_fields["date"]), f["start"], f["end"])
            conflicts = find_conflicts(
                db, hall["id"], occurrence_fields["date"], f["start"], f["end"],
                statuses=("APPROVED", "PENDING_HOD", "PENDING_ADMIN"),
            )
            seat_conflicts = find_seat_reservations(
                db, hall["id"], occurrence_fields["date"], f["start"], f["end"]
            )
            blocked = find_blocked_slots(
                db, hall["id"], occurrence_fields["date"], f["start"], f["end"]
            )
            if conflicts or seat_conflicts or blocked:
                if skip_conflicts:
                    skipped.append(occurrence_fields["date"])
                    continue
                if conflicts:
                    raise ApiError(
                        "This hall is already booked or held for part of the selected time",
                        409, "slot_unavailable",
                        {"conflicts": [{"start_time": c["start_time"], "end_time": c["end_time"]} for c in conflicts],
                         "seat_reservations": seat_conflicts,
                         "date": occurrence_fields["date"]},
                    )
                raise ApiError(
                    "This time is blocked for maintenance or an administrative hold",
                    409, "slot_blocked", {"blocked": blocked, "date": occurrence_fields["date"]},
                )
            created.append(_insert_booking(
                db, hall, occurrence_fields, data, title, status, auto, series_id, recurrence_rule
            ))
        if not created:
            raise ApiError("All recurring dates conflict with existing bookings", 409, "slot_unavailable",
                           {"skipped_dates": skipped})

    return ok(
        serialize_booking(created[0]),
        201,
        meta={"occurrences": [serialize_booking(row) for row in created],
              "skipped_dates": skipped, "series_id": series_id},
    )


# ------------------------------------------------------------------ list / read
@bp.get("")
@login_required
def list_bookings():
    """Filters: status, hall_id, block_id, date, date_from, date_to, q, user_id (admin), mine=1
    Normal users only ever see their own bookings. Admins see everything."""
    a = request.args
    where, params = [], []
    if not _is_admin():
        where.append("b.user_id=?")
        params.append(g.user["id"])
    else:
        if a.get("mine") in ("1", "true"):
            where.append("b.user_id=?")
            params.append(g.user["id"])
        elif a.get("user_id"):
            where.append("b.user_id=?")
            params.append(a.get("user_id", type=int))
    if a.get("status"):
        statuses = []
        for value in a["status"].split(","):
            if not value:
                continue
            status = STATUS_ALIASES.get(value.lower(), value.upper())
            if status not in BOOKING_STATUSES:
                raise ApiError(f"Unknown booking status: {value}", 422, "validation_error")
            statuses.append(status)
        if not statuses:
            raise ApiError("At least one valid booking status is required", 422, "validation_error")
        where.append(f"b.status IN ({','.join('?' * len(statuses))})")
        params += statuses
    if a.get("hall_id"):
        where.append("b.hall_id=?")
        params.append(a.get("hall_id", type=int))
    if a.get("block_id"):
        where.append("h.block_id=?")
        params.append(a.get("block_id", type=int))
    if a.get("date"):
        where.append("b.booking_date=?")
        params.append(parse_date(a["date"]).isoformat())
    if a.get("date_from"):
        where.append("b.booking_date>=?")
        params.append(parse_date(a["date_from"], "date_from").isoformat())
    if a.get("date_to"):
        where.append("b.booking_date<=?")
        params.append(parse_date(a["date_to"], "date_to").isoformat())
    if a.get("q"):
        where.append("(b.title LIKE ? OR u.name LIKE ? OR h.name LIKE ?)")
        params += [f"%{a['q']}%"] * 3
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    order = "DESC" if a.get("order", "desc").lower() == "desc" else "ASC"
    page, per_page = pagination()
    db = get_db()
    total = db.execute(
        f"SELECT COUNT(*) FROM bookings b JOIN halls h ON h.id=b.hall_id JOIN users u ON u.id=b.user_id{clause}",
        params,
    ).fetchone()[0]
    rows = db.execute(
        BOOKING_SELECT + clause + f" ORDER BY b.booking_date {order}, b.start_time {order}, b.id {order} LIMIT ? OFFSET ?",
        (*params, per_page, (page - 1) * per_page),
    ).fetchall()
    return ok(
        [serialize_booking(r) for r in rows],
        meta={"page": page, "per_page": per_page, "total": total},
    )


@bp.get("/hod/pending")
@hod_required
def list_hod_pending():
    _require_role("hod", "Only HODs can view pending recommendations")
    department = g.user.get("department")
    if not department:
        raise ApiError("Your HOD account has no department assigned", 403, "department_required")
    page, per_page = pagination()
    db = get_db()
    where = "b.status=? AND COALESCE(b.department,u.department)=? AND b.user_id<>?"
    params = ("PENDING_HOD", department, g.user["id"])
    total = db.execute(
        "SELECT COUNT(*) FROM bookings b JOIN users u ON u.id=b.user_id WHERE " + where,
        params,
    ).fetchone()[0]
    rows = db.execute(
        BOOKING_SELECT + " WHERE " + where
        + " ORDER BY b.booking_date,b.start_time,b.id LIMIT ? OFFSET ?",
        (*params, per_page, (page - 1) * per_page),
    ).fetchall()
    return ok(
        [serialize_booking(row) for row in rows],
        meta={"page": page, "per_page": per_page, "total": total},
    )


@bp.get("/admin/pending")
@admin_required
def list_campus_admin_pending():
    _require_role("campus_admin", "Only Campus Admins can view pending approvals")
    page, per_page = pagination()
    db = get_db()
    total = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status='PENDING_ADMIN'"
    ).fetchone()[0]
    rows = db.execute(
        BOOKING_SELECT + " WHERE b.status='PENDING_ADMIN' "
        "ORDER BY b.booking_date,b.start_time,b.id LIMIT ? OFFSET ?",
        (per_page, (page - 1) * per_page),
    ).fetchall()
    return ok(
        [serialize_booking(row) for row in rows],
        meta={"page": page, "per_page": per_page, "total": total},
    )


@bp.get("/calendar")
def calendar():
    """Occupancy feed for calendar views. Public (no personal data); logged-in users also get titles.
    Params: date_from, date_to (default: today..+30d), hall_id, block_id, include_pending=1"""
    a = request.args
    user = optional_user()
    start = parse_date(a.get("date_from") or now().date().isoformat(), "date_from")
    end = parse_date(a["date_to"], "date_to") if a.get("date_to") else None
    if end is None:
        from datetime import timedelta

        end = start + timedelta(days=30)
    if (end - start).days > 92:
        raise ApiError("Date range cannot exceed 92 days", 422, "validation_error")

    statuses = ["APPROVED"] + (
        ["PENDING_HOD", "PENDING_ADMIN"] if a.get("include_pending") in ("1", "true") else []
    )
    where = [f"b.status IN ({','.join('?' * len(statuses))})", "b.booking_date BETWEEN ? AND ?"]
    params = [*statuses, start.isoformat(), end.isoformat()]
    if a.get("hall_id"):
        where.append("b.hall_id=?")
        params.append(a.get("hall_id", type=int))
    if a.get("block_id"):
        where.append("h.block_id=?")
        params.append(a.get("block_id", type=int))
    rows = get_db().execute(
        BOOKING_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY b.booking_date, b.start_time", params
    ).fetchall()
    events = []
    for r in rows:
        ev = {
            "id": r["id"],
            "date": r["booking_date"],
            "start_time": r["start_time"],
            "end_time": r["end_time"],
            "status": r["status"],
            "hall_id": r["hall_id"],
            "hall_name": r["hall_name"],
            "block_name": r["block_name"],
        }
        if user:
            ev["title"] = r["title"]
        events.append(ev)
    return ok(events)


@bp.get("/<int:booking_id>")
@login_required
def get_booking(booking_id):
    row = fetch_booking(get_db(), booking_id)
    if not _is_admin() and row["user_id"] != g.user["id"]:
        raise ApiError("You can only view your own bookings", 403, "forbidden")
    return ok(serialize_booking(row))


# ------------------------------------------------------------------ edit (pending only)
@bp.put("/<int:booking_id>")
@login_required
def update_booking(booking_id):
    _ensure_can_book()
    """Owner can modify a request while it is still pending (admins can modify any pending request)."""
    data = get_json()
    db = get_db()
    with transaction(db):
        b = fetch_booking(db, booking_id)
        if "version" in data:
            try:
                submitted_version = int(data["version"])
            except (TypeError, ValueError):
                raise ApiError("version must be a whole number", 422, "validation_error")
            if submitted_version != b["version"]:
                raise ApiError("This booking changed while you were editing it", 409, "concurrency_conflict")
        if b["user_id"] != g.user["id"] and not _is_admin():
            raise ApiError("You can only edit your own bookings", 403, "forbidden")
        if b["status"] != "PENDING_HOD":
            raise ApiError("Only requests awaiting HOD review can be edited. Cancel and re-book instead.", 409, "invalid_state")

        title = str(data["title"]).strip() if "title" in data and data["title"] is not None else b["title"]
        if not title:
            raise ApiError("title cannot be empty", 422, "validation_error")
        merged = {
            "hall_id": data.get("hall_id", b["hall_id"]),
            "date": data.get("date") or data.get("booking_date") or b["booking_date"],
            "start_time": data.get("start_time", b["start_time"]),
            "end_time": data.get("end_time", b["end_time"]),
            "attendees": data.get("attendees", b["attendees"]),
        }
        hall = fetch_hall(db, to_int(merged["hall_id"], "hall_id"), must_be_active=True)
        f = _read_slot_fields(merged, hall)
        conflicts = find_conflicts(
            db, hall["id"], f["date"], f["start"], f["end"],
            statuses=("APPROVED", "PENDING_HOD", "PENDING_ADMIN"),
            exclude_id=booking_id,
        )
        seat_conflicts = find_seat_reservations(db, hall["id"], f["date"], f["start"], f["end"])
        if conflicts or seat_conflicts:
            raise ApiError("This hall is already booked for part of the selected time", 409, "slot_unavailable",
                           {"conflicts": [{"start_time": c["start_time"], "end_time": c["end_time"]} for c in conflicts],
                            "seat_reservations": seat_conflicts})
        blocked = find_blocked_slots(db, hall["id"], f["date"], f["start"], f["end"])
        if blocked:
            raise ApiError("This time is blocked for maintenance or an administrative hold", 409, "slot_blocked",
                           {"blocked": blocked})
        if "purpose" in data:
            purpose = (str(data["purpose"]).strip() if data["purpose"] is not None else "") or None
        else:
            purpose = b["purpose"]
        db.execute(
            "UPDATE bookings SET hall_id=?, title=?, purpose=?, attendees=?, booking_date=?, start_time=?, "
            "end_time=?, updated_at=datetime('now'), version=version+1 WHERE id=?",
            (
                hall["id"],
                title,
                purpose,
                f["attendees"],
                f["date"],
                f["start"],
                f["end"],
                booking_id,
            ),
        )
        updated = fetch_booking(db, booking_id)
        notify_hods(
            db, booking_id, _booking_department(updated), "booking_updated", "Booking request updated",
            f"{b['user_name']} updated their request: {_describe(updated)}.",
        )
    return ok(serialize_booking(updated))


# ------------------------------------------------------------------ approve / reject
@bp.post("/<int:booking_id>/hod-review")
@hod_required
def hod_review(booking_id):
    _require_role("hod", "Only HODs can review requests")
    data = get_json()
    action = str(data.get("action") or "").lower()
    remark = (data.get("remark") or "").strip()
    if action not in ("recommend", "approve", "reject", "changes"):
        raise ApiError("action must be recommend or reject", 422, "validation_error")
    if action in ("reject", "changes") and not remark:
        raise ApiError("A comment is required for this action", 422, "validation_error")
    db = get_db()
    with transaction(db):
        b = fetch_booking(db, booking_id)
        if b["status"] != "PENDING_HOD":
            raise ApiError("This request is not waiting for HOD approval", 409, "invalid_state")
        if b["user_id"] == g.user["id"]:
            raise ApiError("You cannot review your own booking request", 403, "forbidden")
        if not g.user.get("department") or _booking_department(b) != g.user["department"]:
            raise ApiError("You can only review requests from your own department", 403, "forbidden")
        if action in ("approve", "recommend"):
            db.execute(
                "UPDATE bookings SET status='PENDING_ADMIN', admin_remark=?, decided_by=?, decided_at=datetime('now'), "
                "updated_at=datetime('now'), version=version+1 WHERE id=?",
                (remark or None, g.user["id"], booking_id),
            )
            notify(db, b["user_id"], booking_id, "booking_hod_approved", "HOD approved",
                   f"Your HOD review passed for {_describe(b)}. Campus administration will make the final decision.")
            notify_campus_admins(db, booking_id, "approval_needed", "Campus Admin action needed",
                                 f"{b['user_name']}'s HOD-recommended request is ready: {_describe(b)}.")
        else:
            if action == "reject":
                db.execute(
                    "UPDATE bookings SET status='REJECTED_BY_HOD', admin_remark=?, decided_by=?, "
                    "decided_at=datetime('now'), updated_at=datetime('now'), version=version+1 WHERE id=?",
                    (remark, g.user["id"], booking_id),
                )
                notify(db, b["user_id"], booking_id, "booking_rejected", "Booking rejected by HOD",
                       f"Your request for {_describe(b)} was rejected by the HOD. Reason: {remark}")
                notify_hods(db, booking_id, _booking_department(b), "booking_rejected",
                            "Department booking rejected", f"{b['title']} was rejected. Reason: {remark}")
            else:
                db.execute(
                    "UPDATE bookings SET admin_remark=?, decided_by=?, decided_at=datetime('now'), "
                    "updated_at=datetime('now'), version=version+1 WHERE id=?",
                    (remark, g.user["id"], booking_id),
                )
                notify(db, b["user_id"], booking_id, "booking_changes_requested", "Changes requested",
                       f"Review for {_describe(b)}: {remark}")
        log_audit(db, booking_id, g.user["id"], f"hod_{action}", remark or None)
        result = fetch_booking(db, booking_id)
    return ok(serialize_booking(result))

@bp.post("/<int:booking_id>/approve")
@admin_required
def approve_booking(booking_id):
    _require_role("campus_admin", "Only Campus Admins can approve requests")
    data = get_json()
    db = get_db()
    auto_rejected = []
    with transaction(db):
        b = fetch_booking(db, booking_id)
        if b["status"] != "PENDING_ADMIN":
            raise ApiError(
                f"Only requests recommended by an HOD can be approved (this one is {b['status']})",
                409, "invalid_state",
            )
        # Re-validate: the slot might have been taken, or the time may now be in the past
        current = now()
        if b["booking_date"] < current.date().isoformat():
            raise ApiError("This request is for a past date and can no longer be approved", 409, "past_date")
        if b["booking_date"] == current.date().isoformat() and b["start_time"] <= current.strftime("%H:%M"):
            raise ApiError("This request has already started and can no longer be approved", 409, "past_time")
        conflicts = find_conflicts(db, b["hall_id"], b["booking_date"], b["start_time"], b["end_time"],
                                   exclude_id=booking_id)
        seat_conflicts = find_seat_reservations(
            db, b["hall_id"], b["booking_date"], b["start_time"], b["end_time"]
        )
        if conflicts or seat_conflicts:
            raise ApiError("Another approved booking already occupies this slot", 409, "slot_unavailable",
                           {"conflicts": [{"start_time": c["start_time"], "end_time": c["end_time"]} for c in conflicts],
                            "seat_reservations": seat_conflicts})
        blocked = find_blocked_slots(db, b["hall_id"], b["booking_date"], b["start_time"], b["end_time"])
        if blocked:
            raise ApiError("This slot is blocked by an administrative hold", 409, "slot_blocked",
                           {"blocked": blocked})

        db.execute(
            "UPDATE bookings SET status='APPROVED', admin_remark=?, decided_by=?, decided_at=datetime('now'), "
            "updated_at=datetime('now'), version=version+1 WHERE id=?",
            ((data.get("remark") or "").strip() or None, g.user["id"], booking_id),
        )
        log_audit(db, booking_id, g.user["id"], "approved",
                  (data.get("remark") or "").strip() or None)
        remark = f" Note from admin: {data['remark'].strip()}" if (data.get("remark") or "").strip() else ""
        notify(db, b["user_id"], booking_id, "booking_approved", "Booking approved",
               f"Your booking for {_describe(b)} has been approved.{remark}")
        notify_hods(db, booking_id, _booking_department(b), "booking_approved", "Booking approved",
                    f"{b['title']} was approved by Campus Admin.")

        # competing pending requests for the same slot can never be approved now -> close them politely
        for other in find_conflicts(db, b["hall_id"], b["booking_date"], b["start_time"], b["end_time"],
                                    statuses=PENDING_STATUSES, exclude_id=booking_id):
            db.execute(
                "UPDATE bookings SET status='REJECTED_BY_ADMIN', admin_remark=?, decided_by=?, decided_at=datetime('now'), "
                "updated_at=datetime('now'), version=version+1 WHERE id=?",
                ("Automatically declined: the slot was allotted to another booking.", g.user["id"], other["id"]),
            )
            ob = fetch_booking(db, other["id"])
            log_audit(db, other["id"], g.user["id"], "auto_rejected",
                      "Automatically declined because the slot was allotted to another booking.")
            notify(db, ob["user_id"], ob["id"], "booking_rejected", "Booking not approved",
                   f"Your request for {_describe(ob)} could not be approved because the slot was allotted "
                   f"to another booking. Please choose a different time or hall.")
            notify_hods(db, ob["id"], _booking_department(ob), "booking_rejected", "Booking not approved",
                        f"{ob['title']} was declined because another request took the slot.")
            auto_rejected.append(ob["id"])
        result = fetch_booking(db, booking_id)
    return ok(serialize_booking(result), meta={"auto_rejected_booking_ids": auto_rejected})


@bp.post("/<int:booking_id>/reject")
@admin_required
def reject_booking(booking_id):
    _require_role("campus_admin", "Only Campus Admins can reject requests")
    data = get_json()
    remark = (data.get("remark") or data.get("reason") or "").strip()
    if not remark:
        raise ApiError("Please give a reason for rejecting the request", 422, "validation_error",
                       {"missing": ["remark"]})
    db = get_db()
    with transaction(db):
        b = fetch_booking(db, booking_id)
        if b["status"] != "PENDING_ADMIN":
            raise ApiError(
                f"Only requests recommended by an HOD can be rejected (this one is {b['status']})",
                409, "invalid_state",
            )
        db.execute(
            "UPDATE bookings SET status='REJECTED_BY_ADMIN', admin_remark=?, decided_by=?, decided_at=datetime('now'), "
            "updated_at=datetime('now'), version=version+1 WHERE id=?",
            (remark, g.user["id"], booking_id),
        )
        log_audit(db, booking_id, g.user["id"], "rejected", remark)
        notify(db, b["user_id"], booking_id, "booking_rejected", "Booking rejected",
               f"Your request for {_describe(b)} was not approved. Reason: {remark}")
        notify_hods(db, booking_id, _booking_department(b), "booking_rejected", "Booking rejected",
                    f"{b['title']} was rejected by Campus Admin. Reason: {remark}")
        result = fetch_booking(db, booking_id)
    return ok(serialize_booking(result))


# ------------------------------------------------------------------ cancel
@bp.post("/<int:booking_id>/cancel")
@login_required
def cancel_booking(booking_id):
    _ensure_can_book()
    data = get_json()
    reason = (data.get("reason") or "").strip()
    db = get_db()
    with transaction(db):
        b = fetch_booking(db, booking_id)
        by_admin = _is_admin()
        if b["user_id"] != g.user["id"] and not by_admin:
            raise ApiError("You can only cancel your own bookings", 403, "forbidden")
        if b["status"] not in OPEN_STATUSES:
            raise ApiError(f"A {b['status']} booking cannot be cancelled", 409, "invalid_state")
        if by_admin and b["user_id"] != g.user["id"] and not reason:
            raise ApiError("Please give a reason when cancelling someone else's booking", 422, "validation_error",
                           {"missing": ["reason"]})

        n = now()
        started = (b["booking_date"], b["start_time"]) <= (n.date().isoformat(), n.strftime("%H:%M"))
        if started and not by_admin:
            raise ApiError("This event has already started and can no longer be cancelled", 409, "already_started")

        was_approved = b["status"] == "APPROVED"
        db.execute(
            "UPDATE bookings SET status='CANCELLED', cancel_reason=?, cancelled_by=?, cancelled_at=datetime('now'), "
            "updated_at=datetime('now'), version=version+1 WHERE id=?",
            (reason or None, g.user["id"], booking_id),
        )
        log_audit(db, booking_id, g.user["id"], "cancelled", reason or None)
        extra = f" Reason: {reason}" if reason else ""
        if b["user_id"] == g.user["id"]:
            notify(db, b["user_id"], booking_id, "booking_cancelled", "Booking cancelled",
                   f"You cancelled your booking for {_describe(b)}.{extra}")
        else:
            notify(db, b["user_id"], booking_id, "booking_cancelled", "Booking cancelled by administrator",
                   f"Your booking for {_describe(b)} was cancelled by the administrator.{extra}")
        notify_hods(db, booking_id, _booking_department(b), "booking_cancelled", "Booking cancelled",
                    f"{b['title']} was cancelled.{extra}")
        notify_campus_admins(db, booking_id, "booking_cancelled", "Booking cancelled",
                             f"{b['title']} was cancelled.{extra}", exclude_user_id=g.user["id"])
        if was_approved:
            waiters = db.execute(
                "SELECT id,user_id FROM waitlist WHERE hall_id=? AND booking_date=? "
                "AND start_time=? AND end_time=? AND status='waiting' ORDER BY id",
                (b["hall_id"], b["booking_date"], b["start_time"], b["end_time"]),
            ).fetchall()
            for waiter in waiters:
                notify(db, waiter["user_id"], booking_id, "waitlist_available",
                       "A waitlisted slot is now available",
                       f"{b['hall_name']} is available for {_describe(b)}.")
                db.execute("UPDATE waitlist SET status='notified' WHERE id=?", (waiter["id"],))
        result = fetch_booking(db, booking_id)
    return ok(serialize_booking(result))


# ------------------------------------------------------------------ admin dashboard numbers
@bp.get("/stats/summary")
@admin_required
def stats():
    db = get_db()
    by_status = {status: 0 for status in BOOKING_STATUSES}
    for r in db.execute("SELECT status, COUNT(*) c FROM bookings GROUP BY status"):
        by_status[r["status"]] = r["c"]
    today = now().date().isoformat()
    upcoming = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status='APPROVED' AND booking_date>=?", (today,)
    ).fetchone()[0]
    today_n = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status='APPROVED' AND booking_date=?", (today,)
    ).fetchone()[0]
    popular = [
        dict(r)
        for r in db.execute(
            "SELECT h.id AS hall_id, h.name AS hall_name, bl.name AS block_name, COUNT(*) AS bookings "
            "FROM bookings b JOIN halls h ON h.id=b.hall_id JOIN blocks bl ON bl.id=h.block_id "
            "WHERE b.status='APPROVED' GROUP BY h.id ORDER BY bookings DESC LIMIT 5"
        )
    ]
    return ok({"by_status": by_status, "upcoming_approved": upcoming, "today_approved": today_n,
               "most_booked_halls": popular})
