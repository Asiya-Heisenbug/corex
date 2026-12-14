"""Blocks, halls and availability."""
import json

from flask import Blueprint, current_app, g, request

from ..auth import admin_required, optional_user, super_admin_required
from ..db import IntegrityError, get_db
from ..services import (
    fetch_hall,
    find_blocked_slots,
    find_conflicts,
    free_ranges,
    find_seat_reservations,
    now,
    serialize_hall,
    slot_grid,
    validate_slot,
)
from ..utils import ApiError, get_json, ok, parse_date, parse_time, require_fields, to_int

bp = Blueprint("halls", __name__, url_prefix="/api")

HALL_SELECT = """
SELECT h.*, b.name AS block_name FROM halls h JOIN blocks b ON b.id = h.block_id
"""


def _hall_out(row):
    return serialize_hall(row)


# ---------------------------------------------------------------- blocks
@bp.get("/blocks")
def list_blocks():
    """All blocks with their halls nested - ideal for a 'choose a venue' screen."""
    db = get_db()
    include_inactive = request.args.get("include_inactive") in ("1", "true")
    blocks = db.execute(
        "SELECT * FROM blocks" + ("" if include_inactive else " WHERE is_active=1") + " ORDER BY id"
    ).fetchall()
    halls = db.execute(
        HALL_SELECT + ("" if include_inactive else " WHERE h.is_active=1") + " ORDER BY h.id"
    ).fetchall()
    out = []
    for b in blocks:
        item = dict(b)
        item["is_active"] = bool(item["is_active"])
        item["halls"] = [_hall_out(h) for h in halls if h["block_id"] == b["id"]]
        out.append(item)
    return ok(out)


@bp.post("/blocks")
@admin_required
def create_block():
    data = get_json()
    require_fields(data, "name")
    name = str(data["name"]).strip()
    if not name:
        raise ApiError("name cannot be empty", 422, "validation_error")
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO blocks (name, description) VALUES (?,?)",
            (name, data.get("description")),
        )
    except IntegrityError:
        raise ApiError("A block with this name already exists", 409, "duplicate")
    return ok(dict(db.execute("SELECT * FROM blocks WHERE id=?", (cur.lastrowid,)).fetchone()), 201)


@bp.put("/blocks/<int:block_id>")
@admin_required
def update_block(block_id):
    data = get_json()
    db = get_db()
    if db.execute("SELECT 1 FROM blocks WHERE id=?", (block_id,)).fetchone() is None:
        raise ApiError("Block not found", 404, "not_found")
    sets, params = [], []
    if "name" in data:
        name = str(data["name"]).strip()
        if not name:
            raise ApiError("name cannot be empty", 422, "validation_error")
        sets.append("name=?")
        params.append(name)
    if "description" in data:
        sets.append("description=?")
        params.append(data["description"])
    if "is_active" in data:
        active = bool(data["is_active"])
        sets.extend(("is_active=?", "status=?"))
        params.extend((1 if active else 0, "active" if active else "inactive"))
    if not sets:
        raise ApiError("Nothing to update", 422, "validation_error")
    try:
        db.execute(f"UPDATE blocks SET {', '.join(sets)} WHERE id=?", (*params, block_id))
    except IntegrityError:
        raise ApiError("A block with this name already exists", 409, "duplicate")
    return ok(dict(db.execute("SELECT * FROM blocks WHERE id=?", (block_id,)).fetchone()))


# ---------------------------------------------------------------- halls
@bp.get("/halls")
def list_halls():
    """Filters: block_id, type, min_capacity, q (name search), include_inactive"""
    where, params = [], []
    if request.args.get("include_inactive") not in ("1", "true"):
        where.append("h.is_active=1")
    if request.args.get("block_id"):
        where.append("h.block_id=?")
        params.append(request.args.get("block_id", type=int))
    if request.args.get("type"):
        where.append("h.type=?")
        params.append(request.args["type"])
    if request.args.get("min_capacity"):
        where.append("h.capacity>=?")
        params.append(request.args.get("min_capacity", type=int) or 0)
    if request.args.get("q"):
        where.append("(h.name LIKE ? OR b.name LIKE ?)")
        params += [f"%{request.args['q']}%"] * 2
    sql = HALL_SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY h.block_id, h.id"
    return ok([_hall_out(r) for r in get_db().execute(sql, params).fetchall()])


@bp.get("/halls/<int:hall_id>")
def get_hall(hall_id):
    row = get_db().execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()
    if row is None:
        raise ApiError("Hall not found", 404, "not_found")
    return ok(_hall_out(row))


