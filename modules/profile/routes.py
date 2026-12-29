import os
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from argon2 import PasswordHasher
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename
from database import audit_logs, departments, users
from services.audit import log_action
from services.passwords import verify_password
from services.permissions import login_required

profile_bp = Blueprint("profile", __name__, url_prefix="/profile")
_argon = PasswordHasher()
IST = ZoneInfo("Asia/Kolkata")
ALLOWED_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}


def _fmt(value):
    if not value:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d-%m-%Y, %I:%M %p")


@profile_bp.route("/", methods=["GET"])
@login_required
def settings():
    user = g.current_user
    dept = departments.find_one({"_id": user.get("department_id")}, {"name": 1}) if user.get("department_id") else None
    prefs = user.get("notification_prefs") or {
        "events": True,
        "announcements": True,
        "deadlines": True,
        "connect": True,
    }
    privacy = user.get("privacy_settings") or {
        "show_in_directory": True,
        "show_email": False,
        "show_attendance": False,
    }
    login_history = [
        {
            "action": a.get("action", "").replace("_", " ").title(),
            "when": _fmt(a.get("created_at")),
        }
        for a in audit_logs.find({"actor_id": user["_id"], "action": {"$in": ["login", "logout", "change_password", "update_profile"]}})
        .sort("created_at", -1)
        .limit(10)
    ]
    return render_template(
        "modules/profile.html",
        user=user,
        dept_name=dept["name"] if dept else "Campus-wide",
        prefs=prefs,
        privacy=privacy,
        login_history=login_history,
        password_changed=_fmt(user.get("password_changed_at")),
        can_change_password=user.get("role") != "faculty_staff",
        can_view_permissions=user.get("role") in ("super_admin", "campus_admin"),
    )


@profile_bp.route("/avatar/<user_id>/<filename>", methods=["GET"])
@login_required
def avatar_file(user_id, filename):
    safe_uid = secure_filename(user_id)
    safe_name = secure_filename(filename)
    folder = os.path.join(current_app.root_path, "uploads", "avatars", safe_uid)
    return send_from_directory(folder, safe_name)


@profile_bp.route("/update", methods=["POST"])
@login_required
def update_profile():
    user = g.current_user
    name = request.form.get("name", "").strip()[:80]
    phone = request.form.get("phone", "").strip()[:24]
    alt_email = request.form.get("alt_email", "").strip().lower()[:120]
    bio = request.form.get("bio", "").strip()[:240]
    if len(name) < 2:
        flash("Name must be at least 2 characters.")
        return redirect(url_for("profile.settings"))

    avatar_url = user.get("avatar_url", "")
    file = request.files.get("avatar_file")
    if file and file.filename:
        ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
        if ext not in ALLOWED_EXTS:
            flash("Profile picture must be PNG, JPG, WEBP, or GIF.")
            return redirect(url_for("profile.settings"))
        uid = str(user["_id"])
        filename = f"{uuid.uuid4().hex}.{ext}"
        folder = os.path.join(current_app.root_path, "uploads", "avatars", uid)
        os.makedirs(folder, exist_ok=True)
        file.save(os.path.join(folder, filename))
        avatar_url = url_for("profile.avatar_file", user_id=uid, filename=filename)

    prefs = {
        "events": request.form.get("pref_events") == "1",
        "announcements": request.form.get("pref_announcements") == "1",
        "deadlines": request.form.get("pref_deadlines") == "1",
        "connect": request.form.get("pref_connect") == "1",
    }
    privacy = {
        "show_in_directory": request.form.get("priv_directory") == "1",
        "show_email": request.form.get("priv_email") == "1",
        "show_attendance": request.form.get("priv_attendance") == "1",
    }
    users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "name": name,
            "phone": phone,
            "alt_email": alt_email,
            "avatar_url": avatar_url,
            "bio": bio,
            "notification_prefs": prefs,
            "privacy_settings": privacy,
            "updated_at": datetime.now(timezone.utc),
        }},
    )
    log_action(user["_id"], "update_profile", "profile", "users", user["_id"])
    flash("Profile, privacy, and notification settings saved.")
    return redirect(url_for("profile.settings"))


@profile_bp.route("/password", methods=["POST"])
@login_required
def change_password():
    user = g.current_user
    if user.get("role") == "faculty_staff":
        abort(403)
    current_pw = request.form.get("current_password", "")
    new_pw = request.form.get("new_password", "").strip()
    confirm_pw = request.form.get("confirm_password", "").strip()

    if not verify_password(user.get("password_hash"), current_pw):
        flash("Current password is incorrect.")
        return redirect(url_for("profile.settings"))
    if len(new_pw) < 6:
        flash("New password must be at least 6 characters.")
        return redirect(url_for("profile.settings"))
    if new_pw != confirm_pw:
        flash("New password and confirmation do not match.")
        return redirect(url_for("profile.settings"))

    now = datetime.now(timezone.utc)
    users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "password_hash": _argon.hash(new_pw),
            "password_changed_at": now,
            "updated_at": now,
        }},
    )
    log_action(user["_id"], "change_password", "profile", "users", user["_id"])
    flash("Password updated successfully.")
    return redirect(url_for("profile.settings"))


@profile_bp.route("/feedback", methods=["POST"])
@login_required
def submit_feedback():
    user = g.current_user
    message = request.form.get("feedback_message", "").strip()[:800]
    if len(message) < 4:
        flash("Please enter at least a few words of feedback.")
        return redirect(url_for("profile.settings"))
    log_action(user["_id"], "platform_feedback", "profile", "users", user["_id"], {"message": message})
    flash("Thank you! Your feedback has been recorded.")
    return redirect(url_for("profile.settings"))
