"""COREX-authenticated Hall Booking pages and MongoDB API routes."""
import json 
from datetime import date, datetime, time

from bson import ObjectId
from bson.errors import InvalidId
from flask import Blueprint, abort, g, jsonify, render_template, request
from services.notifications import create_notification

from services.permissions import login_required


hall_booking_bp = Blueprint("hall_booking", __name__, url_prefix="/hall-booking")

ROLE_MAP = {
    "super_admin": "super_admin",
    "campus_admin": "campus_admin",
    "hod": "hod",
    "faculty_staff": "faculty",
    "event_coordinator": "event_coordinator",
}
OPEN_STATUSES = ("PENDING_HOD", "PENDING_ADMIN", "APPROVED")


def _db():
    from database import db

    return db


def _json(data, status=200, meta=None):
    response = {"success": True, "data": data}
    if meta is not None:
        response["meta"] = meta
    return jsonify(response), status


def _error(message, status=422, code="validation_error"):
    return jsonify({"success": False, "error": {"code": code, "message": message}}), status


def _role():
    role = ROLE_MAP.get(g.current_user.get("role"))
    if not role:
        abort(403)
    return role


def _admin_only():
    if _role() != "super_admin":
        abort(403)


def _hall_admin_only():
    if _role() not in {"super_admin", "campus_admin"}:
        abort(403)


def _clean_photos(raw_photos):
    if isinstance(raw_photos, str):
        raw_photos = [raw_photos.strip()] if raw_photos.strip() else []
    if not isinstance(raw_photos, list):
        return []
    cleaned = []
    for item in raw_photos:
        val = str(item or "").strip()
        if not val:
            continue
        if val.startswith(("/static/", "https://", "http://")):
            cleaned.append(val[:500])
    return cleaned[:10]


def _resolve_block_id(data):
    blocks_col = _db()["hall_blocks"]
    raw_block_id = str(data.get("block_id") or "").strip()
    if raw_block_id:
        block_id = _oid(raw_block_id)
        if not blocks_col.find_one({"_id": block_id, "is_active": True}):
            raise ValueError("The selected building/block is unavailable.")
        return block_id
    block_name = str(data.get("block_name") or data.get("building") or "").strip()[:120]
    if not block_name:
        raise ValueError("Choose a building/block or enter a new building name.")
    existing = None
    for row in blocks_col.find({}):
        if str(row.get("name", "")).strip().lower() == block_name.lower():
            existing = row
            break
    if existing:
        if existing.get("is_active") is False:
            blocks_col.update_one({"_id": existing["_id"]}, {"$set": {"is_active": True}})
        return existing["_id"]
    new_block = {
        "name": block_name,
        "description": "",
        "is_active": True,
        "created_at": datetime.utcnow(),
    }
    return blocks_col.insert_one(new_block).inserted_id


def _oid(value):
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        abort(404)

def _as_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []

def _plain(document):
    if not document:
        return None
    from database import serialize

    result = serialize(dict(document))
    result["id"] = str(document.get("_id", document.get("id", "")))
    result.pop("_id", None)
    return result


def _department(user):
    value = user.get("department")
    if value:
        return value
    department_id = user.get("department_id")
    if not department_id:
        return None
    department = _db()["departments"].find_one({"_id": department_id})
    return (department or {}).get("code") or (department or {}).get("name")


def _block_and_halls(active_only=False):
    db = _db()
    blocks = list(db["hall_blocks"].find({"is_active": True}).sort("name", 1))
    result = []
    for block in blocks:
        query = {"block_id": block["_id"]}
        if active_only:
            query["is_active"] = {"$ne": False}
        halls = list(db["hall_halls"].find(query).sort("name", 1))
        block_data = _plain(block)
        block_data["halls"] = []
        for hall in halls:
            hall_data = _plain(hall)
            hall_data["block_name"] = block.get("name", "")
            hall_data["building"] = hall.get("building") or block.get("name", "")
            hall_data["floor"] = hall.get("floor") or ""
            hall_data["facilities"] = _as_list(hall.get("facilities"))
            hall_data["photos"] = _as_list(hall.get("photos"))
            hall_data["is_active"] = hall.get("is_active", True) is not False
            block_data["halls"].append(hall_data)
        result.append(block_data)
    return result


