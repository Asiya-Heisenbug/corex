import re
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, g, redirect, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from ..auth import (
    admin_required, clear_auth_cookies, login_required, make_refresh_token,
    make_token, refresh_user_id, set_auth_cookies,
)
from ..db import IntegrityError, get_db, transaction
from ..notifications import queue_email
from ..utils import ApiError, get_json, ok, pagination, require_fields

bp = Blueprint("auth", __name__, url_prefix="/api")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PUBLIC_COLS = "id, name, email, role, department, phone, mentor_id, is_active, created_at, force_password_change"
VALID_ROLES = {
    "user", "faculty", "hod", "campus_admin", "event_coordinator",
    "super_admin", "student", "security", "maintenance", "admin",
}
COREX_SSO_SALT = "corex-hall-booking-sso-v1"
COREX_SSO_MAX_AGE = 60
COREX_SSO_ROLES = {
    "super_admin", "campus_admin", "hod", "faculty", "student",
    "security", "event_coordinator",
}


def _session_response(user, remember=True, status=200):
    data = {"user": user}
    if current_app.config.get("TESTING") or current_app.config["LEGACY_BEARER_TOKENS"]:
        data["token"] = make_token(user["id"])
    response, response_status = ok(data, status)
    set_auth_cookies(response, user["id"], remember=remember)
    return response, response_status


@bp.post("/auth/sso")
def sso_login():
    secret = current_app.config.get("COREX_SSO_SECRET")
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        current_app.logger.error("COREX_SSO_SECRET is not configured for Hall Booking.")
        raise ApiError("Single sign-on is temporarily unavailable", 503, "sso_unavailable")
    token = request.form.get("token", "")
    if not token or len(token) > 4096:
        raise ApiError("The sign-in handoff is invalid or expired", 401, "invalid_sso_token")
    try:
        claims = URLSafeTimedSerializer(
            secret,
            salt=COREX_SSO_SALT,
        ).loads(token, max_age=COREX_SSO_MAX_AGE)
    except (BadSignature, SignatureExpired):
        raise ApiError("The sign-in handoff is invalid or expired", 401, "invalid_sso_token")

    if not isinstance(claims, dict):
        raise ApiError("The sign-in handoff is invalid", 401, "invalid_sso_token")
    subject = claims.get("sub")
    email = claims.get("email")
    name = claims.get("name")
    role = claims.get("role")
    department = claims.get("department")
    nonce = claims.get("nonce")
    next_path = claims.get("next")
    if (
        claims.get("iss") != "corex"
        or claims.get("aud") != "hall-booking"
        or not isinstance(subject, str)
        or not subject
        or len(subject) > 128
        or not isinstance(email, str)
        or not EMAIL_RE.fullmatch(email)
        or not isinstance(name, str)
        or not name.strip()
        or len(name) > 120
        or role not in COREX_SSO_ROLES
        or (department is not None and (not isinstance(department, str) or len(department) > 100))
        or not isinstance(nonce, str)
        or not 20 <= len(nonce) <= 128
        or next_path not in (None, "/admin/halls", "/admin/halls#add")
    ):
        raise ApiError("The sign-in handoff is invalid", 401, "invalid_sso_token")
    if next_path in ("/admin/halls", "/admin/halls#add") and role != "super_admin":
        raise ApiError("Super Admin access is required for Hall Management", 403, "forbidden")

    email = email.strip().lower()
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(seconds=COREX_SSO_MAX_AGE)).isoformat(timespec="seconds")
    db = get_db()
    with transaction(db):
        db.execute("DELETE FROM sso_nonces WHERE expires_at <= ?", (now.isoformat(timespec="seconds"),))
        try:
            db.execute(
                "INSERT INTO sso_nonces (nonce, expires_at) VALUES (?,?)",
                (nonce, expires_at),
            )
        except IntegrityError as exc:
            raise ApiError("The sign-in handoff has already been used", 401, "replayed_sso_token") from exc

        user = db.execute(
            "SELECT id, email, is_active, corex_user_id FROM users "
            "WHERE corex_user_id=? OR lower(email)=?",
            (subject, email),
        ).fetchone()
        if user and not user["is_active"]:
            raise ApiError("This Hall Booking account is disabled", 403, "account_disabled")
        if user and user["corex_user_id"] not in (None, subject):
            raise ApiError("This e-mail is linked to another account", 409, "account_conflict")
        if user:
            email_owner = db.execute(
                "SELECT id FROM users WHERE lower(email)=? AND id<>?",
                (email, user["id"]),
            ).fetchone()
            if email_owner:
                raise ApiError("This e-mail is linked to another account", 409, "account_conflict")
            db.execute(
                "UPDATE users SET name=?,email=?,role=?,department=?,corex_user_id=? WHERE id=?",
                (name.strip(), email, role, department, subject, user["id"]),
            )
            user_id = user["id"]
        else:
            password_hash = generate_password_hash(secrets.token_urlsafe(48))
            cursor = db.execute(
                "INSERT INTO users (name,email,password_hash,role,department,corex_user_id) "
                "VALUES (?,?,?,?,?,?)",
                (name.strip(), email, password_hash, role, department, subject),
            )
            user_id = cursor.lastrowid
        db.execute(
            "INSERT INTO audit_logs (actor_id,action,details) VALUES (?,?,?)",
            (user_id, "sso_login", "COREX single sign-on"),
        )

    response = redirect(next_path or "/", code=303)
    set_auth_cookies(response, user_id, remember=True)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/auth/register")
