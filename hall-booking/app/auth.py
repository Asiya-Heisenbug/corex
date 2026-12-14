from functools import wraps
import secrets
import hmac

from flask import current_app, g, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .db import get_db
from .utils import ApiError

SALT = "hall-booking-auth"


def _serializer(salt=SALT):
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=salt)


def make_token(user_id):
    row = get_db().execute("SELECT token_version FROM users WHERE id=?", (user_id,)).fetchone()
    return _serializer().dumps({"uid": user_id, "v": row["token_version"] if row else 0})


def make_refresh_token(user_id):
    row = get_db().execute("SELECT token_version FROM users WHERE id=?", (user_id,)).fetchone()
    return _serializer("hall-booking-refresh").dumps({
        "uid": user_id, "typ": "refresh", "v": row["token_version"] if row else 0
    })


def set_auth_cookies(response, user_id, remember=True):
    cfg = current_app.config
    if cfg.get("TESTING"):
        return response
    csrf = secrets.token_urlsafe(32)
    response.delete_cookie("hall_csrf", path="/api")
    access_cookie = {
        "secure": cfg["AUTH_COOKIE_SECURE"],
        "httponly": True,
        "samesite": cfg["AUTH_COOKIE_SAMESITE"],
        "path": "/",
    }
    response.set_cookie(
        "hall_access", make_token(user_id),
        max_age=cfg["ACCESS_TOKEN_MAX_AGE"], **access_cookie
    )
    response.set_cookie(
        "hall_refresh", make_refresh_token(user_id),
        max_age=cfg["REFRESH_TOKEN_MAX_AGE"] if remember else cfg["ACCESS_TOKEN_MAX_AGE"],
        secure=cfg["AUTH_COOKIE_SECURE"],
        httponly=True,
        samesite=cfg["AUTH_COOKIE_SAMESITE"],
        path="/api",
    )
    response.set_cookie(
        "hall_csrf", csrf, max_age=cfg["REFRESH_TOKEN_MAX_AGE"] if remember else cfg["ACCESS_TOKEN_MAX_AGE"],
        secure=cfg["AUTH_COOKIE_SECURE"], httponly=False,
        samesite=cfg["AUTH_COOKIE_SAMESITE"], path="/"
    )
    return response


def clear_auth_cookies(response):
    response.delete_cookie("hall_access", path="/")
    response.delete_cookie("hall_access", path="/api")
    response.delete_cookie("hall_refresh", path="/api")
    response.delete_cookie("hall_csrf", path="/api")
    response.delete_cookie("hall_csrf", path="/")
    return response


def refresh_user_id(token):
    data = _serializer("hall-booking-refresh").loads(
        token, max_age=current_app.config["REFRESH_TOKEN_MAX_AGE"]
    )
    if data.get("typ") != "refresh":
        raise BadSignature("Not a refresh token")
    row = get_db().execute("SELECT token_version FROM users WHERE id=?", (data.get("uid"),)).fetchone()
    if row is None or row["token_version"] != data.get("v", 0):
        raise BadSignature("Refresh token has been revoked")
    return data["uid"]


def csrf_valid():
    cookie = request.cookies.get("hall_csrf", "")
    header = request.headers.get("X-CSRF-Token", "")
    return bool(cookie and header and hmac.compare_digest(cookie, header))


def _user_from_request(strict):
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
    else:
        token = request.cookies.get("hall_access", "")
    if not token:
        if strict:
            raise ApiError("Authentication required", 401, "unauthorized")
        return None
    try:
        data = _serializer().loads(token, max_age=current_app.config["ACCESS_TOKEN_MAX_AGE"])
    except SignatureExpired:
        if strict:
            raise ApiError("Session expired, please log in again", 401, "token_expired")
        return None
    except (BadSignature, KeyError, TypeError):
        if strict:
            raise ApiError("Invalid authentication token", 401, "invalid_token")
        return None
    row = get_db().execute(
        "SELECT id, name, email, role, department, phone, is_active, created_at, "
        "force_password_change,token_version FROM users WHERE id = ?",
        (data.get("uid"),),
    ).fetchone()
    if row is None or not row["is_active"] or row["token_version"] != data.get("v", 0):
        if strict:
            raise ApiError("Account not found or disabled", 401, "unauthorized")
        return None
    user = dict(row)
    user.pop("token_version", None)
    return user


def optional_user():
    """Returns the logged-in user dict, or None. Never raises."""
    g.user = _user_from_request(strict=False)
    return g.user


def _enforce_password_change():
    if g.user.get("force_password_change") and request.path != "/api/auth/change-password":
        raise ApiError("You must change your password before continuing", 403, "password_change_required")


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        g.user = _user_from_request(strict=True)
        if g.user["role"] == "maintenance":
            raise ApiError("Maintenance accounts cannot access Hall Booking", 403, "forbidden")
        _enforce_password_change()
        return fn(*args, **kwargs)

    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        g.user = _user_from_request(strict=True)
        _enforce_password_change()
        if g.user["role"] not in ("admin", "campus_admin", "super_admin"):
            raise ApiError("Administrator access required", 403, "forbidden")
        return fn(*args, **kwargs)

    return wrapper


def super_admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        g.user = _user_from_request(strict=True)
        _enforce_password_change()
        if g.user["role"] != "super_admin":
            raise ApiError("Super Admin access required", 403, "forbidden")
        return fn(*args, **kwargs)

    return wrapper


def hod_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        g.user = _user_from_request(strict=True)
        _enforce_password_change()
        if g.user["role"] not in ("hod", "campus_admin", "super_admin", "admin"):
            raise ApiError("HOD or administrator access required", 403, "forbidden")
        return fn(*args, **kwargs)
    return wrapper
