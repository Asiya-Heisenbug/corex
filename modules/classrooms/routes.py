from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from bson import ObjectId
from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for
from pymongo.errors import DuplicateKeyError

from database import classrooms, hall_bookings, serialize, to_oid, users
from services.audit import log_action
from services.buildings import BUILDINGS, is_valid_building
from services.facilities import FACILITIES
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, MAINTENANCE, SECURITY, SUPER_ADMIN,
    login_required, roles_required,
)

classrooms_bp = Blueprint("classrooms", __name__, url_prefix="/classrooms")
IST = ZoneInfo("Asia/Kolkata")
MANAGERS = (SUPER_ADMIN, CAMPUS_ADMIN)
STAFF_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR, SECURITY, MAINTENANCE)
ROOM_TYPES = ("classroom", "laboratory", "hall")
AVAILABILITY = ("available", "occupied", "maintenance")
TIME_SLOTS = [
    (f"{h:02d}:{m:02d}", datetime(2000, 1, 1, h, m).strftime("%I:%M %p"))
    for h in range(8, 19)
    for m in (0, 15, 30, 45)
    if h * 60 + m <= 18 * 60
]
TIME_VALUES = {value for value, _ in TIME_SLOTS}
SORT_ORDER = [("building", 1), ("floor", 1), ("room_code", 1)]
UPCOMING_DAYS = 7
UPCOMING_LIMIT = 50
BOOKABLE_FIELDS = {
    "room_code": 1,
    "room_name": 1,
    "room_type": 1,
    "building": 1,
    "floor": 1,
    "capacity": 1,
    "facilities": 1,
    "availability_status": 1,
    "is_bookable": 1,
}


class ValidationError(ValueError):
    pass


def _utcnow():
    return datetime.now(timezone.utc)


def _to_ist(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST)


def _fmt(value):
    if value is None:
        return "-"
    return _to_ist(value).strftime("%d/%m/%Y %I:%M %p")


def _back():
    return redirect(url_for("classrooms.list_classrooms"))


def _is_ajax():
    return request.headers.get("X-Requested-With") == "fetch"


def _reply(message, ok=True, **extra):
    if _is_ajax():
        payload = {"ok": ok, "message": message}
        payload.update(extra)
        return jsonify(payload), (200 if ok else 400)
    flash(message)
    return _back()


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _room_oid(value):
    try:
        return to_oid(value)
    except ValueError:
        abort(404)


def _facilities_from(values):
    chosen = []
    for value in values:
        if value in FACILITIES and value not in chosen:
            chosen.append(value)
    return chosen