def register():
    data = get_json()
    require_fields(data, "name", "email", "password")
    name = str(data["name"]).strip()
    if not name:
        raise ApiError("name cannot be empty", 422, "validation_error")
    email = str(data["email"]).strip().lower()
    if not EMAIL_RE.match(email):
        raise ApiError("Please enter a valid e-mail address", 422, "validation_error")
    if len(str(data["password"])) < 6:
        raise ApiError("Password must be at least 6 characters", 422, "validation_error")

    db = get_db()
    if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise ApiError("An account with this e-mail already exists", 409, "email_taken")

    cur = db.execute(
        "INSERT INTO users (name, email, password_hash, department, phone) VALUES (?,?,?,?,?)",
        (
            name,
            email,
            generate_password_hash(str(data["password"])),
            (data.get("department") or "").strip() or None,
            (data.get("phone") or "").strip() or None,
        ),
    )
    user = dict(db.execute(f"SELECT {PUBLIC_COLS} FROM users WHERE id=?", (cur.lastrowid,)).fetchone())
    return _session_response(user, status=201)


@bp.post("/auth/login")
def login():
    data = get_json()
    require_fields(data, "email", "password")
    email = str(data["email"]).strip().lower()
    password = str(data["password"])
    db = get_db()
    throttle_key = hashlib.sha256(
        f"{email}|{request.remote_addr or ''}".encode("utf-8")
    ).hexdigest()
    throttle = db.execute(
        "SELECT locked_until FROM auth_throttles WHERE throttle_key=?", (throttle_key,)
    ).fetchone()
    if throttle and throttle["locked_until"]:
        still_locked = db.execute(
            "SELECT datetime(?) > datetime('now')", (throttle["locked_until"],)
        ).fetchone()[0]
        if still_locked:
            raise ApiError("Too many failed sign-in attempts. Try again later.", 429, "account_locked")
    row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if row and row["locked_until"]:
        still_locked = db.execute("SELECT datetime(?) > datetime('now')", (row["locked_until"],)).fetchone()[0]
        if still_locked:
            raise ApiError("Too many failed sign-in attempts. Try again later.", 429, "account_locked")
    valid = row is not None and bool(row["is_active"]) and check_password_hash(row["password_hash"], password)
    if valid and row["role"] == "maintenance":
        raise ApiError("Maintenance accounts cannot access Hall Booking", 403, "forbidden")
    if not valid:
        prior = db.execute(
            "SELECT attempts FROM auth_throttles WHERE throttle_key=?", (throttle_key,)
        ).fetchone()
        attempts = (prior["attempts"] if prior else 0) + 1
        lock_until = None
        if attempts >= current_app.config["LOGIN_MAX_ATTEMPTS"]:
            lock_until = (
                datetime.now(timezone.utc)
                + timedelta(minutes=current_app.config["LOGIN_LOCKOUT_MINUTES"])
            ).strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            "INSERT INTO auth_throttles (throttle_key,attempts,locked_until) VALUES (?,?,?) "
            "ON CONFLICT(throttle_key) DO UPDATE SET attempts=excluded.attempts,"
            "locked_until=excluded.locked_until,updated_at=datetime('now')",
            (throttle_key, attempts, lock_until),
        )
        if row:
            attempts = row["failed_login_attempts"] + 1
            lock_until = None
            if attempts >= current_app.config["LOGIN_MAX_ATTEMPTS"]:
                lock_until = (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=current_app.config["LOGIN_LOCKOUT_MINUTES"])
                ).strftime("%Y-%m-%d %H:%M:%S")
                attempts = 0
            db.execute(
                "UPDATE users SET failed_login_attempts=?,locked_until=? WHERE id=?",
                (attempts, lock_until, row["id"]),
            )
            db.execute(
                "INSERT INTO audit_logs (actor_id,action,details) VALUES (?,?,?)",
                (row["id"], "login_failed", request.remote_addr or ""),
            )
        raise ApiError("Incorrect email/ID or password", 401, "invalid_credentials")

    db.execute("DELETE FROM auth_throttles WHERE throttle_key=?", (throttle_key,))
    db.execute(
        "UPDATE users SET failed_login_attempts=0,locked_until=NULL WHERE id=?", (row["id"],)
    )
    db.execute(
        "INSERT INTO audit_logs (actor_id,action,details) VALUES (?,?,?)",
        (row["id"], "login_succeeded", request.remote_addr or ""),
    )
    user = {k: row[k] for k in ("id", "name", "email", "role", "department", "phone", "created_at")}
    user["force_password_change"] = bool(row["force_password_change"])
    return _session_response(user, remember=bool(data.get("remember_me", True)))


