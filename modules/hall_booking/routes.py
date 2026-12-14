"""COREX-authenticated Hall Booking pages and MongoDB API routes."""
import json
import secrets
from datetime import date, datetime, time

from bson import ObjectId
from bson.errors import InvalidId
from flask import Blueprint, abort, current_app, g, jsonify, render_template, request
from pymongo import ReturnDocument
from werkzeug.security import generate_password_hash

from services.permissions import login_required


hall_booking_bp = Blueprint("hall_booking", __name__, url_prefix="/hall-booking")

ROLE_MAP = {
    "super_admin": "super_admin",
    "campus_admin": "campus_admin",
    "hod": "hod",
    "faculty_staff": "faculty",
    "student": "student",
    "security": "security",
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


def _find_by_id(collection, value):
    if value is None:
        return None
    text = str(value)
    if text.isdecimal():
        document = collection.find_one({"id": int(text)})
        if document:
            return document
    try:
        object_id = ObjectId(text)
    except (InvalidId, TypeError):
        return None
    return collection.find_one({"_id": object_id})


def _public_id(document):
    return document.get("id", document.get("_id"))


def _plain(document):
    if not document:
        return None
    from database import serialize

    result = serialize(dict(document))
    result["id"] = str(_public_id(document))
    result.pop("_id", None)
    for key in ("facilities", "photos", "facilities_requested"):
        value = result.get(key)
        if isinstance(value, str):
            result[key] = json.loads(value) if value else []
        elif value is None:
            result[key] = []
    return result


def _active(document):
    return bool(document.get("is_active", 1)) and document.get("status", "active") == "active"


def _next_id(key):
    counter = _db()["hall_counters"].find_one_and_update(
        {"key": key},
        {"$inc": {"sequence": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return counter["sequence"]


def _insert(collection_name, counter_key, document):
    collection = _db()[collection_name]
    document["id"] = _next_id(counter_key)
    document["_id"] = collection.insert_one(document).inserted_id
    return document


def _department(user):
    value = user.get("department")
    if value:
        return value
    department_id = user.get("department_id") or user.get("departmentId")
    if not department_id:
        return None
    department = _db()["departments"].find_one({"_id": department_id})
    return (department or {}).get("code") or (department or {}).get("name")


def _hall_user(user, create=True):
    collection = _db()["hall_users"]
    corex_id = str(user["_id"])
    email = str(user.get("email", "")).strip().lower()
    hall_user = collection.find_one({"corex_user_id": corex_id})
    if hall_user is None and email:
        hall_user = collection.find_one({"email": email})
    if hall_user:
        linked_id = hall_user.get("corex_user_id")
        if linked_id not in (None, corex_id):
            abort(409)
        if not hall_user.get("is_active", 1):
            abort(403)
        if create:
            updates = {
                "name": user.get("name") or email,
                "email": email,
                "role": _role(),
                "department": _department(user),
                "corex_user_id": corex_id,
            }
            if any(hall_user.get(key) != value for key, value in updates.items()):
                collection.update_one({"_id": hall_user["_id"]}, {"$set": updates})
                hall_user.update(updates)
        return hall_user
    if not create:
        return None
    if not email:
        abort(403)
    hall_user = {
        "id": _next_id("users"),
        "name": user.get("name") or email,
        "email": email,
        "password_hash": generate_password_hash(secrets.token_urlsafe(48)),
        "role": _role(),
        "department": _department(user),
        "corex_user_id": corex_id,
        "is_active": 1,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
        "token_version": 0,
    }
    hall_user["_id"] = collection.insert_one(hall_user).inserted_id
    return hall_user


def _block_and_halls(active_only=False):
    db = _db()
    blocks = list(db["hall_blocks"].find({}))
    blocks.sort(key=lambda block: block.get("name", "").casefold())
    result = []
    for block in blocks:
        if not _active(block):
            continue
        block_id = _public_id(block)
        related_ids = [block_id]
        if block.get("_id") is not None:
            related_ids.append(block["_id"])
        halls = list(db["hall_halls"].find({"block_id": {"$in": related_ids}}))
        halls.sort(key=lambda hall: hall.get("name", "").casefold())
        block_data = _plain(block)
        block_data["halls"] = []
        for hall in halls:
            if active_only and not _active(hall):
                continue
            hall_data = _plain(hall)
            hall_data["block_name"] = block.get("name", "")
            hall_data["building"] = hall.get("building") or block.get("name", "")
            hall_data.setdefault("floor", "")
            hall_data["is_active"] = _active(hall)
            block_data["halls"].append(hall_data)
        result.append(block_data)
    return result


def _hall(hall_id, active_only=True):
    db = _db()
    hall = _find_by_id(db["hall_halls"], hall_id)
    if not hall or (active_only and not _active(hall)):
        abort(404)
    block = _find_by_id(db["hall_blocks"], hall.get("block_id")) or {}
    result = _plain(hall)
    result["block_name"] = block.get("name", "")
    result["building"] = hall.get("building") or block.get("name", "")
    result.setdefault("floor", "")
    result["is_active"] = _active(hall)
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
    db = _db()
    result = _plain(document)
    result["date"] = document.get("booking_date", "")
    result["hall"] = _hall(str(document["hall_id"]), active_only=False)
    requester = db["hall_users"].find_one({"id": document.get("user_id")}) or {}
    result["requested_by"] = {
        "id": str(_public_id(requester)) if requester else "",
        "name": requester.get("name") or requester.get("email", ""),
        "email": requester.get("email", ""),
    }
    result["admin_remark"] = document.get("admin_remark", "")
    return result


def _notify(user_id, title, message, booking_id=None, kind="booking_update"):
    _insert("hall_notifications", "notifications", {
        "user_id": user_id,
        "booking_id": booking_id,
        "type": kind,
        "title": title,
        "message": message,
        "link": "/hall-booking/",
        "is_read": 0,
        "read_at": None,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
    })


def _notify_role(role, title, message, department=None, booking_id=None):
    query = {"role": role, "is_active": 1}
    if department:
        query["department"] = department
    for user in _db()["hall_users"].find(query):
        if user.get("corex_user_id"):
            _notify(user["id"], title, message, booking_id)


@hall_booking_bp.route("/", methods=["GET"])
@login_required
def index():
    _role()
    return render_template("modules/hall_booking.html")


@hall_booking_bp.route("/admin/halls", methods=["GET"])
@login_required
def admin_halls():
    _admin_only()
    return render_template("modules/hall_booking.html")


@hall_booking_bp.route("/api/auth/me", methods=["GET"])
@login_required
def current_user():
    role = _role()
    user = g.current_user
    _hall_user(user)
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
    _admin_only()
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return _error("Block name is required.")
    collection = _db()["hall_blocks"]
    if collection.find_one({"name": name}):
        return _error("A block with that name already exists.", 409, "conflict")
    block = _insert("hall_blocks", "blocks", {
        "name": name,
        "description": str(data.get("description", "")).strip(),
        "is_active": 1,
        "status": "active",
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
    })
    return _json(_plain(block), 201)


@hall_booking_bp.route("/api/halls", methods=["GET", "POST"])
@login_required
def halls():
    if request.method == "GET":
        _role()
        return _json([
            hall for block in _block_and_halls(active_only=True)
            for hall in block["halls"]
        ])
    _admin_only()
    data = request.get_json(silent=True) or {}
    block = _find_by_id(_db()["hall_blocks"], data.get("block_id"))
    try:
        capacity = int(data.get("capacity"))
    except (TypeError, ValueError):
        return _error("A positive hall capacity is required.")
    name = str(data.get("name", "")).strip()
    if not block or not _active(block):
        return _error("The selected block is unavailable.", 404, "not_found")
    if not name or capacity < 1:
        return _error("Hall name and positive capacity are required.")
    block_id = _public_id(block)
    collection = _db()["hall_halls"]
    if collection.find_one({"block_id": block_id, "name": name}):
        return _error("A hall with that name already exists in this block.", 409, "conflict")
    facilities = data.get("facilities", [])
    if not isinstance(facilities, list) or not all(isinstance(item, str) for item in facilities):
        return _error("Facilities must be a list of strings.")
    hall = _insert("hall_halls", "halls", {
        "block_id": block_id,
        "name": name,
        "type": str(data.get("type") or "hall").strip(),
        "capacity": capacity,
        "building": str(data.get("building", "")).strip() or None,
        "floor": str(data.get("floor", "")).strip() or None,
        "facilities": json.dumps(facilities),
        "description": str(data.get("description", "")).strip() or None,
        "photos": "[]",
        "is_active": 1,
        "status": "active",
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
    })
    return _json(_hall(str(_public_id(hall))), 201)


@hall_booking_bp.route("/api/halls/<hall_id>", methods=["GET", "PUT"])
@login_required
def hall_detail(hall_id):
    collection = _db()["hall_halls"]
    hall = _find_by_id(collection, hall_id)
    if not hall:
        abort(404)
    if request.method == "GET":
        _role()
        return _json(_hall(hall_id, active_only=False))
    _admin_only()
    data = request.get_json(silent=True) or {}
    updates = {}
    for key in ("name", "type", "building", "floor", "description"):
        if key in data:
            updates[key] = str(data[key]).strip()
    if "is_active" in data:
        if not isinstance(data["is_active"], bool):
            return _error("is_active must be a boolean.")
        updates["is_active"] = int(data["is_active"])
        updates["status"] = "active" if data["is_active"] else "inactive"
    if "capacity" in data:
        try:
            updates["capacity"] = int(data["capacity"])
        except (TypeError, ValueError):
            return _error("Capacity must be a positive integer.")
        if updates["capacity"] < 1:
            return _error("Capacity must be a positive integer.")
    collection.update_one({"_id": hall["_id"]}, {"$set": updates})
    return _json(_hall(hall_id, active_only=False))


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
    bookings = _db()["hall_booking_requests"]
    result = []
    for block in _block_and_halls(active_only=True):
        for hall in block["halls"]:
            hall_id = _find_by_id(_db()["hall_halls"], hall["id"])["id"]
            conflict = bookings.find_one(
                _slot_query(hall_id, booking_date, start_time, end_time)
            )
            if not conflict:
                result.append(hall)
    return _json(result)


@hall_booking_bp.route("/api/halls/<hall_id>/seat-layout", methods=["GET"])
@login_required
def seat_layout(hall_id):
    _role()
    hall = _hall(hall_id)
    hall_doc = _find_by_id(_db()["hall_halls"], hall_id)
    hall_id_value = _public_id(hall_doc)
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
    bookings = list(_db()["hall_booking_requests"].find(
        _slot_query(hall_id_value, booking_date, start_time, end_time)
    ))
    booking_seats = min(
        hall["capacity"],
        sum(max(0, int(item.get("attendees", 0) or 0)) for item in bookings),
    )
    hall_user = _hall_user(g.current_user)
    own_booking = any(item.get("user_id") == hall_user["id"] for item in bookings)
    reservations = list(_db()["hall_seat_reservations"].find({
        "hall_id": hall_id_value,
        "booking_date": booking_date,
        "session_key": session_key,
        "status": "confirmed",
    }))
    reservation_ids = [_public_id(item) for item in reservations]
    assignments = list(_db()["hall_seat_assignments"].find({
        "reservation_id": {"$in": reservation_ids},
    })) if reservation_ids else []
    reserved_seats = {int(item["seat_number"]) for item in assignments}
    own_reservations = {
        int(item["seat_number"])
        for item in assignments
        if any(
            _public_id(reservation) == item.get("reservation_id")
            and reservation.get("user_id") == hall_user["id"]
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
    hall_user = _hall_user(g.current_user)
    collection = db["hall_booking_requests"]
    if request.method == "GET":
        query = {}
        if request.args.get("mine") == "1" or role in {"student", "faculty", "event_coordinator"}:
            query["user_id"] = hall_user["id"]
        elif role == "hod":
            department = _department(g.current_user)
            if not department:
                return _json([])
            query["department"] = department
        if request.args.get("status"):
            query["status"] = request.args["status"]
        if request.args.get("hall_id"):
            hall = _find_by_id(db["hall_halls"], request.args["hall_id"])
            if not hall:
                return _json([])
            query["hall_id"] = _public_id(hall)
        if request.args.get("date"):
            query["booking_date"] = request.args["date"]
        records = collection.find(query).sort("booking_date", -1).limit(100)
        return _json([_booking_data(record) for record in records])
    if role not in {"faculty", "event_coordinator", "hod", "campus_admin", "super_admin"}:
        abort(403)
    data = request.get_json(silent=True) or {}
    try:
        title, booking_date, start_time, end_time = _slot_values(data)
        hall = _hall(data.get("hall_id"))
        hall_doc = _find_by_id(db["hall_halls"], hall["id"])
        hall_id_value = _public_id(hall_doc)
        attendees = int(data.get("attendees", 0))
    except (ValueError, TypeError) as exc:
        return _error(str(exc))
    if attendees < 1 or attendees > hall["capacity"]:
        return _error(f"Attendee count must be between 1 and {hall['capacity']}.")
    if collection.find_one(_slot_query(hall_id_value, booking_date, start_time, end_time)):
        return _error("This hall is no longer available for the selected session.", 409, "conflict")
    booking = _insert("hall_booking_requests", "bookings", {
        "hall_id": hall_id_value,
        "user_id": hall_user["id"],
        "title": title,
        "purpose": str(data.get("purpose", "")).strip() or None,
        "attendees": attendees,
        "booking_date": booking_date,
        "start_time": start_time,
        "end_time": end_time,
        "status": "PENDING_HOD",
        "department": _department(g.current_user),
        "facilities_requested": "[]",
        "admin_remark": None,
        "decided_by": None,
        "decided_at": None,
        "cancel_reason": None,
        "cancelled_by": None,
        "cancelled_at": None,
        "completed_at": None,
        "version": 1,
        "created_at": datetime.utcnow().isoformat(timespec="seconds"),
        "updated_at": datetime.utcnow().isoformat(timespec="seconds"),
    })
    _notify(hall_user["id"], "Booking request submitted", f"{title} is awaiting HOD review.", booking["id"])
    _notify_role("hod", "HOD action needed", f"{title} is awaiting your recommendation.", booking.get("department"), booking["id"])
    return _json(_booking_data(booking), 201)


def _pending_bookings(status, role):
    if _role() != role:
        abort(403)
    query = {"status": status}
    if role == "hod":
        department = _department(g.current_user)
        hall_user = _hall_user(g.current_user)
        if not department:
            return _json([])
        query["department"] = department
        query["user_id"] = {"$ne": hall_user["id"]}
    records = _db()["hall_booking_requests"].find(query).sort("booking_date", 1).limit(100)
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
    records = _db()["hall_booking_requests"].find({"status": "PENDING_ADMIN"}).sort("booking_date", 1).limit(100)
    return _json([_booking_data(record) for record in records])


@hall_booking_bp.route("/api/bookings/<booking_id>/hod-review", methods=["POST"])
@login_required
def hod_review(booking_id):
    if _role() != "hod":
        abort(403)
    collection = _db()["hall_booking_requests"]
    booking = _find_by_id(collection, booking_id)
    hall_user = _hall_user(g.current_user)
    if (
        not booking
        or booking.get("status") != "PENDING_HOD"
        or booking.get("department") != _department(g.current_user)
        or booking.get("user_id") == hall_user["id"]
    ):
        abort(404)
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action not in {"recommend", "reject"}:
        return _error("Action must be recommend or reject.")
    status = "PENDING_ADMIN" if action == "recommend" else "REJECTED_BY_HOD"
    remark = str(data.get("remark", "")).strip() or None
    collection.update_one({"_id": booking["_id"]}, {"$set": {
        "status": status,
        "admin_remark": remark,
        "decided_by": hall_user["id"],
        "decided_at": datetime.utcnow().isoformat(timespec="seconds"),
        "updated_at": datetime.utcnow().isoformat(timespec="seconds"),
    }})
    review_word = "recommended" if action == "recommend" else "rejected"
    _notify(booking["user_id"], "HOD review completed", f"Your request was {review_word} by the HOD.", booking["id"])
    if action == "recommend":
        _notify_role("campus_admin", "Pending hall approval", f"{booking.get('title', 'A booking')} is awaiting Campus Admin approval.", booking_id=booking["id"])
    return _json({"status": status})


def _review_booking(booking_id, status, allowed_status):
    role = _role()
    if role not in {"campus_admin", "super_admin"}:
        abort(403)
    collection = _db()["hall_booking_requests"]
    booking = _find_by_id(collection, booking_id)
    if not booking or booking.get("status") != allowed_status:
        abort(404)
    hall_user = _hall_user(g.current_user)
    data = request.get_json(silent=True) or {}
    collection.update_one({"_id": booking["_id"]}, {"$set": {
        "status": status,
        "admin_remark": str(data.get("remark", "")).strip() or None,
        "decided_by": hall_user["id"],
        "decided_at": datetime.utcnow().isoformat(timespec="seconds"),
        "updated_at": datetime.utcnow().isoformat(timespec="seconds"),
    }})
    _notify(booking["user_id"], "Booking decision", f"Your booking was {status.lower().replace('_', ' ')}.", booking["id"])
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
    collection = _db()["hall_booking_requests"]
    booking = _find_by_id(collection, booking_id)
    if not booking or booking.get("status") not in OPEN_STATUSES:
        abort(404)
    role = _role()
    hall_user = _hall_user(g.current_user)
    if booking.get("user_id") != hall_user["id"] and role not in {"campus_admin", "super_admin"}:
        abort(403)
    data = request.get_json(silent=True) or {}
    collection.update_one({"_id": booking["_id"]}, {"$set": {
        "status": "CANCELLED",
        "cancel_reason": str(data.get("reason", "")).strip() or None,
        "cancelled_by": hall_user["id"],
        "cancelled_at": datetime.utcnow().isoformat(timespec="seconds"),
        "updated_at": datetime.utcnow().isoformat(timespec="seconds"),
    }})
    return _json({"status": "CANCELLED"})


@hall_booking_bp.route("/api/seat-reservations", methods=["GET"])
@login_required
def seat_reservations():
    hall_user = _hall_user(g.current_user)
    records = _db()["hall_seat_reservations"].find({
        "user_id": hall_user["id"],
        "status": "confirmed",
    }).sort("booking_date", -1).limit(100)
    assignments = _db()["hall_seat_assignments"]
    result = []
    for record in records:
        hall = _hall(str(record["hall_id"]), active_only=False)
        seats = assignments.find({"reservation_id": _public_id(record)}).sort("seat_number", 1)
        result.append({
            "id": str(_public_id(record)),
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
    reservation = _find_by_id(collection, reservation_id)
    if not reservation:
        abort(404)
    hall_user = _hall_user(g.current_user)
    if reservation.get("user_id") != hall_user["id"] and role not in {"campus_admin", "super_admin"}:
        abort(403)
    if reservation.get("status") != "confirmed":
        return _error("This seat reservation is already cancelled.", 409, "invalid_state")
    collection.update_one(
        {"_id": reservation["_id"]},
        {"$set": {"status": "cancelled", "updated_at": datetime.utcnow().isoformat(timespec="seconds")}},
    )
    return _json({"id": str(_public_id(reservation)), "status": "cancelled"})


@hall_booking_bp.route("/api/notifications", methods=["GET"])
@login_required
def notifications():
    hall_user = _hall_user(g.current_user)
    collection = _db()["hall_notifications"]
    records = list(collection.find({"user_id": hall_user["id"]}).sort("created_at", -1).limit(50))
    unread_count = collection.count_documents({"user_id": hall_user["id"], "is_read": {"$in": [0, False]}})
    return _json([_plain(record) for record in records], meta={"unread_count": unread_count})


@hall_booking_bp.route("/api/notifications/<notification_id>/read", methods=["POST"])
@login_required
def mark_notification_read(notification_id):
    hall_user = _hall_user(g.current_user)
    collection = _db()["hall_notifications"]
    notification = _find_by_id(collection, notification_id)
    if not notification or notification.get("user_id") != hall_user["id"]:
        abort(404)
    collection.update_one({"_id": notification["_id"]}, {"$set": {
        "is_read": 1,
        "read_at": datetime.utcnow().isoformat(timespec="seconds"),
    }})
    return _json({"is_read": True})


@hall_booking_bp.route("/api/notifications/read-all", methods=["POST"])
@login_required
def mark_all_notifications_read():
    hall_user = _hall_user(g.current_user)
    _db()["hall_notifications"].update_many(
        {"user_id": hall_user["id"], "is_read": {"$in": [0, False]}},
        {"$set": {"is_read": 1, "read_at": datetime.utcnow().isoformat(timespec="seconds")}},
    )
    return _json({"is_read": True})


@hall_booking_bp.route("/api/notifications/preferences", methods=["GET", "PUT"])
@login_required
def notification_preferences():
    hall_user = _hall_user(g.current_user)
    collection = _db()["hall_notification_preferences"]
    preferences = collection.find_one({"user_id": hall_user["id"]}) or {
        "in_app": 1,
        "email": 1,
    }
    if request.method == "GET":
        return _json({
            "in_app": bool(preferences.get("in_app", 1)),
            "email": bool(preferences.get("email", 1)),
        })
    data = request.get_json(silent=True) or {}
    updates = {}
    for key in ("in_app", "email"):
        if key in data:
            if not isinstance(data[key], bool):
                return _error(f"{key} must be a boolean.")
            updates[key] = int(data[key])
    if updates:
        collection.update_one(
            {"user_id": hall_user["id"]},
            {"$set": {"user_id": hall_user["id"], **updates}},
            upsert=True,
        )
    preferences.update(updates)
    return _json({
        "in_app": bool(preferences.get("in_app", 1)),
        "email": bool(preferences.get("email", 1)),
    })
