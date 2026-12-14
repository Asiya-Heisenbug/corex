"""CoreX Hall Booking Blueprint and MongoDB-backed compatibility routes."""
from pathlib import Path
from flask import Blueprint, abort, current_app, g, jsonify, request, send_from_directory
from services.hall_booking_sso import hall_booking_handoff
from services.permissions import login_required
from bson import ObjectId
from datetime import datetime

HALL_BOOKING_PATH = Path(__file__).resolve().parents[2] / "hall-booking"

# Map CoreX roles to hall booking roles
HALL_BOOKING_ROLE_MAP = {
    "super_admin": "super_admin",
    "campus_admin": "campus_admin",
    "hod": "hod",
    "faculty_staff": "faculty",
    "student": "student",
    "security": "security",
    "event_coordinator": "event_coordinator",
}

hall_booking_bp = Blueprint("hall_booking", __name__, url_prefix="/hall-booking")


def _start_hall_booking(user, next_path=None):
    try:
        return hall_booking_handoff(user, next_path=next_path)
    except ValueError as exc:
        current_app.logger.error("Hall Booking SSO is unavailable: %s", exc)
        return "Hall Booking sign-in is temporarily unavailable.", 503


@hall_booking_bp.route("/")
@login_required
def index():
    if g.current_user.get("role") not in HALL_BOOKING_ROLE_MAP:
        abort(403)
    return _start_hall_booking(g.current_user)


@hall_booking_bp.route("/admin/halls")
@login_required
def admin_halls():
    if g.current_user.get("role") != "super_admin":
        abort(403)
    return _start_hall_booking(g.current_user, next_path="/admin/halls#add")


@hall_booking_bp.route("/client/<path:filename>")
def client_files(filename):
    """Serve client static files"""
    return send_from_directory(HALL_BOOKING_PATH / "client", filename)


# ========== API ROUTES (MongoDB-based) ==========

@hall_booking_bp.route("/api/auth/session", methods=["GET"])
@login_required
def get_session():
    """Expose the authenticated COREX user to the Hall Booking client."""
    user = g.current_user
    hall_role = HALL_BOOKING_ROLE_MAP.get(user.get("role"))

    if not hall_role:
        return jsonify({"success": False, "error": {"code": "forbidden", "message": "Access denied"}}), 403

    department = user.get("department")
    if not department and user.get("department_id"):
        from database import departments
        dept_doc = departments.find_one({"_id": user["department_id"]}, {"code": 1, "name": 1})
        if dept_doc:
            department = dept_doc.get("code") or dept_doc.get("name")

    return jsonify({
        "success": True,
        "data": {
            "id": str(user["_id"]),
            "email": user["email"],
            "name": user.get("name", user["email"]),
            "role": hall_role,
            "department": department,
            "is_active": True
        }
    })


@hall_booking_bp.route("/api/blocks", methods=["GET"])
@login_required
def get_blocks():
    """Get all blocks"""
    from modules.hall_booking.db import blocks_col, dict_to_row

    blocks = list(blocks_col.find({"is_active": True}))
    return jsonify({
        "success": True,
        "data": [dict_to_row(b) for b in blocks]
    })


@hall_booking_bp.route("/api/blocks", methods=["POST"])
@login_required
def create_block():
    """Create a new block"""
    if g.current_user.get("role") != "super_admin":
        abort(403)

    from modules.hall_booking.db import blocks_col

    data = request.json
    block = {
        "name": data["name"],
        "description": data.get("description", ""),
        "is_active": True
    }

    result = blocks_col.insert_one(block)
    block["id"] = str(result.inserted_id)

    return jsonify({"success": True, "data": block}), 201


@hall_booking_bp.route("/api/halls", methods=["GET"])
@login_required
def get_halls():
    """Get all halls"""
    from modules.hall_booking.db import halls_col, dict_to_row

    halls = list(halls_col.find({"is_active": True}))
    return jsonify({
        "success": True,
        "data": [dict_to_row(h) for h in halls]
    })


@hall_booking_bp.route("/api/halls", methods=["POST"])
@login_required
def create_hall():
    """Create a new hall"""
    if g.current_user.get("role") != "super_admin":
        abort(403)

    from modules.hall_booking.db import halls_col

    data = request.json
    hall = {
        "block_id": ObjectId(data["block_id"]),
        "name": data["name"],
        "type": data.get("type", "hall"),
        "capacity": int(data["capacity"]),
        "facilities": data.get("facilities", []),
        "description": data.get("description", ""),
        "is_active": True
    }

    result = halls_col.insert_one(hall)
    hall["id"] = str(result.inserted_id)
    hall["block_id"] = str(hall["block_id"])

    return jsonify({"success": True, "data": hall}), 201