@bp.post("/auth/refresh")
def refresh_session():
    token = request.cookies.get("hall_refresh")
    if not token:
        raise ApiError("Session expired. Please sign in again.", 401, "token_expired")
    try:
        user_id = refresh_user_id(token)
    except (BadSignature, SignatureExpired):
        raise ApiError("Session expired. Please sign in again.", 401, "token_expired")
    user = get_db().execute(
        f"SELECT {PUBLIC_COLS} FROM users WHERE id=? AND is_active=1",
        (user_id,),
    ).fetchone()
    if user is None:
        raise ApiError("Session expired. Please sign in again.", 401, "token_expired")
    user = dict(user)
    response, status = _session_response(user)
    return response, status


@bp.post("/auth/logout")
def logout():
    response, status = ok({"message": "Signed out"})
    return clear_auth_cookies(response), status


@bp.post("/auth/forgot-password")
def forgot_password():
    data = get_json()
    require_fields(data, "email")
    email = str(data["email"]).strip().lower()
    row = get_db().execute(
        "SELECT id,email FROM users WHERE email=? AND is_active=1", (email,)
    ).fetchone()
    if row:
        raw_token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        expires = (
            datetime.now(timezone.utc)
            + timedelta(seconds=current_app.config["PASSWORD_RESET_MAX_AGE"])
        ).strftime("%Y-%m-%d %H:%M:%S")
        db = get_db()
        db.execute(
            "INSERT INTO password_reset_tokens (user_id,token_hash,expires_at) VALUES (?,?,?)",
            (row["id"], digest, expires),
        )
        url = f"{current_app.config['APP_BASE_URL'].rstrip('/')}/?reset_token={raw_token}"
        queue_email(db, row["email"], "Reset your Hall Booking password",
                    f"Use this one-time link within 30 minutes: {url}")
    return ok({"message": "If that account exists, password reset instructions have been sent."})


@bp.post("/auth/reset-password")
def reset_password():
    data = get_json()
    require_fields(data, "token", "new_password")
    password = str(data["new_password"])
    if len(password) < 8:
        raise ApiError("Password must be at least 8 characters", 422, "validation_error")
    digest = hashlib.sha256(str(data["token"]).encode("utf-8")).hexdigest()
    db = get_db()
    token = db.execute(
        "SELECT id,user_id FROM password_reset_tokens WHERE token_hash=? AND used_at IS NULL "
        "AND datetime(expires_at)>datetime('now')", (digest,),
    ).fetchone()
    if token is None:
        raise ApiError("Reset link is invalid or expired", 400, "invalid_reset_token")
    db.execute(
        "UPDATE users SET password_hash=?,force_password_change=0,failed_login_attempts=0,"
        "locked_until=NULL,token_version=token_version+1 "
        "WHERE id=?", (generate_password_hash(password), token["user_id"]),
    )
    db.execute("UPDATE password_reset_tokens SET used_at=datetime('now') WHERE id=?", (token["id"],))
    db.execute(
        "INSERT INTO audit_logs (actor_id,action,details) VALUES (?,?,?)",
        (token["user_id"], "password_reset", "Password reset completed"),
    )
    return ok({"message": "Password reset. You can now sign in."})


@bp.get("/auth/me")
@login_required
def me():
    return ok(g.user)


@bp.post("/auth/change-password")
@login_required
def change_password():
    data = get_json()
    require_fields(data, "current_password", "new_password")
    db = get_db()
    row = db.execute("SELECT password_hash FROM users WHERE id=?", (g.user["id"],)).fetchone()
    if not check_password_hash(row["password_hash"], str(data["current_password"])):
        raise ApiError("Current password is incorrect", 401, "invalid_credentials")
    if len(str(data["new_password"])) < 6:
        raise ApiError("Password must be at least 6 characters", 422, "validation_error")
    db.execute(
        "UPDATE users SET password_hash=?,force_password_change=0,failed_login_attempts=0,"
        "locked_until=NULL,token_version=token_version+1 WHERE id=?",
        (generate_password_hash(str(data["new_password"])), g.user["id"]),
    )
    db.execute(
        "INSERT INTO audit_logs (actor_id,action,details) VALUES (?,?,?)",
        (g.user["id"], "password_changed", "Password changed"),
    )
    user = dict(db.execute(
        f"SELECT {PUBLIC_COLS} FROM users WHERE id=?", (g.user["id"],)
    ).fetchone())
    return _session_response(user)


