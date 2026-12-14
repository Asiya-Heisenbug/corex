"""Database-backed seat selection and reservations for student ticket bookings."""
import string

from flask import Blueprint, g, request

from ..auth import login_required
from ..db import IntegrityError, get_db, transaction
from ..notifications import notify
from ..services import fetch_hall, find_blocked_slots, find_conflicts, validate_slot
from ..utils import ApiError, ok, parse_date, require_fields, to_int

bp = Blueprint("seats", __name__, url_prefix="/api")

SESSIONS = {
    "morning": ("08:00", "12:00", "Morning"),
    "afternoon": ("12:00", "16:00", "Afternoon"),
    "evening": ("16:00", "20:00", "Evening"),
}
ACTIVE_BOOKING_STATUSES = ("APPROVED", "PENDING_HOD", "PENDING_ADMIN")


def _session(key):
    session = SESSIONS.get(str(key or "").lower())
    if session is None:
        raise ApiError("session must be morning, afternoon, or evening", 422, "validation_error")
    return session


def _row_label(index):
    label = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        label = string.ascii_uppercase[remainder] + label
    return label


def _availability(db, hall_id, date, session_key, start, end, capacity, user_id):
    assigned = db.execute(
        "SELECT sa.seat_number,sr.user_id FROM seat_assignments sa "
        "JOIN seat_reservations sr ON sr.id=sa.reservation_id "
        "WHERE sa.hall_id=? AND sa.booking_date=? AND sa.session_key=? AND sr.status='confirmed'",
        (hall_id, date, session_key),
    ).fetchall()
    booked = {row["seat_number"]: row["user_id"] for row in assigned}
    hall_conflicts = find_conflicts(
        db, hall_id, date, start, end, statuses=ACTIVE_BOOKING_STATUSES
    )
    blocked = find_blocked_slots(db, hall_id, date, start, end)
    if hall_conflicts or blocked:
        booked = {number: owner for number, owner in booked.items()}
        full_hall = True
    else:
        full_hall = False

    columns = 14
    seats = []
    for number in range(1, capacity + 1):
        row_index = (number - 1) // columns + 1
        status = "booked" if full_hall or number in booked else "available"
        if number in booked and booked[number] == user_id:
            status = "mine"
        seats.append({
            "number": number,
            "row": _row_label(row_index),
            "position": (number - 1) % columns + 1,
            "status": status,
        })
    return seats, hall_conflicts, blocked


@bp.get("/halls/<int:hall_id>/seat-layout")
@login_required
def seat_layout(hall_id):
    date = parse_date(request.args.get("date"), "date")
    session_key = str(request.args.get("session") or "").lower()
    start, end, label = _session(session_key)
    validate_slot(date, start, end)
    db = get_db()
    hall = db.execute(
        "SELECT h.*,b.name AS block_name FROM halls h JOIN blocks b ON b.id=h.block_id WHERE h.id=?",
        (hall_id,),
    ).fetchone()
    if hall is None:
        raise ApiError("Hall not found", 404, "not_found")
    if not hall["is_active"] or hall["status"] != "active":
        raise ApiError("This hall is not available for seat reservations", 409, "hall_inactive")
    seats, conflicts, blocked = _availability(
        db, hall_id, date.isoformat(), session_key, start, end, hall["capacity"], g.user["id"]
    )
    return ok({
        "hall": {
            "id": hall["id"], "name": hall["name"], "capacity": hall["capacity"],
            "block_name": hall["block_name"], "building": hall["building"] or hall["block_name"],
            "floor": hall["floor"], "status": hall["status"],
        },
        "date": date.isoformat(),
        "session": {"key": session_key, "label": label, "start_time": start, "end_time": end},
        "seats": seats,
        "available_count": sum(seat["status"] == "available" for seat in seats),
        "conflicts": conflicts,
        "blocked": blocked,
    })


