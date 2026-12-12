from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from database import users
from services.audit import log_action
from services.login_guard import clear_failures, is_locked, record_failure
from services.passwords import verify_password
from services.permissions import get_current_user

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")
LOCKED_MESSAGE = "Too many failed attempts. Please try again in 15 minutes."


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        session.clear()
        return render_template("login.html")

    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    ip = request.remote_addr or "unknown"

    if is_locked(email, ip):
        flash(LOCKED_MESSAGE)
        return render_template("login.html")

    user = users.find_one({"email": email, "is_active": True})
    if user and verify_password(user.get("password_hash"), password):
        clear_failures(email)
        session.clear()
        session["user_id"] = str(user["_id"])
        session.permanent = True
        log_action(user["_id"], "login", "auth", "users", user["_id"])

        next_url = request.args.get("next", "")
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = url_for("dashboard")
        return redirect(next_url)

    record_failure(email, ip)
    flash("Invalid email or password")
    return render_template("login.html")


@auth_bp.route("/logout", methods=["POST"])
def logout():
    user = get_current_user()
    if user:
        log_action(user["_id"], "logout", "auth", "users", user["_id"])
    session.clear()
    return redirect(url_for("index"))