# ---------------- admin: user management ----------------
@bp.get("/users")
@admin_required
def list_users():
    page, per_page = pagination()
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    rows = db.execute(
        f"SELECT {PUBLIC_COLS} FROM users ORDER BY id LIMIT ? OFFSET ?",
        (per_page, (page - 1) * per_page),
    ).fetchall()
    return ok([dict(r) for r in rows], meta={"page": page, "per_page": per_page, "total": total})


@bp.post("/users")
@admin_required
def create_managed_user():
    data = get_json()
    require_fields(data, "name", "email", "temporary_password")
    name = str(data["name"]).strip()
    email = str(data["email"]).strip().lower()
    password = str(data["temporary_password"])
    role = data.get("role", "user")
    if not name or not EMAIL_RE.match(email):
        raise ApiError("Provide a valid name and e-mail address", 422, "validation_error")
    if len(password) < 8:
        raise ApiError("Temporary password must be at least 8 characters", 422, "validation_error")
    if role not in VALID_ROLES:
        raise ApiError("Invalid user role", 422, "validation_error")
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO users (name,email,password_hash,role,department,phone,force_password_change) "
            "VALUES (?,?,?,?,?,?,1)",
            (name, email, generate_password_hash(password), role,
             data.get("department"), data.get("phone")),
        )
    except IntegrityError:
        raise ApiError("An account with this e-mail already exists", 409, "email_taken")
    db.execute(
        "INSERT INTO audit_logs (actor_id,action,details) VALUES (?,?,?)",
        (g.user["id"], "user_created", f"Created account {email}"),
    )
    user = db.execute(
        f"SELECT {PUBLIC_COLS} FROM users WHERE id=?", (cur.lastrowid,)
    ).fetchone()
    return ok(dict(user), 201)


@bp.put("/users/<int:user_id>")
@admin_required
def update_user(user_id):
    data = get_json()
    db = get_db()
    current = db.execute(
        "SELECT id,role,department FROM users WHERE id=?", (user_id,)
    ).fetchone()
    if current is None:
        raise ApiError("User not found", 404, "not_found")
    sets, params = [], []
    if "role" in data:
        if data["role"] not in VALID_ROLES:
            raise ApiError("role must be 'user' or 'admin'", 422, "validation_error")
        sets.append("role=?")
        params.append(data["role"])
    if "is_active" in data:
        if user_id == g.user["id"] and not data["is_active"]:
            raise ApiError("You cannot disable your own account", 409, "conflict")
        sets.append("is_active=?")
        params.append(1 if data["is_active"] else 0)
    if "force_password_change" in data:
        sets.append("force_password_change=?")
        params.append(1 if data["force_password_change"] else 0)
    for field in ("name", "department", "phone"):
        if field in data:
            sets.append(f"{field}=?")
            params.append(data[field])
    if "role" in data and data["role"] != "student":
        sets.append("mentor_id=NULL")
    if "mentor_id" in data:
        student_role = data.get("role", current["role"]) == "student"
        mentor_id = data["mentor_id"]
        if not student_role:
            raise ApiError("Only students can be assigned a faculty mentor", 422, "validation_error")
        if mentor_id in (None, ""):
            sets.append("mentor_id=NULL")
        else:
            try:
                mentor_id = int(mentor_id)
            except (TypeError, ValueError):
                raise ApiError("mentor_id must identify an active faculty user", 422, "validation_error")
            mentor = db.execute(
                "SELECT role,department,is_active FROM users WHERE id=?", (mentor_id,)
            ).fetchone()
            if mentor is None or mentor["role"] != "faculty" or not mentor["is_active"]:
                raise ApiError("mentor_id must identify an active faculty user", 422, "validation_error")
            department = data.get("department", current["department"])
            if department and mentor["department"] and department != mentor["department"]:
                raise ApiError("The student and faculty mentor must be in the same department", 422, "validation_error")
            sets.append("mentor_id=?")
            params.append(mentor_id)
    if not sets:
        raise ApiError("Nothing to update", 422, "validation_error")
    db.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", (*params, user_id))
    return ok(dict(db.execute(f"SELECT {PUBLIC_COLS} FROM users WHERE id=?", (user_id,)).fetchone()))