@bp.post("/halls")
@super_admin_required
def create_hall():
    data = get_json()
    require_fields(data, "block_id", "name", "capacity")
    name = str(data["name"]).strip()
    if not name:
        raise ApiError("name cannot be empty", 422, "validation_error")
    db = get_db()
    block_id = to_int(data["block_id"], "block_id", minimum=1)
    if db.execute("SELECT 1 FROM blocks WHERE id=?", (block_id,)).fetchone() is None:
        raise ApiError("Block not found", 404, "not_found")
    capacity = to_int(data["capacity"], "capacity", minimum=1)
    buffer_minutes = to_int(data.get("buffer_minutes", 0), "buffer_minutes", minimum=0)
    facilities = data.get("facilities") or []
    if not isinstance(facilities, list) or not all(isinstance(v, str) for v in facilities):
        raise ApiError("facilities must be an array of strings", 422, "validation_error")
    try:
        cur = db.execute(
            "INSERT INTO halls (block_id, name, type, capacity, facilities, description,buffer_minutes) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                block_id,
                name,
                data.get("type") or "hall",
                capacity,
                json.dumps(facilities),
                data.get("description"),
                buffer_minutes,
            ),
        )
    except IntegrityError:
        raise ApiError("This block already has a hall with that name", 409, "duplicate")
    return ok(_hall_out(db.execute(HALL_SELECT + " WHERE h.id=?", (cur.lastrowid,)).fetchone()), 201)


@bp.put("/halls/<int:hall_id>")
@super_admin_required
def update_hall(hall_id):
    data = get_json()
    db = get_db()
    fetch_hall(db, hall_id)
    sets, params = [], []
    if "name" in data:
        name = str(data["name"]).strip()
        if not name:
            raise ApiError("name cannot be empty", 422, "validation_error")
        sets.append("name=?")
        params.append(name)
    for field in ("type", "description"):
        if field in data:
            sets.append(f"{field}=?")
            params.append(data[field])
    if "block_id" in data:
        block_id = to_int(data["block_id"], "block_id", minimum=1)
        if db.execute("SELECT 1 FROM blocks WHERE id=?", (block_id,)).fetchone() is None:
            raise ApiError("Block not found", 404, "not_found")
        sets.append("block_id=?")
        params.append(block_id)
    if "capacity" in data:
        sets.append("capacity=?")
        params.append(to_int(data["capacity"], "capacity", minimum=1))
    if "buffer_minutes" in data:
        sets.append("buffer_minutes=?")
        params.append(to_int(data["buffer_minutes"], "buffer_minutes", minimum=0))
    if "facilities" in data:
        if not isinstance(data["facilities"], list) or not all(isinstance(v, str) for v in data["facilities"]):
            raise ApiError("facilities must be an array of strings", 422, "validation_error")
        sets.append("facilities=?")
        params.append(json.dumps(data["facilities"] or []))
    if "is_active" in data:
        sets.append("is_active=?")
        params.append(1 if data["is_active"] else 0)
        sets.append("status=?")
        params.append("active" if data["is_active"] else "inactive")
    if not sets:
        raise ApiError("Nothing to update", 422, "validation_error")
    try:
        db.execute(f"UPDATE halls SET {', '.join(sets)} WHERE id=?", (*params, hall_id))
    except IntegrityError:
        raise ApiError("Duplicate hall name in that block or invalid block", 409, "duplicate")
    return ok(_hall_out(db.execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()))


@bp.post("/halls/<int:hall_id>/blocked-slots")
@admin_required
def create_blocked_slot(hall_id):
    data = get_json()
    require_fields(data, "start_at", "end_at")
    db = get_db()
    fetch_hall(db, hall_id)
    cur = db.execute(
        "INSERT INTO blocked_slots (hall_id,start_at,end_at,reason,created_by) VALUES (?,?,?,?,?)",
        (hall_id, str(data["start_at"]), str(data["end_at"]),
         (data.get("reason") or "Administratively blocked").strip(), g.user["id"]),
    )
    return ok(dict(db.execute("SELECT * FROM blocked_slots WHERE id=?", (cur.lastrowid,)).fetchone()), 201)


