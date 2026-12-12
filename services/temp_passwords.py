import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from flask import session
from database import temp_passwords

TTL = timedelta(minutes=10)
SESSION_KEY = "temp_token"


def _now():
    return datetime.now(timezone.utc)


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def store_temp_password(user_id, email, password):
    token = secrets.token_urlsafe(32)
    now = _now()
    temp_passwords.insert_one({
        "token_hash": _digest(token),
        "user_id": user_id,
        "email": email,
        "password": password,
        "created_at": now,
        "expires_at": now + TTL,
    })
    session[SESSION_KEY] = token


def take_temp_password():
    token = session.pop(SESSION_KEY, None)
    if not token:
        return None
    doc = temp_passwords.find_one_and_delete({"token_hash": _digest(token)})
    if not doc:
        return None
    expires = doc["expires_at"]
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires < _now():
        return None
    return {"email": doc["email"], "password": doc["password"]}