import re
import secrets
from urllib.parse import urljoin, urlsplit

from flask import current_app, make_response, render_template
from itsdangerous import URLSafeTimedSerializer


SSO_SALT = "corex-hall-booking-sso-v1"
SSO_TOKEN_MAX_AGE = 60
HALL_BOOKING_ROLE_MAP = {
    "super_admin": "super_admin",
    "campus_admin": "campus_admin",
    "hod": "hod",
    "faculty_staff": "faculty",
    "student": "student",
    "security": "security",
    "event_coordinator": "event_coordinator",
}
HOST_PATTERN = re.compile(r"^(?:[A-Za-z0-9.-]+|[0-9A-Fa-f:]+)$")


def hall_booking_origin():
    base_url = (current_app.config.get("HALL_BOOKING_URL") or "").strip().rstrip("/")
    parsed = urlsplit(base_url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("HALL_BOOKING_URL must be a valid HTTP(S) URL.") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or not HOST_PATTERN.fullmatch(parsed.hostname)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or any(character.isspace() for character in base_url)
        or "\\" in base_url
        or (
            current_app.config.get("ENVIRONMENT") == "production"
            and parsed.scheme != "https"
        )
    ):
        raise ValueError("HALL_BOOKING_URL must be a valid HTTP(S) URL.")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"{parsed.scheme}://{host}" + (f":{port}" if port is not None else "")


def hall_booking_action_url():
    hall_booking_origin()
    base_url = (current_app.config.get("HALL_BOOKING_URL") or "").strip().rstrip("/")
    secret = current_app.config.get("COREX_SSO_SECRET")
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise ValueError("COREX_SSO_SECRET must contain at least 32 bytes.")
    return urljoin(base_url + "/", "api/auth/sso")


def hall_booking_handoff(user, next_path=None, *, template_name="modules/hall_booking.html"):
    action_url = hall_booking_action_url()
    role = HALL_BOOKING_ROLE_MAP.get(user.get("role"))
    if role is None:
        raise ValueError("This account cannot access Hall Booking.")
    if next_path not in (None, "/admin/halls", "/admin/halls#add") or (
        next_path in ("/admin/halls", "/admin/halls#add") and user.get("role") != "super_admin"
    ):
        raise ValueError("This account cannot access the requested Hall Booking page.")

    department = user.get("department")
    department_id = user.get("department_id") or user.get("departmentId")
    if department is None and department_id:
        from database import departments

        department_row = departments.find_one(
            {"_id": department_id},
            {"code": 1, "name": 1},
        )
        if department_row:
            department = department_row.get("code") or department_row.get("name")

    secret = current_app.config["COREX_SSO_SECRET"]
    claims = {
        "iss": "corex",
        "aud": "hall-booking",
        "sub": str(user["_id"]),
        "email": user["email"].strip().lower(),
        "name": (user.get("name") or user["email"]).strip(),
        "role": role,
        "department": department,
        "nonce": secrets.token_urlsafe(24),
    }
    if next_path:
        claims["next"] = next_path
    token = URLSafeTimedSerializer(secret, salt=SSO_SALT).dumps(claims)
    response = make_response(render_template(
        template_name,
        action_url=action_url,
        token=token,
    ))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