# ---------------------------------------------------------------- availability
@bp.get("/halls/<int:hall_id>/availability")
def hall_availability(hall_id):
    """Everything a calendar/slot-picker needs for one hall on one day."""
    d = parse_date(request.args.get("date") or now().date().isoformat())
    db = get_db()
    hall = db.execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()
    if hall is None:
        raise ApiError("Hall not found", 404, "not_found")
    user = optional_user()

    rows = db.execute(
        "SELECT id, title, start_time, end_time, status, user_id FROM bookings "
        "WHERE hall_id=? AND booking_date=? "
        "AND status IN ('APPROVED','PENDING_HOD','PENDING_ADMIN') ORDER BY start_time",
        (hall_id, d.isoformat()),
    ).fetchall()
    bookings = []
    for r in rows:
        item = {"id": r["id"], "start_time": r["start_time"], "end_time": r["end_time"], "status": r["status"]}
        if user:  # titles only for logged-in users
            item["title"] = r["title"]
            item["is_mine"] = r["user_id"] == user["id"]
        bookings.append(item)
    ticket_rows = db.execute(
        "SELECT id,start_time,end_time FROM seat_reservations "
        "WHERE hall_id=? AND booking_date=? AND status='confirmed'",
        (hall_id, d.isoformat()),
    ).fetchall()
    bookings.extend({
        "id": f"seat-reservation-{r['id']}",
        "start_time": r["start_time"],
        "end_time": r["end_time"],
        "status": "APPROVED",
    } for r in ticket_rows)
    blocked_rows = db.execute(
        "SELECT id, reason, start_at, end_at FROM blocked_slots WHERE hall_id=? "
        "AND substr(start_at,1,10)<=? AND substr(end_at,1,10)>=?",
        (hall_id, d.isoformat(), d.isoformat()),
    ).fetchall()
    for r in blocked_rows:
        bookings.append({
            "id": f"blocked-{r['id']}",
            "start_time": r["start_at"][11:16],
            "end_time": r["end_at"][11:16],
            "status": "blocked",
            "reason": r["reason"],
        })

    cfg = current_app.config
    busy = [
        (b["start_time"], b["end_time"])
        for b in bookings if b["status"] in ("APPROVED", "PENDING_HOD", "PENDING_ADMIN", "blocked")
    ]
    return ok(
        {
            "hall": _hall_out(hall),
            "date": d.isoformat(),
            "open_time": cfg["OPEN_TIME"],
            "close_time": cfg["CLOSE_TIME"],
            "slot_minutes": cfg["SLOT_MINUTES"],
            "is_hall_active": bool(hall["is_active"]),
            "bookings": bookings,
            "free_ranges": free_ranges(busy, cfg["OPEN_TIME"], cfg["CLOSE_TIME"]),
            "slots": slot_grid(d, bookings),
        }
    )


@bp.post("/availability/check")
def check_availability():
    """Body: {hall_id, date, start_time, end_time}. Always 200; read data.available."""
    data = get_json()
    require_fields(data, "hall_id", "date", "start_time", "end_time")
    d = parse_date(data["date"])
    start, end = parse_time(data["start_time"], "start_time"), parse_time(data["end_time"], "end_time")
    db = get_db()
    hall = fetch_hall(db, to_int(data["hall_id"], "hall_id"))

    reason = None
    try:
        validate_slot(d, start, end)
        if not hall["is_active"]:
            reason = "Hall is currently not available for booking"
    except ApiError as e:
        reason = e.message

    conflicts = []
    blocked = []
    seat_conflicts = []
    if reason is None:
        conflicts = find_conflicts(
            db, hall["id"], d.isoformat(), start, end,
            statuses=("APPROVED", "PENDING_HOD", "PENDING_ADMIN"),
        )
        if conflicts:
            reason = "The hall is already booked for part of this time"
        else:
            seat_conflicts = find_seat_reservations(db, hall["id"], d.isoformat(), start, end)
            blocked = find_blocked_slots(db, hall["id"], d.isoformat(), start, end)
            if seat_conflicts:
                reason = "Seats in this hall are already reserved for this session"
            elif blocked:
                reason = "The hall is blocked for maintenance or an administrative hold"
    pending = find_conflicts(
        db, hall["id"], d.isoformat(), start, end,
        statuses=("PENDING_HOD", "PENDING_ADMIN"),
    )
    return ok(
        {
            "available": reason is None,
            "reason": reason,
            "conflicts": [{"start_time": c["start_time"], "end_time": c["end_time"]} for c in conflicts],
            "blocked": blocked,
            "seat_reservations": seat_conflicts,
            "pending_requests_overlapping": len(pending),
        }
    )


@bp.get("/availability/search")
def search_available_halls():
    """Which halls are free at date + start_time..end_time? Optional: min_capacity, block_id, type."""
    args = request.args
    d = parse_date(args.get("date"))
    start, end = parse_time(args.get("start_time"), "start_time"), parse_time(args.get("end_time"), "end_time")
    validate_slot(d, start, end)

    where, params = ["h.is_active=1", "b.is_active=1"], []
    if args.get("min_capacity"):
        where.append("h.capacity>=?")
        params.append(args.get("min_capacity", type=int) or 0)
    if args.get("block_id"):
        where.append("h.block_id=?")
        params.append(args.get("block_id", type=int))
    if args.get("type"):
        where.append("h.type=?")
        params.append(args["type"])
    db = get_db()
    rows = db.execute(
        HALL_SELECT.replace("JOIN blocks b ON b.id = h.block_id", "JOIN blocks b ON b.id = h.block_id")
        + " WHERE " + " AND ".join(where) + " ORDER BY h.block_id, h.id",
        params,
    ).fetchall()
    date = d.isoformat()
    available = []
    for row in rows:
        hall_id = row["id"]
        if find_conflicts(
            db, hall_id, date, start, end,
            statuses=("APPROVED", "PENDING_HOD", "PENDING_ADMIN"),
        ):
            continue
        if find_seat_reservations(db, hall_id, date, start, end):
            continue
        if find_blocked_slots(db, hall_id, date, start, end):
            continue
        available.append(_hall_out(row))
    return ok(available)
