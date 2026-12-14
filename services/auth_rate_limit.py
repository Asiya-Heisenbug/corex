import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from database import api_auth_ip_limits

IP_LIMIT = 30
IP_WINDOW = timedelta(minutes=15)


def is_ip_rate_limited(remote_addr, secret):
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise RuntimeError("REFRESH_HASH_SECRET must contain at least 32 bytes.")
    now = datetime.now(timezone.utc)
    window_seconds = int(IP_WINDOW.total_seconds())
    bucket = int(now.timestamp()) // window_seconds
    address = remote_addr or "unknown"
    message = f"{address}:{bucket}".encode("utf-8")
    key = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    expiry = datetime.fromtimestamp((bucket + 2) * window_seconds, timezone.utc)
    try:
        result = api_auth_ip_limits.find_one_and_update(
            {"_id": key},
            {
                "$inc": {"attempts": 1},
                "$setOnInsert": {"expiresAt": expiry},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        result = api_auth_ip_limits.find_one_and_update(
            {"_id": key},
            {"$inc": {"attempts": 1}},
            return_document=ReturnDocument.AFTER,
        )
    return int(result.get("attempts", 0)) > IP_LIMIT