def _hall(hall_id, active_only=True):
    hall = _db()["hall_halls"].find_one({"_id": _oid(hall_id)})
    if not hall or (active_only and hall.get("is_active") is False):
        abort(404)
    block = _db()["hall_blocks"].find_one({"_id": hall.get("block_id")}) or {}
    result = _plain(hall)
    result["block_name"] = block.get("name", "")
    result["building"] = hall.get("building") or block.get("name", "")
    result["floor"] = hall.get("floor") or ""
    result["facilities"] = _as_list(hall.get("facilities"))
    result["photos"] = _as_list(hall.get("photos"))
    result["is_active"] = hall.get("is_active", True) is not False
    return result

def _slot_values(data):
    title = str(data.get("title", "")).strip()
    booking_date = data.get("date") or data.get("booking_date")
    start_time = str(data.get("start_time", "")).strip()
    end_time = str(data.get("end_time", "")).strip()
    try:
        parsed_date = date.fromisoformat(booking_date)
        start = time.fromisoformat(start_time)
        end = time.fromisoformat(end_time)
    except (TypeError, ValueError):
        raise ValueError("Provide a valid date and time range.")
    if parsed_date < date.today():
        raise ValueError("Bookings cannot be requested for a past date.")
    if end <= start:
        raise ValueError("The session end time must be after its start time.")
    if not title:
        raise ValueError("An event title is required.")
    return title, parsed_date.isoformat(), start.strftime("%H:%M"), end.strftime("%H:%M")


def _slot_query(hall_id, booking_date, start_time, end_time):
    return {
        "hall_id": hall_id,
        "booking_date": booking_date,
        "status": {"$in": list(OPEN_STATUSES)},
        "start_time": {"$lt": end_time},
        "end_time": {"$gt": start_time},
    }


def _booking_data(document):
    from database import users

    result = _plain(document) or {}
    result["date"] = document.get("booking_date", "")
    hall_id = document.get("hall_id")
    hall = _db()["hall_halls"].find_one({"_id": hall_id}) if isinstance(hall_id, ObjectId) else None
    result["hall"] = {
        "id": str(hall_id or ""),
        "name": (hall or {}).get("name", "Unknown hall"),
        "capacity": (hall or {}).get("capacity", 0),
    }
    requester = users.find_one({"_id": document.get("user_id")}) or {}
    result["requested_by"] = {
        "id": str(requester.get("_id", "")),
        "name": requester.get("name") or requester.get("email", ""),
        "email": requester.get("email", ""),
    }
    result["admin_remark"] = document.get("admin_remark", "")
    return result




def _notify(user_id, title, message):
    create_notification(user_id, title, message, "hall_booking", None, "/hall-booking/")


def _notify_role(role, title, message, department_id=None):
    from database import users

    roles = ["campus_admin", "super_admin"] if role == "campus_admin" else [role]
    query = {"role": {"$in": roles}, "is_active": True}
    if department_id:
        query["department_id"] = department_id
    for user in users.find(query, {"_id": 1}):
        _notify(user["_id"], title, message)

HALL_PAGE_ROLES = ("super_admin", "campus_admin", "hod", "faculty_staff", "event_coordinator")


@hall_booking_bp.route("/", methods=["GET"])
@login_required
def index():
    if g.current_user.get("role") not in HALL_PAGE_ROLES:
        abort(403)
    return render_template("modules/hall_booking.html")

@hall_booking_bp.route("/admin/halls", methods=["GET"])
@login_required
def admin_halls():
    _hall_admin_only()
    return render_template("modules/hall_booking.html")


@hall_booking_bp.route("/api/auth/me", methods=["GET"])
@login_required
def current_user():
    role = _role()
    user = g.current_user
    return _json({
        "id": str(user.get("_id", "")),
        "name": user.get("name") or user.get("email", ""),
        "email": user.get("email", ""),
        "role": role,
        "department": _department(user),
    })


@hall_booking_bp.route("/api/blocks", methods=["GET", "POST"])
@login_required
def blocks():
    if request.method == "GET":
        _role()
        return _json(_block_and_halls())
    _hall_admin_only()
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return _error("Block name is required.")
    collection = _db()["hall_blocks"]
    if collection.find_one({"name": name}):
        return _error("A block with that name already exists.", 409, "conflict")
    block = {
        "name": name,
        "description": str(data.get("description", "")).strip(),
        "is_active": True,
        "created_at": datetime.utcnow(),
    }
    block["_id"] = collection.insert_one(block).inserted_id
    return _json(_plain(block), 201)