def _slot_from_form(values):
    date_str = values.get("date", "").strip()
    start_str = values.get("start_time", "").strip()
    end_str = values.get("end_time", "").strip()

    if not (date_str and start_str and end_str):
        raise ValidationError("Please pick a date, start time and end time.")
    if start_str not in TIME_VALUES or end_str not in TIME_VALUES:
        raise ValidationError("Please pick the times from the list.")

    try:
        start_local = datetime.strptime(f"{date_str} {start_str}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
        end_local = datetime.strptime(f"{date_str} {end_str}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
    except ValueError:
        raise ValidationError("Date must be in DD/MM/YYYY format.")

    if end_local <= start_local:
        raise ValidationError("End time must be after start time.")

    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _window_from(values):
    day = values.get("date", "").strip()
    start = values.get("start_time", "").strip()
    end = values.get("end_time", "").strip()
    try:
        s = datetime.strptime(f"{day} {start}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
        e = datetime.strptime(f"{day} {end}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
    except ValueError:
        return None
    if e <= s:
        return None
    return s.astimezone(timezone.utc), e.astimezone(timezone.utc)


def _busy_map(start, end):
    rows = hall_bookings.find({
        "status": {"$ne": "cancelled"},
        "start_at": {"$lt": end},
        "end_at": {"$gt": start},
        "venue_id": {"$exists": True},
    })
    return {str(b["venue_id"]): b for b in rows}


def _next_booking_map(now):
    rows = hall_bookings.find({
        "status": {"$ne": "cancelled"},
        "end_at": {"$gt": now},
        "start_at": {"$lt": now + timedelta(days=UPCOMING_DAYS)},
        "venue_id": {"$exists": True},
    }).sort("start_at", 1)
    result = {}
    for b in rows:
        result.setdefault(str(b["venue_id"]), b)
    return result


def _booking_label(booking, prefix=""):
    start = _to_ist(booking["start_at"])
    end = _to_ist(booking["end_at"])
    return (
        f"{prefix}{start.strftime('%d/%m %I:%M %p')} – {end.strftime('%I:%M %p')} · "
        f"{booking.get('purpose', '')} ({booking.get('booked_by_name', '-')})"
    )


def _classroom_from_form(form):
    room_code = form.get("room_code", "").strip().upper()
    room_type = form.get("room_type", "")
    building = form.get("building", "").strip()
    availability = form.get("availability_status", "available")
    capacity = _int(form.get("capacity"))
    floor = _int(form.get("floor"), 0)
    department = form.get("department_id", "").strip()

    if not room_code:
        raise ValidationError("Room code is required.")
    if room_type not in ROOM_TYPES:
        raise ValidationError("Invalid room type.")
    if not is_valid_building(building):
        raise ValidationError("Please select a valid building.")
    if availability not in AVAILABILITY:
        raise ValidationError("Invalid availability status.")
    if capacity is None or capacity < 1:
        raise ValidationError("Capacity must be at least 1.")

    try:
        department_id = to_oid(department) if department else None
    except ValueError:
        raise ValidationError("Invalid department.")

    return {
        "room_code": room_code,
        "room_name": form.get("room_name", "").strip(),
        "room_type": room_type,
        "building": building,
        "floor": floor,
        "capacity": capacity,
        "department_id": department_id,
        "facilities": _facilities_from(form.getlist("facilities")),
        "availability_status": availability,
        "is_bookable": form.get("is_bookable") == "on",
        "notes": form.get("notes", "").strip(),
        "updated_at": _utcnow(),
    }


def _filters(args):
    query = {}

    if args.get("room_type") in ROOM_TYPES:
        query["room_type"] = args["room_type"]

    if is_valid_building(args.get("building", "")):
        query["building"] = args["building"]

    facilities = _facilities_from(args.getlist("facility"))
    if facilities:
        query["facilities"] = {"$all": facilities}

    return query


def _can_reject(user, booking, booker_dept):
    if booking.get("module") == "events" or booking.get("booked_by") == user["_id"]:
        return False
    if user["role"] in MANAGERS:
        return True
    return (
        user["role"] == HOD
        and user.get("department_id") is not None
        and booker_dept == user["department_id"]
    )


def _booking_row(b, user, booker_dept=None):
    is_event = b.get("module") == "events"
    own = b.get("booked_by") == user["_id"]
    active = b.get("status") != "cancelled"
    return {
        "id": str(b["_id"]),
        "room_code": b.get("venue_code", "-"),
        "start": _fmt(b.get("start_at")),
        "end": _fmt(b.get("end_at")),
        "booked_by": b.get("booked_by_name", "-"),
        "purpose": b.get("purpose", ""),
        "start_iso": b["start_at"].isoformat() if b.get("start_at") else "",
        "is_event": is_event,
        "event_url": url_for("events.event_detail", event_id=str(b["event_id"])) if is_event and b.get("event_id") else "",
        "can_cancel": not is_event and active and (own or user["role"] in MANAGERS),
        "cancel_url": url_for("classrooms.cancel_booking", booking_id=str(b["_id"])),
        "can_reject": not is_event and active and not own and _can_reject(user, b, booker_dept),
        "reject_url": url_for("classrooms.reject_booking", booking_id=str(b["_id"])),
    }


def _upcoming_bookings(user):
    now = _utcnow()
    rows = list(
        hall_bookings.find({
            "status": {"$ne": "cancelled"},
            "end_at": {"$gt": now},
            "start_at": {"$lt": now + timedelta(days=UPCOMING_DAYS)},
        })
        .sort("start_at", 1)
        .limit(UPCOMING_LIMIT)
    )
    booker_ids = list({b["booked_by"] for b in rows if b.get("booked_by")})
    dept_of = {
        u["_id"]: u.get("department_id")
        for u in users.find({"_id": {"$in": booker_ids}}, {"department_id": 1})
    }
    return [_booking_row(b, user, dept_of.get(b.get("booked_by"))) for b in rows]


def find_bookable_classrooms(room_type=None, min_capacity=None, building=None):
    query = {"is_bookable": True, "availability_status": "available"}

    if room_type in ROOM_TYPES:
        query["room_type"] = room_type

    capacity = _int(min_capacity)
    if capacity:
        query["capacity"] = {"$gte": capacity}

    if is_valid_building(building or ""):
        query["building"] = building

    return [serialize(r) for r in classrooms.find(query, BOOKABLE_FIELDS).sort(SORT_ORDER)]


@classrooms_bp.route("/", methods=["GET"])
@login_required
def list_classrooms():
    user = g.current_user
    can_edit = user["role"] in STAFF_ROLES

    slot = None
    if request.args.get("date") or request.args.get("start_time") or request.args.get("end_time"):
        try:
            slot = _slot_from_form(request.args)
        except ValidationError as exc:
            flash(str(exc))

    busy = _busy_map(*slot) if slot else _next_booking_map(_utcnow())
    rooms = list(classrooms.find(_filters(request.args)).sort(SORT_ORDER))
    busy_labels = {
        key: _booking_label(b, prefix="" if slot else "Next: ")
        for key, b in busy.items()
    }

    return render_template(
        "modules/classrooms.html",
        rooms=rooms,
        buildings=BUILDINGS,
        room_types=ROOM_TYPES,
        availability_options=AVAILABILITY,
        facilities=FACILITIES,
        time_slots=TIME_SLOTS,
        filters=request.args,
        can_edit=can_edit,
        slot_chosen=slot is not None,
        busy_labels=busy_labels,
        bookings=_upcoming_bookings(user) if can_edit else [],
    )


@classrooms_bp.route("/api/free-rooms", methods=["GET"])
@login_required
def free_rooms_api():
    building = request.args.get("building", "")
    window = _window_from(request.args)
    if not is_valid_building(building) or window is None:
        return jsonify([])
    start, end = window
    busy_ids = [ObjectId(key) for key in _busy_map(start, end)]
    query = {"building": building, "is_bookable": True, "availability_status": "available"}
    if busy_ids:
        query["_id"] = {"$nin": busy_ids}
    capacity = _int(request.args.get("capacity"), 0)
    if capacity:
        query["capacity"] = {"$gte": capacity}
    rooms = classrooms.find(query, BOOKABLE_FIELDS).sort(SORT_ORDER)
    return jsonify([
        {
            "id": str(r["_id"]),
            "label": f"{r['room_code']} · Floor {r.get('floor', 0)} · {r.get('capacity', 0)} seats",
        }
        for r in rooms
    ])


@classrooms_bp.route("/", methods=["POST"])
@roles_required(*STAFF_ROLES)
def create_classroom():
    try:
        data = _classroom_from_form(request.form)
    except ValidationError as exc:
        return _reply(str(exc), False)

    data.update({"created_by": g.current_user["_id"], "created_at": _utcnow()})

    try:
        result = classrooms.insert_one(data)
    except DuplicateKeyError:
        return _reply("A room with this code already exists.", False)

    log_action(g.current_user["_id"], "create_classroom", "classrooms", "classrooms", result.inserted_id)
    return _reply("Room added.")


@classrooms_bp.route("/<room_id>/update", methods=["POST"])
@roles_required(*STAFF_ROLES)
def update_classroom(room_id):
    oid = _room_oid(room_id)

    try:
        data = _classroom_from_form(request.form)
    except ValidationError as exc:
        return _reply(str(exc), False)

    if "department_id" not in request.form:
        data.pop("department_id", None)
    if "notes" not in request.form:
        data.pop("notes", None)

    try:
        result = classrooms.update_one({"_id": oid}, {"$set": data})
    except DuplicateKeyError:
        return _reply("A room with this code already exists.", False)

    if result.matched_count == 0:
        abort(404)

    log_action(g.current_user["_id"], "update_classroom", "classrooms", "classrooms", oid)
    room = serialize(classrooms.find_one({"_id": oid}, BOOKABLE_FIELDS))
    return _reply("Room updated.", room=room)


@classrooms_bp.route("/<room_id>/availability", methods=["POST"])
@roles_required(*STAFF_ROLES)
def update_availability(room_id):
    oid = _room_oid(room_id)

    status = request.form.get("availability_status", "")
    if status not in AVAILABILITY:
        return _reply("Invalid availability status.", False)

    result = classrooms.update_one(
        {"_id": oid},
        {"$set": {"availability_status": status, "updated_at": _utcnow()}},
    )

    if result.matched_count == 0:
        abort(404)

    log_action(g.current_user["_id"], "update_availability", "classrooms", "classrooms", oid, {"status": status})
    return _reply("Availability updated.", status=status)


@classrooms_bp.route("/<room_id>/book", methods=["POST"])
@roles_required(*STAFF_ROLES)
def book_classroom(room_id):
    oid = _room_oid(room_id)
    room = classrooms.find_one({"_id": oid})
    if room is None:
        abort(404)

    if not room.get("is_bookable") or room.get("availability_status") != "available":
        return _reply("This room is not available for booking.", False)

    try:
        start, end = _slot_from_form(request.form)
    except ValidationError as exc:
        return _reply(str(exc), False)

    if start < _utcnow():
        return _reply("You cannot book a time that has already passed.", False)

    purpose = request.form.get("purpose", "").strip()[:200]
    if not purpose:
        return _reply("Please enter the purpose of the booking.", False)

    clash = hall_bookings.find_one(
        {
            "venue_id": oid,
            "status": {"$ne": "cancelled"},
            "start_at": {"$lt": end},
            "end_at": {"$gt": start},
        },
        {"_id": 1},
    )
    if clash:
        return _reply("This room is already booked for that time.", False)

    user = g.current_user
    result = hall_bookings.insert_one({
        "module": "classrooms",
        "venue_id": oid,
        "venue_code": room["room_code"],
        "start_at": start,
        "end_at": end,
        "booked_by": user["_id"],
        "booked_by_name": user.get("name", ""),
        "purpose": purpose,
        "status": "confirmed",
        "created_at": _utcnow(),
    })

    overlaps = hall_bookings.count_documents({
        "venue_id": oid,
        "status": {"$ne": "cancelled"},
        "start_at": {"$lt": end},
        "end_at": {"$gt": start},
    })
    if overlaps > 1:
        hall_bookings.delete_one({"_id": result.inserted_id})
        return _reply("This room was just booked by someone else for that time.", False)

    log_action(user["_id"], "book_classroom", "classrooms", "hall_bookings", result.inserted_id, {"room": room["room_code"]})
    booking = hall_bookings.find_one({"_id": result.inserted_id})
    return _reply(f"{room['room_code']} booked.", booking=_booking_row(booking, user, user.get("department_id")))


@classrooms_bp.route("/bookings/<booking_id>/cancel", methods=["POST"])
@roles_required(*STAFF_ROLES)
def cancel_booking(booking_id):
    oid = _room_oid(booking_id)
    booking = hall_bookings.find_one({"_id": oid, "module": {"$ne": "events"}})
    if booking is None:
        abort(404)

    user = g.current_user
    if booking.get("booked_by") != user["_id"] and user["role"] not in MANAGERS:
        abort(403)

    hall_bookings.update_one(
        {"_id": oid},
        {"$set": {"status": "cancelled", "cancelled_at": _utcnow(), "cancelled_by": user["_id"]}},
    )
    log_action(user["_id"], "cancel_booking", "classrooms", "hall_bookings", oid)
    return _reply("Booking cancelled.")


@classrooms_bp.route("/bookings/<booking_id>/reject", methods=["POST"])
@roles_required(*STAFF_ROLES)
def reject_booking(booking_id):
    oid = _room_oid(booking_id)
    booking = hall_bookings.find_one({"_id": oid})
    if booking is None or booking.get("module") == "events" or booking.get("status") == "cancelled":
        return _reply("This booking cannot be rejected.", False)

    user = g.current_user
    booker = users.find_one({"_id": booking.get("booked_by")}, {"department_id": 1}) if booking.get("booked_by") else None
    booker_dept = booker.get("department_id") if booker else None
    if not _can_reject(user, booking, booker_dept):
        abort(403)

    reason = request.form.get("reason", "").strip()[:300]
    if len(reason) < 3:
        return _reply("Enter a reason of at least 3 characters.", False)

    now = _utcnow()
    hall_bookings.update_one(
        {"_id": oid},
        {"$set": {
            "status": "cancelled",
            "rejected": True,
            "rejection_reason": reason,
            "rejected_by": user["_id"],
            "cancelled_at": now,
            "cancelled_by": user["_id"],
        }},
    )
    if booking.get("booked_by"):
        create_notification(
            booking["booked_by"],
            "Room booking rejected",
            f"Your booking of {booking.get('venue_code', '-')} was rejected. Reason: {reason}",
            "classrooms",
            oid,
            url_for("classrooms.list_classrooms"),
        )
    log_action(user["_id"], "reject_booking", "classrooms", "hall_bookings", oid, {"reason": reason})
    return _reply("Booking rejected and the requester has been notified.")


@classrooms_bp.route("/department-bookings", methods=["GET"])
@roles_required(HOD)
def department_bookings():
    user = g.current_user
    department_id = user.get("department_id")
    if department_id is None:
        abort(403)

    member_ids = [m["_id"] for m in users.find({"department_id": department_id}, {"_id": 1})]
    rows = list(
        hall_bookings.find({
            "booked_by": {"$in": member_ids},
            "status": {"$ne": "cancelled"},
            "end_at": {"$gt": _utcnow()},
        })
        .sort("start_at", 1)
        .limit(100)
    )
    view = [
        {
            "kind": "Event" if b.get("module") == "events" else "Room",
            "room_code": b.get("venue_code", "-"),
            "start": _fmt(b.get("start_at")),
            "end": _fmt(b.get("end_at")),
            "booked_by": b.get("booked_by_name", "-"),
            "purpose": b.get("purpose", ""),
            "status": b.get("status", "confirmed").capitalize(),
        }
        for b in rows
    ]
    return render_template("modules/department_bookings.html", bookings=view)


@classrooms_bp.route("/api/bookable", methods=["GET"])
@login_required
def bookable_api():
    return jsonify(find_bookable_classrooms(
        request.args.get("room_type"),
        request.args.get("min_capacity"),
        request.args.get("building"),
    ))