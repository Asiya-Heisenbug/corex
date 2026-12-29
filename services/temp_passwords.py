import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, session
from database import temp_passwords

TTL = timedelta(minutes=10)
SESSION_KEY = "temp_token"


def _now():
    return datetime.now(timezone.utc)


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _cipher():
    secret = current_app.config.get("SECRET_KEY")
    if not secret:
        raise RuntimeError("SECRET_KEY must be configured to encrypt temporary passwords.")
    key = base64.urlsafe_b64encode(
        hashlib.sha256(("corex-temp-password:" + str(secret)).encode()).digest()
    )
    return Fernet(key)


def store_temp_password(
    user_id,
    email,
    password,
    issuer,
    target_role=None,
    target_department_id=None,
    mongo_session=None,
):
    token = secrets.token_urlsafe(32)
    now = _now()
    record = {
        "token_hash": _digest(token),
        "user_id": user_id,
        "email": email,
        "password_ciphertext": _cipher().encrypt(password.encode()).decode("ascii"),
        "issued_by": issuer["_id"],
        "issuer_role": issuer.get("role"),
        "issuer_department_id": issuer.get("department_id"),
        "target_role": target_role,
        "target_department_id": target_department_id,
        "created_at": now,
        "expires_at": now + TTL,
    }
    if mongo_session is None:
        temp_passwords.insert_one(record)
    else:
        temp_passwords.insert_one(record, session=mongo_session)
    session[SESSION_KEY] = token


def take_temp_password(requester):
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
    if doc.get("issued_by") != requester.get("_id"):
        return None
    if requester.get("role") == "hod":
        if (
            doc.get("issuer_role") != "hod"
            or doc.get("target_role") != "faculty_staff"
            or doc.get("issuer_department_id") != requester.get("department_id")
            or doc.get("target_department_id") != requester.get("department_id")
        ):
            return None
    elif requester.get("role") != "super_admin":
        return None
    ciphertext = doc.get("password_ciphertext")
    if not ciphertext:
        return None
    try:
        password = _cipher().decrypt(ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("Temporary password could not be decrypted; reset it again.") from exc
    return {"email": doc["email"], "password": password}