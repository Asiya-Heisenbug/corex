from datetime import datetime, timezone
from database import audit_logs, to_oid

def log_action(
    actor_id,
    action,
    module,
    target_collection,
    target_id=None,
    details=None
):
    result = audit_logs.insert_one({
        "actor_id": to_oid(actor_id),
        "action": action,
        "module": module,
        "target_collection": target_collection,
        "target_id": to_oid(target_id) if target_id else None,
        "details": details or {},
        "created_at": datetime.now(timezone.utc),
    })
    return result.inserted_id