@hall_booking_bp.route("/api/halls", methods=["GET", "POST"])
@login_required
def halls():
    collection = _db()["hall_halls"]
    if request.method == "GET":
        _role()
        return _json([hall for block in _block_and_halls(active_only=True)
                      for hall in block["halls"]])
    _hall_admin_only()
    data = request.get_json(silent=True) or {}
    try:
        block_id = _resolve_block_id(data)
        capacity = int(data.get("capacity"))
    except (TypeError, ValueError) as exc:
        return _error(str(exc) or "A valid building/block and positive capacity are required.")
    name = str(data.get("name", "")).strip()[:120]
    if not name or capacity < 1:
        return _error("Hall name and positive capacity are required.")
    block_doc = _db()["hall_blocks"].find_one({"_id": block_id}) or {}
    facilities = [str(f).strip()[:60] for f in (data.get("facilities") or []) if str(f).strip()] if isinstance(data.get("facilities"), list) else []
    hall = {
        "block_id": block_id,
        "name": name,
        "type": str(data.get("type") or "seminar_hall").strip()[:60],
        "capacity": capacity,
        "building": str(data.get("building") or block_doc.get("name") or "").strip()[:120],
        "floor": str(data.get("floor", "")).strip()[:60],
        "facilities": facilities[:20],
        "description": str(data.get("description", "")).strip()[:1000],
        "photos": _clean_photos(data.get("photos")),
        "is_active": True,
        "created_at": datetime.utcnow(),
    }
    hall["_id"] = collection.insert_one(hall).inserted_id
    return _json(_hall(str(hall["_id"])), 201)


@hall_booking_bp.route("/api/halls/<hall_id>", methods=["GET", "PUT"])
@login_required
def hall_detail(hall_id):
    if request.method == "GET":
        _role()
        return _json(_hall(hall_id, active_only=False))
    _hall_admin_only()
    data = request.get_json(silent=True) or {}
    updates = {}
    for key in ("name", "type", "building", "floor", "description"):
        if key in data:
            updates[key] = str(data[key]).strip()
    if "block_id" in data or "block_name" in data:
        try:
            updates["block_id"] = _resolve_block_id(data)
        except ValueError as exc:
            return _error(str(exc))
    if "facilities" in data and isinstance(data["facilities"], list):
        updates["facilities"] = [str(f).strip()[:60] for f in data["facilities"] if str(f).strip()][:20]
    if "photos" in data:
        updates["photos"] = _clean_photos(data["photos"])
    if "is_active" in data:
        if not isinstance(data["is_active"], bool):
            return _error("is_active must be a boolean.")
        updates["is_active"] = data["is_active"]
    if "capacity" in data:
        try:
            updates["capacity"] = int(data["capacity"])
        except (TypeError, ValueError):
            return _error("Capacity must be a positive integer.")
        if updates["capacity"] < 1:
            return _error("Capacity must be a positive integer.")
    if updates:
        _db()["hall_halls"].update_one({"_id": _oid(hall_id)}, {"$set": updates})
    return _json(_hall(hall_id, active_only=False))


@hall_booking_bp.route("/api/halls/<hall_id>/day-schedule", methods=["GET"])
@login_required
def hall_day_schedule(hall_id):
    role = _role()
    hall = _hall(hall_id, active_only=False)
    booking_date = request.args.get("date", "")
    try:
        date.fromisoformat(booking_date)
    except ValueError:
        return _error("Provide a valid date.")
    sessions = (
        ("morning", "Morning", "08:00", "12:00"),
        ("afternoon", "Afternoon", "12:00", "16:00"),
        ("evening", "Evening", "16:00", "20:00"),
    )
    is_privileged = role in {"super_admin", "campus_admin", "hod"}
    slots = []
    hall_oid = _oid(hall["id"])
    for key, label, start_time, end_time in sessions:
        conflict = _db()["hall_bookings"].find_one(
            _slot_query(hall_oid, booking_date, start_time, end_time)
        )
        slots.append({
            "key": key,
            "label": label,
            "start_time": start_time,
            "end_time": end_time,
            "available": conflict is None,
            "status": None if not conflict else conflict.get("status", "APPROVED"),
            "booking_title": (conflict.get("title") if conflict and is_privileged else None),
            "attendees": (conflict.get("attendees") if conflict and is_privileged else None),
        })
    return _json({"hall_id": hall["id"], "date": booking_date, "slots": slots})


