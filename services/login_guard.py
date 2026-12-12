from datetime import datetime, timedelta, timezone
from database import login_attempts

EMAIL_LIMIT = 5
IP_LIMIT = 20
WINDOW = timedelta(minutes=15)
LOCK = timedelta(minutes=15)


def _now():
    return datetime.now(timezone.utc)


def _aware(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _locked_doc(key, now):
    doc = login_attempts.find_one({"_id": key})
    return bool(doc and doc.get("locked_until") and _aware(doc["locked_until"]) > now)


def is_locked(email, ip):
    now = _now()
    return _locked_doc(f"email:{email}", now) or _locked_doc(f"ip:{ip}", now)


def _bump(key, limit, now):
    doc = login_attempts.find_one({"_id": key})
    fresh = (
        doc is None
        or _aware(doc["window_start"]) < now - WINDOW
        or (doc.get("locked_until") and _aware(doc["locked_until"]) <= now)
    )
    if fresh:
        count, window_start = 1, now
    else:
        count, window_start = doc["count"] + 1, doc["window_start"]

    locked_until = now + LOCK if count >= limit else None
    login_attempts.replace_one(
        {"_id": key},
        {
            "_id": key,
            "count": count,
            "window_start": window_start,
            "locked_until": locked_until,
            "expires_at": now + WINDOW + LOCK,
        },
        upsert=True,
    )


def record_failure(email, ip):
    now = _now()
    _bump(f"email:{email}", EMAIL_LIMIT, now)
    _bump(f"ip:{ip}", IP_LIMIT, now)


def clear_failures(email):
    login_attempts.delete_one({"_id": f"email:{email}"})