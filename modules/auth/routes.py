import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, flash, make_response, redirect, render_template, request, session, url_for
from pymongo import ReturnDocument

from database import client, password_reset_tokens, sessions, users
from services.api_tokens import hash_refresh_token
from services.audit import log_action
from services.auth_rate_limit import IP_WINDOW, is_ip_rate_limited
from services.auth_security import current_token_version, next_token_version, password_meets_policy
from services.email import EmailDeliveryError, send_password_reset_email
from services.passwords import hash_password, verify_password
from services.permissions import get_current_user

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

LOCKOUT = timedelta(minutes=15)
RESET_TOKEN_LIFETIME = timedelta(minutes=30)
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
RESET_REQUEST_MESSAGE = "If an active account matches that email, reset instructions will be sent."
GATE_PASS_ROLES = {
    "super_admin", "campus_admin", "hod", "faculty_staff", "student", "security",
}
LOGIN_MODULES = {"gate_pass"}


class InvalidPasswordReset(Exception):
    pass


def _utcnow():
    return datetime.now(timezone.utc)


def _as_utc(value):
    if value and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _password_reset_settings():
    api_key = (current_app.config.get("BREVO_API_KEY") or "").strip()
    sender = (current_app.config.get("MAIL_FROM") or "").strip()
    sender_name = (current_app.config.get("MAIL_FROM_NAME") or "COREX").strip()
    base_url = (current_app.config.get("COREX_PUBLIC_URL") or "").strip()
    refresh_secret = current_app.config.get("REFRESH_HASH_SECRET", "")
    if (
        not api_key
        or api_key.lower() == "placeholder"
        or not EMAIL_PATTERN.fullmatch(sender)
        or not isinstance(refresh_secret, str)
        or len(refresh_secret.encode("utf-8")) < 32
    ):
        return None
    if not base_url:
        if current_app.config.get("ENVIRONMENT") == "production":
            return None
        base_url = request.url_root.rstrip("/")
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (
            current_app.config.get("ENVIRONMENT") == "production"
            and parsed.scheme != "https"
        )
    ):
        return None
    return api_key, sender, sender_name, base_url.rstrip("/"), refresh_secret


