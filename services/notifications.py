from datetime import datetime, timezone
from database import notifications, to_oid


def create_notification(recipient_id, title, message, module, reference_id=None, target_url=None):
    result = notifications.insert_one({
        "recipient_id": to_oid(recipient_id),
        "title": title,
        "message": message,
        "module": module,
        "reference_id": to_oid(reference_id) if reference_id else None,
        "target_url": target_url,
        "is_read": False,
        "created_at": datetime.now(timezone.utc),
    })
    return result.inserted_id


def unread_count(user_id):
    return notifications.count_documents({"recipient_id": user_id, "is_read": False})