@hall_booking_bp.route("/api/availability/search", methods=["GET"])
@login_required
def available_halls():
    _role()
    booking_date = request.args.get("date", "")
    start_time = request.args.get("start_time", "")
    end_time = request.args.get("end_time", "")
    try:
        date.fromisoformat(booking_date)
        start = time.fromisoformat(start_time)
        end = time.fromisoformat(end_time)
        if end <= start:
            raise ValueError
    except ValueError:
        return _error("Provide a valid date and time range.")
    result = []
    for block in _block_and_halls(active_only=True):
        for hall in block["halls"]:
            conflicts = _db()["hall_bookings"].find_one(
                _slot_query(_oid(hall["id"]), booking_date, start_time, end_time)
            )
            if not conflicts:
                result.append(hall)
    return _json(result)


@hall_booking_bp.route("/api/halls/<hall_id>/seat-layout", methods=["GET"])
@login_required
def seat_layout(hall_id):
    hall = _hall(hall_id)
    booking_date = request.args.get("date", "")
    session_key = request.args.get("session", "morning")
    try:
        date.fromisoformat(booking_date)
    except ValueError:
        return _error("Provide a valid date.")
    session_times = {
        "morning": ("Morning", "08:00", "12:00"),
        "afternoon": ("Afternoon", "12:00", "16:00"),
        "evening": ("Evening", "16:00", "20:00"),
    }
    label, start_time, end_time = session_times.get(session_key, session_times["morning"])
    bookings = list(_db()["hall_bookings"].find(
        _slot_query(_oid(hall_id), booking_date, start_time, end_time)
    ))
    booking_seats = min(hall["capacity"], sum(
        max(0, int(item.get("attendees", 0) or 0)) for item in bookings
    ))
    own_booking = any(
        str(item.get("user_id")) == str(g.current_user.get("_id")) for item in bookings
    )
    reservations = list(_db()["hall_seat_reservations"].find({
        "hall_id": _oid(hall_id),
        "booking_date": booking_date,
        "session_key": session_key,
        "status": "confirmed",
    }))
    reservation_ids = [item["_id"] for item in reservations]
    assignments = list(_db()["hall_seat_assignments"].find({
        "reservation_id": {"$in": reservation_ids},
    })) if reservation_ids else []
    reserved_seats = {int(item["seat_number"]) for item in assignments}
    own_reservations = {
        int(item["seat_number"])
        for item in assignments
        if any(
            reservation["_id"] == item.get("reservation_id")
            and str(reservation.get("user_id")) == str(g.current_user.get("_id"))
            for reservation in reservations
        )
    }
    occupied_seats = reserved_seats | set(range(1, booking_seats + 1))
    seats = [{
        "number": index + 1,
        "row": index // 10 + 1,
        "position": index % 10 + 1,
        "status": (
            "mine" if index + 1 in own_reservations or (own_booking and index < booking_seats)
            else "booked" if index + 1 in occupied_seats
            else "available"
        ),
    } for index in range(hall["capacity"])]
    return _json({
        "hall": hall,
        "session": {"key": session_key, "label": label, "start_time": start_time, "end_time": end_time},
        "seats": seats,
        "available_count": hall["capacity"] - len(occupied_seats),
    })


@hall_booking_bp.route("/api/bookings", methods=["GET", "POST"])
@login_required
def bookings():
    db = _db()
    role = _role()
    if request.method == "GET":
        query = {}
        user = g.current_user
        if request.args.get("mine") == "1" or role in {"student", "faculty", "event_coordinator"}:
            query["user_id"] = user["_id"]
        elif role == "hod":
            department = _department(user)
            if not department:
                return _json([])
            query["department"] = department
        if request.args.get("status"):
            query["status"] = request.args["status"]
        if request.args.get("hall_id"):
            query["hall_id"] = _oid(request.args["hall_id"])
        if request.args.get("date"):
            query["booking_date"] = request.args["date"]
        records = db["hall_bookings"].find(query).sort("booking_date", -1).limit(100)
        return _json([_booking_data(record) for record in records])
    if role not in {"faculty", "event_coordinator", "hod", "campus_admin", "super_admin"}:
        abort(403)
    data = request.get_json(silent=True) or {}
    try:
        title, booking_date, start_time, end_time = _slot_values(data)
        hall = _hall(data.get("hall_id"))
        attendees = int(data.get("attendees", 0))
    except (ValueError, TypeError) as exc:
        return _error(str(exc))
    if attendees < 1 or attendees > hall["capacity"]:
        return _error(f"Attendee count must be between 1 and {hall['capacity']}.")
    hall_id = _oid(hall["id"])
    collection = db["hall_bookings"]
    if collection.find_one(_slot_query(hall_id, booking_date, start_time, end_time)):
        return _error("This hall is no longer available for the selected session.", 409, "conflict")
    user = g.current_user
    approved_for_hod = role == "hod"
    now = datetime.utcnow()
    booking = {
        "hall_id": hall_id,
        "user_id": user["_id"],
        "title": title,
        "purpose": str(data.get("purpose", "")).strip(),
        "attendees": attendees,
        "booking_date": booking_date,
        "start_time": start_time,
        "end_time": end_time,
        "status": "APPROVED" if approved_for_hod else "PENDING_HOD",
        "approval_policy": "hod_auto_approved" if approved_for_hod else "department_review",
        "department": _department(user),
        "department_id": user.get("department_id"),
        "created_at": now,
        "updated_at": now,
    }
    booking["_id"] = collection.insert_one(booking).inserted_id
    if approved_for_hod:
        _notify(user["_id"], "Booking approved", f"{title} was automatically approved for HOD booking.")
    else:
        _notify(user["_id"], "Booking request submitted", f"{title} is awaiting HOD review.")
        _notify_role("hod", "HOD action needed", f"{title} is awaiting your recommendation.", user.get("department_id"))
    return _json(_booking_data(booking), 201)


