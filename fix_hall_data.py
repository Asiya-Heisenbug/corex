import json
from database import db

halls = db["hall_halls"]


def to_list(value):
    if isinstance(value, list):
        return value
    if value in (None, ""):
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


fixed = 0
for hall in halls.find({}):
    updates = {}
    for field in ("facilities", "photos"):
        if isinstance(hall.get(field), str):
            updates[field] = to_list(hall.get(field))
    if updates:
        halls.update_one({"_id": hall["_id"]}, {"$set": updates})
        fixed += 1

print("halls fixed:", fixed)