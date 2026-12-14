import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

import jwt

from services.auth_security import current_token_version

ACCESS_TOKEN_LIFETIME = timedelta(minutes=15)
JWT_ISSUER = "corex"
JWT_AUDIENCE = "corex-api"


def issue_access_token(user, session_id, secret, scope="access", lifetime=ACCESS_TOKEN_LIFETIME):
    now = datetime.now(timezone.utc)
    department_id = user.get("department_id") or user.get("departmentId")
    role = user.get("role")
    roles = user.get("roles")
    if not isinstance(roles, list):
        roles = [role] if role else []
    claims = {
        "sub": str(user["_id"]),
        "role": role,
        "roles": roles,
        "department": str(department_id) if department_id else None,
        "ver": current_token_version(user),
        "sid": str(session_id),
        "scope": scope,
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "iat": now,
        "exp": now + lifetime,
        "jti": secrets.token_urlsafe(16),
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def decode_access_token(token, secret):
    return jwt.decode(
        token,
        secret,
        algorithms=["HS256"],
        audience=JWT_AUDIENCE,
        issuer=JWT_ISSUER,
        options={"require": ["sub", "role", "roles", "ver", "sid", "scope", "iat", "exp", "jti"]},
    )


def hash_refresh_token(token, secret):
    return hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def new_refresh_token():
    return secrets.token_urlsafe(48)


def refresh_lifetime(role):
    if role in {"student", "faculty_staff"}:
        return timedelta(days=7)
    return timedelta(hours=12)


def secrets_are_configured(access_secret, refresh_secret):
    return (
        isinstance(access_secret, str)
        and len(access_secret.encode("utf-8")) >= 32
        and isinstance(refresh_secret, str)
        and len(refresh_secret.encode("utf-8")) >= 32
    )