def _pending_bookings(status, role):
    if _role() != role:
        abort(403)
    query = {"status": status}
    if role == "hod":
        department = _department(g.current_user)
        if not department:
            return _json([])
        query["department"] = department
    records = _db()["hall_bookings"].find(query).sort("created_at", 1).limit(100)
    return _json([_booking_data(record) for record in records])


@hall_booking_bp.route("/api/bookings/hod/pending", methods=["GET"])
@login_required
def hod_pending():
    return _pending_bookings("PENDING_HOD", "hod")


@hall_booking_bp.route("/api/bookings/admin/pending", methods=["GET"])
@login_required
def admin_pending():
    role = _role()
    if role not in {"campus_admin", "super_admin"}:
        abort(403)
    records = _db()["hall_bookings"].find({"status": "PENDING_ADMIN"}).sort("created_at", 1).limit(100)
    return _json([_booking_data(record) for record in records])


@hall_booking_bp.route("/api/bookings/<booking_id>/hod-review", methods=["POST"])
@login_required
def hod_review(booking_id):
    if _role() != "hod":
        abort(403)
    collection = _db()["hall_bookings"]
    booking = collection.find_one({"_id": _oid(booking_id), "status": "PENDING_HOD"})
    if not booking or booking.get("department") != _department(g.current_user):
        abort(404)
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action not in {"recommend", "reject"}:
        return _error("Action must be recommend or reject.")
    status = "PENDING_ADMIN" if action == "recommend" else "REJECTED_BY_HOD"
    remark = str(data.get("remark", "")).strip()
    collection.update_one({"_id": booking["_id"]}, {"$set": {
        "status": status,
        "hod_remark": remark,
        "updated_at": datetime.utcnow(),
    }})
    review_word = "recommended" if action == "recommend" else "rejected"
    _notify(booking["user_id"], "HOD review completed", f"Your request was {review_word} by the HOD.")
    if action == "recommend":
        _notify_role("campus_admin", "Pending hall approval", f"{booking.get('title', 'A booking')} is awaiting Campus Admin approval.")
    return _json({"status": status})