@hall_booking_bp.route("/api/bookings", methods=["GET"])
@login_required
def get_bookings():
    """Get bookings (filtered by user role)"""
    from modules.hall_booking.db import bookings_col, dict_to_row
    from database import users as users_col

    user = g.current_user
    role = HALL_BOOKING_ROLE_MAP.get(user.get("role"))

    # Build query based on role
    query = {}
    if role == "student":
        query["user_id"] = user["_id"]
    elif role == "hod":
        # HOD sees bookings from their department
        query["status"] = {"$in": ["PENDING_HOD", "APPROVED", "REJECTED_BY_HOD"]}

    bookings = list(bookings_col.find(query).sort("booking_date", -1).limit(100))

    # Populate user names
    result = []
    for booking in bookings:
        booking_dict = dict_to_row(booking)

        # Get user name
        user_doc = users_col.find_one({"_id": booking["user_id"]}, {"name": 1, "email": 1})
        if user_doc:
            booking_dict["user_name"] = user_doc.get("name", user_doc["email"])

        result.append(booking_dict)

    return jsonify({"success": True, "data": result})


@hall_booking_bp.route("/api/bookings", methods=["POST"])
@login_required
def create_booking():
    """Create a new booking"""
    from modules.hall_booking.db import bookings_col

    data = request.json
    booking = {
        "hall_id": ObjectId(data["hall_id"]),
        "user_id": g.current_user["_id"],
        "title": data["title"],
        "purpose": data.get("purpose", ""),
        "attendees": int(data.get("attendees", 0)),
        "booking_date": data["booking_date"],
        "start_time": data["start_time"],
        "end_time": data["end_time"],
        "status": "PENDING_HOD",
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow()
    }

    # Check for conflicts
    conflicts = bookings_col.find_one({
        "hall_id": booking["hall_id"],
        "booking_date": booking["booking_date"],
        "status": {"$in": ["PENDING_HOD", "PENDING_ADMIN", "APPROVED"]},
        "$or": [
            {"start_time": {"$lt": booking["end_time"]}, "end_time": {"$gt": booking["start_time"]}}
        ]
    })

    if conflicts:
        return jsonify({
            "success": False,
            "error": {"code": "conflict", "message": "Hall is already booked for this time slot"}
        }), 409

    result = bookings_col.insert_one(booking)
    booking["id"] = str(result.inserted_id)
    booking["hall_id"] = str(booking["hall_id"])
    booking["user_id"] = str(booking["user_id"])

    return jsonify({"success": True, "data": booking}), 201


@hall_booking_bp.route("/api/bookings/<booking_id>/approve", methods=["POST"])
@login_required
def approve_booking(booking_id):
    """Approve a booking"""
    from modules.hall_booking.db import bookings_col

    role = HALL_BOOKING_ROLE_MAP.get(g.current_user.get("role"))
    if role not in ["hod", "campus_admin", "super_admin"]:
        abort(403)

    booking = bookings_col.find_one({"_id": ObjectId(booking_id)})
    if not booking:
        abort(404)

    # Update status based on role
    new_status = "APPROVED" if role in ["campus_admin", "super_admin"] else "PENDING_ADMIN"

    bookings_col.update_one(
        {"_id": ObjectId(booking_id)},
        {
            "$set": {
                "status": new_status,
                "decided_by": g.current_user["_id"],
                "decided_at": datetime.utcnow(),
                "updated_at": datetime.utcnow()
            }
        }
    )

    return jsonify({"success": True, "data": {"status": new_status}})


@hall_booking_bp.route("/api/bookings/<booking_id>/reject", methods=["POST"])
@login_required
def reject_booking(booking_id):
    """Reject a booking"""
    from modules.hall_booking.db import bookings_col

    role = HALL_BOOKING_ROLE_MAP.get(g.current_user.get("role"))
    if role not in ["hod", "campus_admin", "super_admin"]:
        abort(403)

    data = request.json
    remark = data.get("remark", "")

    new_status = "REJECTED_BY_ADMIN" if role in ["campus_admin", "super_admin"] else "REJECTED_BY_HOD"

    bookings_col.update_one(
        {"_id": ObjectId(booking_id)},
        {
            "$set": {
                "status": new_status,
                "admin_remark": remark,
                "decided_by": g.current_user["_id"],
                "decided_at": datetime.utcnow(),
                "updated_at": datetime.utcnow()
            }
        }
    )

    return jsonify({"success": True, "data": {"status": new_status}})


@hall_booking_bp.route("/api", methods=["GET"])
def api_info():
    """API info endpoint"""
    return jsonify({
        "success": True,
        "data": {
            "service": "Hall Booking API (MongoDB)",
            "version": "2.0",
            "integrated": True
        }
    })