@bp.post("/seat-reservations")
@login_required
def create_seat_reservation():
    data = request.get_json(silent=True) or {}
    require_fields(data, "hall_id", "date", "session", "seats")
    if g.user["role"] in ("security", "maintenance"):
        raise ApiError("This account cannot reserve seats", 403, "forbidden")
    date = parse_date(data["date"], "date").isoformat()
    session_key = str(data["session"]).lower()
    start, end, session_label = _session(session_key)
    validate_slot(parse_date(date), start, end)
    if not isinstance(data["seats"], list) or not data["seats"]:
        raise ApiError("Select at least one seat", 422, "validation_error")
    seats = [to_int(value, "seats", minimum=1) for value in data["seats"]]
    if len(set(seats)) != len(seats):
        raise ApiError("A seat was selected more than once", 422, "validation_error")

    db = get_db()
    try:
        with transaction(db):
            hall = fetch_hall(db, to_int(data["hall_id"], "hall_id"))
            if not hall["is_active"] or hall["status"] != "active":
                raise ApiError("This hall is not available for seat reservations", 409, "hall_inactive")
            if max(seats) > hall["capacity"]:
                raise ApiError("Selected seat is outside this hall's capacity", 422, "invalid_seat")
            available, conflicts, blocked = _availability(
                db, hall["id"], date, session_key, start, end, hall["capacity"], g.user["id"]
            )
            if conflicts or blocked:
                raise ApiError(
                    "This hall is unavailable for the selected session",
                    409, "slot_unavailable",
                    {"conflicts": conflicts, "blocked": blocked},
                )
            unavailable = {seat["number"] for seat in available if seat["status"] != "available"}
            collisions = sorted(set(seats) & unavailable)
            if collisions:
                raise ApiError(
                    "One or more selected seats have just been reserved",
                    409, "seat_unavailable", {"seats": collisions},
                )
            cur = db.execute(
                "INSERT INTO seat_reservations "
                "(hall_id,user_id,booking_date,session_key,start_time,end_time) VALUES (?,?,?,?,?,?)",
                (hall["id"], g.user["id"], date, session_key, start, end),
            )
            reservation_id = cur.lastrowid
            db.executemany(
                "INSERT INTO seat_assignments "
                "(reservation_id,hall_id,booking_date,session_key,seat_number) VALUES (?,?,?,?,?)",
                [(reservation_id, hall["id"], date, session_key, number) for number in seats],
            )
            notify(
                db, g.user["id"], None, "seats_reserved", "Seat booking confirmed",
                f"{hall['name']} on {date}, {session_label}: "
                + ", ".join(f"{_row_label((number - 1) // 14 + 1)}{(number - 1) % 14 + 1}" for number in seats),
            )
    except IntegrityError:
        raise ApiError(
            "One or more selected seats were just reserved by someone else",
            409, "seat_unavailable",
        )

    return ok({
        "id": reservation_id, "hall_id": hall["id"], "hall_name": hall["name"],
        "date": date, "session": {"key": session_key, "label": session_label},
        "seats": sorted(seats), "status": "confirmed",
    }, 201)


@bp.get("/seat-reservations")
@login_required
def list_seat_reservations():
    rows = get_db().execute(
        "SELECT sr.id,sr.hall_id,h.name AS hall_name,sr.booking_date,sr.session_key,"
        "sr.start_time,sr.end_time,sr.created_at,sa.seat_number "
        "FROM seat_reservations sr JOIN halls h ON h.id=sr.hall_id "
        "JOIN seat_assignments sa ON sa.reservation_id=sr.id "
        "WHERE sr.user_id=? AND sr.status='confirmed' "
        "ORDER BY sr.booking_date DESC,sr.id DESC",
        (g.user["id"],),
    ).fetchall()
    reservations = {}
    for row in rows:
        item = reservations.setdefault(row["id"], {
            "id": row["id"], "hall_id": row["hall_id"], "hall_name": row["hall_name"],
            "date": row["booking_date"],
            "session": {"key": row["session_key"], "start_time": row["start_time"],
                        "end_time": row["end_time"]},
            "created_at": row["created_at"], "seats": [],
        })
        item["seats"].append(row["seat_number"])
    return ok(list(reservations.values()))


@bp.post("/seat-reservations/<int:reservation_id>/cancel")
@login_required
def cancel_seat_reservation(reservation_id):
    db = get_db()
    with transaction(db):
        row = db.execute(
            "SELECT id,hall_id,user_id,status FROM seat_reservations WHERE id=?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            raise ApiError("Seat reservation not found", 404, "not_found")
        if row["user_id"] != g.user["id"] and g.user["role"] not in (
            "admin", "campus_admin", "super_admin"
        ):
            raise ApiError("You can only cancel your own seat reservation", 403, "forbidden")
        if row["status"] != "confirmed":
            raise ApiError("Seat reservation is already cancelled", 409, "invalid_state")
        db.execute(
            "UPDATE seat_reservations SET status='cancelled' WHERE id=?", (reservation_id,)
        )
    return ok({"id": reservation_id, "status": "cancelled"})