def _password_reset_page(message=None, token="", status=200):
    response = make_response(render_template(
        "reset_password.html",
        message=message,
        reset_token=token,
    ), status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _forgot_password_page(message=None, status=200):
    response = make_response(render_template("forgot_password.html", message=message), status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _private_auth_page(template, **context):
    response = make_response(render_template(template, **context))
    response.headers["Cache-Control"] = "no-store"
    return response


def _module_allowed(user, module):
    return module == "gate_pass" and user.get("role") in GATE_PASS_ROLES


def _module_redirect(user, module, next_path=None):
    if module == "gate_pass" and user.get("role") == "security":
        return redirect(url_for("gate.scan"))
    return redirect(url_for("gate.gate_passes_page"))


def _login_form_context():
    values = request.form if request.method == "POST" else request.args
    module = values.get("module", "gate_pass")
    if module not in LOGIN_MODULES:
        module = "gate_pass"
    return module, ""


@auth_bp.route("/change-password", methods=["GET", "POST"])
def change_password():
    user = get_current_user()
    if user is None:
        abort(401)
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        current_valid, _ = verify_password(current, user.get("password_hash", ""))
        if not current_valid:
            flash("Current password is incorrect")
        elif not password_meets_policy(new, (user.get("name", ""), user.get("email", ""))):
            flash("Choose a password with at least 10 characters that is not common or easy to guess.")
        else:
            token_version = next_token_version(user)
            update = {
                "password_hash": hash_password(new),
                "must_change_password": False,
                "token_version": token_version,
                "updated_at": _utcnow(),
            }
            if "passwordHash" in user:
                update["passwordHash"] = update["password_hash"]
            if "mustChangePassword" in user:
                update["mustChangePassword"] = False
            if "tokenVersion" in user:
                update["tokenVersion"] = token_version
            users.update_one({"_id": user["_id"]}, {"$set": update})
            sessions.update_many(
                {"userId": user["_id"], "revokedAt": None},
                {"$set": {"revokedAt": _utcnow()}},
            )
            session["token_version"] = token_version
            flash("Password changed")
            selected_module = session.pop("selected_module", "gate_pass")
            selected_next = session.pop("selected_next", None)
            return _module_redirect(user, selected_module, selected_next)
    return _private_auth_page("change_password.html")


@auth_bp.route("/2fa/setup", methods=["GET", "POST"])
@auth_bp.route("/2fa/verify", methods=["GET", "POST"])
def legacy_mfa_redirect():
    user = get_current_user()
    session.pop("totp_setup_secret", None)
    session.pop("pending_mfa_user_id", None)
    session.pop("pending_mfa_started_at", None)
    if user is None:
        return redirect(url_for("auth.login"))
    return redirect(url_for("auth.login"))

@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    selected_module, next_path = _login_form_context()
    if request.method == "POST":
        module = request.form.get("module", "gate_pass").strip()
        if module not in LOGIN_MODULES:
            flash("Choose Gate Pass.")
            return render_template(
                "login.html", selected_module=selected_module, next_path=next_path,
            ), 400
        refresh_secret = current_app.config.get("REFRESH_HASH_SECRET", "")
        if not isinstance(refresh_secret, str) or len(refresh_secret.encode("utf-8")) < 32:
            current_app.logger.error("REFRESH_HASH_SECRET is not configured for login rate limiting.")
            return render_template(
                "login.html", selected_module=selected_module, next_path=next_path,
            ), 503
        if is_ip_rate_limited(request.remote_addr, refresh_secret):
            flash(f"Too many sign-in attempts. Try again in {int(IP_WINDOW.total_seconds() // 60)} minutes.")
            return render_template(
                "login.html", selected_module=selected_module, next_path=next_path,
            ), 429
        identifier = request.form.get("email", "").strip()
        email = identifier.lower()
        password = request.form.get("password", "")
        user = users.find_one({
            "is_active": True,
            "$or": [
                {"email": email},
                {"loginId": identifier.upper()},
            ],
        })
        if user:
            locked_until = _as_utc(user.get("locked_until"))
            if locked_until and locked_until > _utcnow():
                flash("Account is temporarily locked. Try again in 15 minutes.")
                return render_template(
                    "login.html", selected_module=selected_module, next_path=next_path,
                )
        password_valid, needs_rehash = verify_password(
            password,
            user.get("password_hash", "") if user else "",
        )
        if user and password_valid:
            if not _module_allowed(user, module):
                log_action(user["_id"], "module_access_denied", "auth", "users", user["_id"])
                flash("This account does not have access to the selected module.")
                return render_template(
                    "login.html", selected_module=selected_module, next_path=next_path,
                ), 403
            if needs_rehash:
                updated_hash = hash_password(password)
                password_update = {"password_hash": updated_hash}
                if "passwordHash" in user:
                    password_update["passwordHash"] = updated_hash
                users.update_one({"_id": user["_id"]}, {"$set": password_update})
            session.clear()
            session["user_id"] = str(user["_id"])
            session["token_version"] = current_token_version(user)
            session.permanent = True
            users.update_one({"_id": user["_id"]}, {"$set": {
                "failed_logins": 0,
                "locked_until": None,
                "last_login_at": _utcnow(),
            }, "$unset": {"lockout": ""}})
            log_action(user["_id"], "login", "auth", "users", user["_id"])
            if user.get("must_change_password") or user.get("mustChangePassword"):
                session["selected_module"] = module
                if next_path:
                    session["selected_next"] = next_path
                return redirect(url_for("auth.change_password"))
            return _module_redirect(user, module, next_path)
        if user:
            failed = int(user.get("failed_logins", 0)) + 1
            update = {"failed_logins": failed}
            if failed >= 5:
                update["locked_until"] = _utcnow() + LOCKOUT
            users.update_one({"_id": user["_id"]}, {"$set": update})
        flash("Invalid email or password")
    return render_template(
        "login.html", selected_module=selected_module, next_path=next_path,
    )


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return _forgot_password_page()

    settings = _password_reset_settings()
    if settings is None:
        current_app.logger.error("Password reset email service is not configured.")
        return _forgot_password_page(
            "Password resets are temporarily unavailable. Please contact support.",
            503,
        )
    api_key, sender, sender_name, base_url, refresh_secret = settings
    if is_ip_rate_limited(request.remote_addr, refresh_secret):
        return _forgot_password_page(
            "Too many requests. Please try again later.",
            429,
        )

    email = request.form.get("email", "").strip().lower()
    user = users.find_one({"email": email, "is_active": True}) if EMAIL_PATTERN.fullmatch(email) else None
    if user:
        token = secrets.token_urlsafe(32)
        now = _utcnow()
        token_hash = hash_refresh_token(token, refresh_secret)
        password_reset_tokens.insert_one({
            "userId": user["_id"],
            "tokenHash": token_hash,
            "createdAt": now,
            "expiresAt": now + RESET_TOKEN_LIFETIME,
            "usedAt": None,
        })
        reset_url = f"{base_url}{url_for('auth.reset_password')}#token={token}"
        try:
            send_password_reset_email(
                api_key,
                sender,
                sender_name,
                email,
                user.get("name", ""),
                reset_url,
            )
        except (EmailDeliveryError, OSError):
            password_reset_tokens.delete_one({"tokenHash": token_hash})
            current_app.logger.exception("Password reset email delivery failed.")

    return _forgot_password_page(RESET_REQUEST_MESSAGE)


@auth_bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "GET":
        return _password_reset_page()

    settings = _password_reset_settings()
    if settings is None:
        current_app.logger.error("Password reset service is not configured.")
        return _password_reset_page(
            "Password resets are temporarily unavailable. Please contact support.",
            status=503,
        )
    _, _, _, _, refresh_secret = settings
    token = request.form.get("token", "")
    if not token or len(token) > 256:
        return _password_reset_page("This reset link is invalid or has expired.", status=400)

    token_hash = hash_refresh_token(token, refresh_secret)
    now = _utcnow()
    token_record = password_reset_tokens.find_one({
        "tokenHash": token_hash,
        "usedAt": None,
        "expiresAt": {"$gt": now},
    })
    if not token_record:
        return _password_reset_page("This reset link is invalid or has expired.", status=400)
    user = users.find_one({"_id": token_record["userId"], "is_active": True})
    if not user:
        return _password_reset_page("This reset link is invalid or has expired.", status=400)

    new_password = request.form.get("new_password", "")
    user_inputs = (user.get("name", ""), user.get("email", ""), user.get("loginId", ""))
    if not password_meets_policy(new_password, user_inputs):
        return _password_reset_page(
            "Choose a stronger password with at least 10 characters.",
            token=token,
            status=400,
        )
    new_hash = hash_password(new_password)

    def consume_reset(db_session):
        consumed_at = _utcnow()
        consumed = password_reset_tokens.find_one_and_update(
            {
                "_id": token_record["_id"],
                "usedAt": None,
                "expiresAt": {"$gt": consumed_at},
            },
            {"$set": {"usedAt": consumed_at}},
            return_document=ReturnDocument.BEFORE,
            session=db_session,
        )
        if not consumed:
            raise InvalidPasswordReset()
        current_user = users.find_one(
            {"_id": consumed["userId"], "is_active": True},
            session=db_session,
        )
        if not current_user:
            raise InvalidPasswordReset()
        token_version = next_token_version(current_user)
        password_update = {
            "password_hash": new_hash,
            "must_change_password": False,
            "token_version": token_version,
        }
        if "passwordHash" in current_user:
            password_update["passwordHash"] = new_hash
        if "mustChangePassword" in current_user:
            password_update["mustChangePassword"] = False
        if "tokenVersion" in current_user:
            password_update["tokenVersion"] = token_version
        updated = users.update_one(
            {"_id": current_user["_id"], "is_active": True},
            {"$set": password_update},
            session=db_session,
        )
        if updated.modified_count != 1:
            raise InvalidPasswordReset()
        sessions.update_many(
            {"userId": current_user["_id"], "revokedAt": None},
            {"$set": {"revokedAt": consumed_at, "revokeReason": "password_reset"}},
            session=db_session,
        )
        password_reset_tokens.update_many(
            {"userId": current_user["_id"], "usedAt": None},
            {"$set": {"usedAt": consumed_at}},
            session=db_session,
        )
        return current_user

    try:
        with client.start_session() as db_session:
            reset_user = db_session.with_transaction(consume_reset)
    except InvalidPasswordReset:
        return _password_reset_page("This reset link is invalid or has expired.", status=400)

    session.clear()
    log_action(reset_user["_id"], "password_reset", "auth", "users", reset_user["_id"])
    flash("Your password has been reset. Please sign in.")
    return redirect(url_for("auth.login"))


@auth_bp.route("/logout", methods=["POST"])
def logout():
    user = get_current_user()
    if user:
        log_action(user["_id"], "logout", "auth", "users", user["_id"])
    session.clear()
    return redirect(url_for("auth.login"))