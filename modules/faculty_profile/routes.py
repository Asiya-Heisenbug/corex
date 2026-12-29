from datetime import datetime, timezone
from argon2 import PasswordHasher
from flask import Blueprint, flash, g, redirect, render_template, request, url_for
from database import classrooms, departments, faculty_profiles, users
from services.audit import log_action
from services.passwords import verify_password
from services.permissions import (
    CAMPUS_ADMIN, FACULTY_STAFF, HOD, SUPER_ADMIN, roles_required,
)

faculty_profile_bp = Blueprint("faculty_profile", __name__, url_prefix="/faculty/profile")
_argon = PasswordHasher()

FACULTY_HUB_ROLES = (FACULTY_STAFF, HOD, CAMPUS_ADMIN, SUPER_ADMIN)

AVAILABILITY_OPTIONS = [
    ("available", "Available in Cabin"),
    ("in_class", "In Class / Lecture"),
    ("busy", "Busy / Meeting"),
    ("on_leave", "On Leave"),
]


def _default_prefs():
    return {
        "gate_pass_alerts": True,
        "campus_connect_alerts": True,
        "leave_updates": True,
        "substitution_requests": True,
        "attendance_reminders": True,
    }


def get_faculty_profile_doc(user_id):
    doc = faculty_profiles.find_one({"user_id": user_id}) or {}
    prefs = {**_default_prefs(), **(doc.get("notif_prefs") or {})}
    return {
        "phone": doc.get("phone", ""),
        "cabin_room": doc.get("cabin_room", ""),
        "designation": doc.get("designation", ""),
        "qualification": doc.get("qualification", ""),
        "specialization": doc.get("specialization", ""),
        "bio": doc.get("bio", ""),
        "availability_status": doc.get("availability_status", "available"),
        "notif_prefs": prefs,
        "updated_at": doc.get("updated_at"),
    }


@faculty_profile_bp.route("/", methods=["GET"])
@roles_required(*FACULTY_HUB_ROLES)
def index():
    user = g.current_user
    dept = departments.find_one({"_id": user.get("department_id")}) if user.get("department_id") else None
    hod = None
    if user.get("department_id"):
        hod = users.find_one({"department_id": user["department_id"], "role": HOD, "is_active": True})
    rooms = list(classrooms.find({"is_active": True}, {"name": 1, "code": 1, "building": 1}).sort("name", 1).limit(80))
    profile = get_faculty_profile_doc(user["_id"])
    return render_template(
        "modules/faculty_profile.html",
        user=user,
        dept=dept,
        hod=hod,
        rooms=rooms,
        profile=profile,
        availability_options=AVAILABILITY_OPTIONS,
    )


@faculty_profile_bp.route("/save", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def save_profile():
    user = g.current_user
    availability = request.form.get("availability_status", "available").strip()
    if availability not in {k for k, _ in AVAILABILITY_OPTIONS}:
        availability = "available"

    notif_prefs = {
        "gate_pass_alerts": bool(request.form.get("pref_gate_pass")),
        "campus_connect_alerts": bool(request.form.get("pref_campus_connect")),
        "leave_updates": bool(request.form.get("pref_leave")),
        "substitution_requests": bool(request.form.get("pref_sub")),
        "attendance_reminders": bool(request.form.get("pref_attendance")),
    }

    now = datetime.now(timezone.utc)
    update_doc = {
        "user_id": user["_id"],
        "phone": request.form.get("phone", "").strip()[:30],
        "cabin_room": request.form.get("cabin_room", "").strip()[:80],
        "designation": request.form.get("designation", "").strip()[:80],
        "qualification": request.form.get("qualification", "").strip()[:120],
        "specialization": request.form.get("specialization", "").strip()[:120],
        "bio": request.form.get("bio", "").strip()[:500],
        "availability_status": availability,
        "notif_prefs": notif_prefs,
        "updated_at": now,
    }
    faculty_profiles.update_one({"user_id": user["_id"]}, {"$set": update_doc}, upsert=True)
    log_action(user["_id"], "update_profile", "faculty_profile", "faculty_profiles", user["_id"])
    flash("Profile and preferences saved.", "ok")
    return redirect(url_for("faculty_profile.index"))


@faculty_profile_bp.route("/password", methods=["POST"])
@roles_required(*FACULTY_HUB_ROLES)
def change_password():
    user = g.current_user
    current_pw = request.form.get("current_password", "")
    new_pw = request.form.get("new_password", "")
    confirm_pw = request.form.get("confirm_password", "")

    if not verify_password(user.get("password_hash"), current_pw):
        flash("Current password is incorrect.", "err")
        return redirect(url_for("faculty_profile.index"))
    if len(new_pw) < 8:
        flash("New password must be at least 8 characters.", "err")
        return redirect(url_for("faculty_profile.index"))
    if new_pw != confirm_pw:
        flash("New passwords do not match.", "err")
        return redirect(url_for("faculty_profile.index"))

    users.update_one(
        {"_id": user["_id"]},
        {"$set": {"password_hash": _argon.hash(new_pw), "updated_at": datetime.now(timezone.utc)}},
    )
    log_action(user["_id"], "change_password", "faculty_profile", "users", user["_id"])
    flash("Password updated successfully.", "ok")
    return redirect(url_for("faculty_profile.index"))