def _review_booking(booking_id, status, allowed_status, remark_key="admin_remark"):
    role = _role()
    if role not in {"campus_admin", "super_admin"}:
        abort(403)
    collection = _db()["hall_bookings"]
    booking = collection.find_one({"_id": _oid(booking_id), "status": allowed_status})
    if not booking:
        abort(404)
    data = request.get_json(silent=True) or {}
    collection.update_one({"_id": booking["_id"]}, {"$set": {
        "status": status,
        remark_key: str(data.get("remark", "")).strip(),
        "decided_by": g.current_user["_id"],
        "decided_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }})
    _notify(booking["user_id"], "Booking decision", f"Your booking was {status.lower().replace('_', ' ')}.")
    return _json({"status": status})


@hall_booking_bp.route("/api/bookings/<booking_id>/approve", methods=["POST"])
@login_required
def approve_booking(booking_id):
    return _review_booking(booking_id, "APPROVED", "PENDING_ADMIN")


@hall_booking_bp.route("/api/bookings/<booking_id>/reject", methods=["POST"])
@login_required
def reject_booking(booking_id):
    return _review_booking(booking_id, "REJECTED_BY_ADMIN", "PENDING_ADMIN")


@hall_booking_bp.route("/api/bookings/<booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_id):
    collection = _db()["hall_bookings"]
    booking = collection.find_one({"_id": _oid(booking_id), "status": {"$in": list(OPEN_STATUSES)}})
    if not booking:
        abort(404)
    role = _role()
    if str(booking.get("user_id")) != str(g.current_user.get("_id")) and role not in {"campus_admin", "super_admin"}:
        abort(403)
    collection.update_one({"_id": booking["_id"]}, {"$set": {
        "status": "CANCELLED",
        "updated_at": datetime.utcnow(),
    }})
    return _json({"status": "CANCELLED"})


@hall_booking_bp.route("/api/seat-reservations", methods=["GET"])
@login_required
def seat_reservations():
    _role()
    collection = _db()["hall_seat_reservations"]
    records = list(collection.find({
        "user_id": g.current_user["_id"],
        "status": "confirmed",
    }).sort("booking_date", -1).limit(100))
    assignments = _db()["hall_seat_assignments"]
    result = []
    for record in records:
        hall = _hall(str(record["hall_id"]), active_only=False)
        seats = assignments.find({"reservation_id": record["_id"]}).sort("seat_number", 1)
        result.append({
            "id": str(record["_id"]),
            "hall_id": str(record["hall_id"]),
            "hall_name": hall["name"],
            "date": record.get("booking_date", ""),
            "session": {
                "key": record.get("session_key", ""),
                "start_time": record.get("start_time", ""),
                "end_time": record.get("end_time", ""),
            },
            "created_at": record.get("created_at"),
            "seats": [int(item["seat_number"]) for item in seats],
        })
    return _json(result)


@hall_booking_bp.route("/api/seat-reservations/<reservation_id>/cancel", methods=["POST"])
@login_required
def cancel_seat_reservation(reservation_id):
    role = _role()
    collection = _db()["hall_seat_reservations"]
    reservation = collection.find_one({"_id": _oid(reservation_id)})
    if not reservation:
        abort(404)
    is_owner = str(reservation.get("user_id")) == str(g.current_user.get("_id"))
    if not is_owner and role not in {"campus_admin", "super_admin"}:
        abort(403)
    if reservation.get("status") != "confirmed":
        return _error("This seat reservation is already cancelled.", 409, "invalid_state")
    collection.update_one(
        {"_id": reservation["_id"]},
        {"$set": {"status": "cancelled", "updated_at": datetime.utcnow()}},
    )
    return _json({"id": str(reservation["_id"]), "status": "cancelled"})


@hall_booking_bp.route("/api/notifications", methods=["GET"])
@login_required
def notifications():
    _role()
    collection = _db()["hall_notifications"]
    user_id = g.current_user["_id"]
    records = list(collection.find({"user_id": user_id}).sort("created_at", -1).limit(50))
    unread_count = collection.count_documents({"user_id": user_id, "is_read": False})
    return _json([_plain(record) for record in records], meta={"unread_count": unread_count})


@hall_booking_bp.route("/api/notifications/<notification_id>/read", methods=["POST"])
@login_required
def mark_notification_read(notification_id):
    _role()
    _db()["hall_notifications"].update_one(
        {"_id": _oid(notification_id), "user_id": g.current_user["_id"]},
        {"$set": {"is_read": True}},
    )
    return _json({"is_read": True})


@hall_booking_bp.route("/api/notifications/read-all", methods=["POST"])
@login_required
def mark_all_notifications_read():
    _role()
    _db()["hall_notifications"].update_many(
        {"user_id": g.current_user["_id"], "is_read": False},
        {"$set": {"is_read": True}},
    )
    return _json({"is_read": True})


@hall_booking_bp.route("/api/notifications/preferences", methods=["GET", "PUT"])
@login_required
def notification_preferences():
    from database import users

    _role()
    user = g.current_user
    preferences = user.get("hall_notification_preferences", {"in_app": True, "email": False})
    if request.method == "GET":
        return _json(preferences)
    data = request.get_json(silent=True) or {}
    updates = {}
    for key in ("in_app", "email"):
        if key in data:
            if not isinstance(data[key], bool):
                return _error(f"{key} must be a boolean.")
            updates[f"hall_notification_preferences.{key}"] = data[key]
    if updates:
        users.update_one({"_id": user["_id"]}, {"$set": updates})
    return _json({**preferences, **data})
