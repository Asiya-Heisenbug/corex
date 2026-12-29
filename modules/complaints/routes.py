import json
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bson import ObjectId
from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, send_file, url_for
from pymongo.errors import DuplicateKeyError
from werkzeug.utils import secure_filename

from database import (
    campus_settings,
    classrooms,
    complaint_categories,
    complaint_photos,
    complaint_updates,
    complaints,
    departments,
    notifications as notifications_collection,
    to_oid,
    users,
)
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN,
    EVENT_COORDINATOR,
    FACULTY_STAFF,
    HOD,
    MAINTENANCE,
    SECURITY,
    STUDENT,
    SUPER_ADMIN,
    roles_required,
)

complaints_bp = Blueprint("complaints", __name__, url_prefix="/complaints")

MANAGERS = (SUPER_ADMIN, CAMPUS_ADMIN)
ASSIGNERS = MANAGERS + (HOD,)
ALL_ROLES = MANAGERS + (HOD, FACULTY_STAFF, SECURITY, MAINTENANCE, STUDENT, EVENT_COORDINATOR)
PRIORITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
DEFAULT_CATEGORIES = ("Electrical", "Plumbing", "IT & Network", "Furniture", "Civil & Facilities", "Cleaning", "Safety", "Other")
DEFAULT_SLA_HOURS = {"CRITICAL": 4, "HIGH": 24, "MEDIUM": 72, "LOW": 168}
ACTIVE_STATUSES = ("OPEN", "ASSIGNED", "IN_PROGRESS", "ON_HOLD")
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PHOTOS = 5
UPLOAD_ROOT = Path(__file__).resolve().parents[2] / "uploads" / "complaints"
IMAGE_TYPES = {
    ".jpg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda data: data.startswith(b"\xff\xd8\xff")),
    ".png": ("image/png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n")),
    ".webp": ("image/webp", lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
}
FINAL_STATUSES = {"RESOLVED", "CLOSED", "WITHDRAWN"}
DIRECTORY_STATUSES = ACTIVE_STATUSES + ("RESOLVED", "CLOSED", "REJECTED", "WITHDRAWN")
REPORTER_RESPONSE_WINDOW = timedelta(days=3)
KANBAN_STATUSES = (
    ("OPEN", "Open / New"),
    ("ASSIGNED", "Assigned"),
    ("IN_PROGRESS", "In Progress"),
    ("ON_HOLD", "On Hold"),
    ("RESOLVED", "Resolved"),
    ("CLOSED", "Closed"),
    ("REJECTED", "Rejected"),
)


class ComplaintValidationError(ValueError):
    pass


class WorkflowConflict(Exception):
    pass


def _utcnow():
    return datetime.now(timezone.utc)


def _as_oid_or_400(value):
    try:
        result = to_oid(value)
    except ValueError:
        abort(400)
    if result is None:
        abort(400)
    return result


def _slugify(value):
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _sla_hours():
    setting = campus_settings.find_one({"key": "complaint_sla_hours"}, {"value": 1})
    configured = (setting or {}).get("value") or {}
    values = {}
    for priority, default in DEFAULT_SLA_HOURS.items():
        value = configured.get(priority, default)
        if type(value) is not int or not 1 <= value <= 8760:
            raise RuntimeError(f"Invalid configured SLA for {priority}.")
        values[priority] = value
    return values


def _sla_target():
    setting = campus_settings.find_one({"key": "complaint_sla_target_percentage"}, {"value": 1})
    target = (setting or {}).get("value", 90)
    if type(target) is not int or not 1 <= target <= 100:
        raise RuntimeError("Invalid configured complaint SLA target.")
    return target


def _ensure_categories():
    now = _utcnow()
    for name in DEFAULT_CATEGORIES:
        slug = _slugify(name)
        complaint_categories.update_one(
            {"name": name},
            {"$setOnInsert": {
                "name": name,
                "slug": slug,
                "maintenance_user_id": None,
                "is_active": True,
                "created_at": now,
            }},
            upsert=True,
        )
    return list(
        complaint_categories.find({"is_active": {"$ne": False}}).sort("name", 1)
    )


def _parse_location(form):
    building = form.get("building", "").strip()[:100]
    floor = form.get("floor", "").strip()[:40]
    room = form.get("room", "").strip()[:80]
    asset = form.get("asset", "").strip()[:120]
    label = form.get("location_label", "").strip()
    if not label:
        label = ", ".join(part for part in (
            building,
            f"Floor {floor}" if floor else "",
            f"Room {room}" if room else "",
        ) if part)
    if not label or len(label) > 200:
        raise ComplaintValidationError("Enter the building, floor or room where the issue is.")

    raw_lat = form.get("latitude", "").strip()
    raw_lng = form.get("longitude", "").strip()
    if bool(raw_lat) != bool(raw_lng):
        raise ComplaintValidationError("Location coordinates must include both latitude and longitude.")

    lat = lng = None
    if raw_lat:
        try:
            lat, lng = float(raw_lat), float(raw_lng)
        except ValueError:
            raise ComplaintValidationError("Location coordinates are invalid.")
        if not math.isfinite(lat) or not math.isfinite(lng) or not -90 <= lat <= 90 or not -180 <= lng <= 180:
            raise ComplaintValidationError("Location coordinates are outside the valid range.")
    return {
        "label": label,
        "building": building or None,
        "floor": floor or None,
        "room": room or None,
        "asset": asset or None,
        "latitude": lat,
        "longitude": lng,
    }


def _location_details(complaint):
    details = complaint.get("location_details")
    if isinstance(details, dict):
        return details
    location = complaint.get("location")
    return location if isinstance(location, dict) else {}


def _location_label(complaint):
    details = _location_details(complaint)
    if details.get("label"):
        return details["label"]
    location = complaint.get("location")
    if isinstance(location, str) and location:
        return location
    parts = [
        details.get("building"),
        f"Floor {details['floor']}" if details.get("floor") else None,
        f"Room {details['room']}" if details.get("room") else None,
    ]
    return ", ".join(part for part in parts if part) or "Location not provided"


def _location_field_filter(field, value):
    pattern = {"$regex": re.escape(value), "$options": "i"}
    return {"$or": [
        {f"location_details.{field}": pattern},
        {f"location.{field}": pattern},
        {"location": pattern},
    ]}


def _work_transition(action, status):
    if action == "claim" and status == "OPEN":
        return "IN_PROGRESS", "WORK_STARTED"
    if action == "start" and status == "ASSIGNED":
        return "IN_PROGRESS", "WORK_STARTED"
    if action == "note" and status in ("ASSIGNED", "IN_PROGRESS", "ON_HOLD"):
        return status, "PROGRESS"
    if action == "hold" and status in ("ASSIGNED", "IN_PROGRESS"):
        return "ON_HOLD", "WORK_ON_HOLD"
    if action == "resume" and status == "ON_HOLD":
        return "IN_PROGRESS", "WORK_RESUMED"
    if action == "resolve" and status == "IN_PROGRESS":
        return "RESOLVED", "RESOLVED"
    raise ComplaintValidationError("That maintenance action is not valid for the complaint's current status.")


def _feedback_transition(action, status):
    if action == "close" and status == "RESOLVED":
        return "CLOSED", "CLOSED"
    if action == "reopen" and status in ("RESOLVED", "CLOSED"):
        return "OPEN", "REOPENED"
    raise ComplaintValidationError("You can close a resolved complaint or reopen a resolved/closed complaint.")


def _save_photos(complaint_id, actor_id, uploads, stage, required=False, max_count=MAX_PHOTOS):
    files = [upload for upload in uploads if upload and upload.filename]
    if required and not files:
        raise ComplaintValidationError("Attach a photo before continuing.")
    if len(files) > max_count:
        raise ComplaintValidationError(f"You can attach at most {max_count} photos at once.")

    prepared = []
    for upload in files:
        original_name = secure_filename(Path(upload.filename).name)
        extension = Path(original_name).suffix.lower()
        image_type = IMAGE_TYPES.get(extension)
        if not image_type:
            raise ComplaintValidationError("Photos must be JPG, PNG or WebP images.")
        data = upload.stream.read(MAX_PHOTO_BYTES + 1)
        if not data or len(data) > MAX_PHOTO_BYTES:
            raise ComplaintValidationError("Each photo must be between 1 byte and 5 MB.")
        mime_type, signature_check = image_type
        if not signature_check(data):
            raise ComplaintValidationError("The uploaded file does not match its image type.")
        prepared.append((data, extension, original_name, mime_type))

    records = []
    paths = []
    try:
        for data, extension, original_name, mime_type in prepared:
            relative_path = Path(str(complaint_id)) / f"{uuid.uuid4().hex}{extension}"
            absolute_path = UPLOAD_ROOT / relative_path
            absolute_path.parent.mkdir(parents=True, exist_ok=True)
            absolute_path.write_bytes(data)
            paths.append(absolute_path)
            records.append({
                "_id": ObjectId(),
                "complaint_id": complaint_id,
                "uploaded_by": actor_id,
                "stage": stage,
                "file_path": relative_path.as_posix(),
                "original_name": original_name,
                "mime_type": mime_type,
                "size_bytes": len(data),
                "created_at": _utcnow(),
            })
    except OSError:
        _remove_files(paths)
        raise
    return records, paths


def _remove_files(paths):
    for path in paths:
        path.unlink(missing_ok=True)


def _remove_photo_records(records, paths):
    if records:
        complaint_photos.delete_many({"_id": {"$in": [record["_id"] for record in records]}})
    _remove_files(paths)


def _assigned_to(complaint):
    return complaint.get("assigned_to") or complaint.get("assignee_id") or complaint.get("assignedTo")


def _unassigned_query():
    return {
        "assigned_to": None,
        "assignee_id": None,
        "assignedTo": None,
    }


def _visible_query(user):
    if user["role"] in MANAGERS:
        return {}
    if user["role"] == MAINTENANCE:
        return {"$or": [
            {"assigned_to": user["_id"]},
            {"assignee_id": user["_id"]},
            {"assignedTo": user["_id"]},
            {"$and": [{"status": "OPEN"}, _unassigned_query()]},
        ]}
    if user["role"] == HOD:
        department_id = user.get("department_id")
        return {"department_id": department_id} if department_id else {"_id": None}
    return {"reporter_id": user["_id"]}


def _can_view(user, complaint):
    if user["role"] in MANAGERS:
        return True
    if user["role"] == MAINTENANCE:
        assigned_to = _assigned_to(complaint)
        return (
            assigned_to is not None and str(assigned_to) == str(user["_id"])
        ) or (complaint.get("status") == "OPEN" and assigned_to is None)
    if user["role"] == HOD:
        department_id = user.get("department_id")
        return bool(department_id) and complaint.get("department_id") == department_id
    return complaint.get("reporter_id") == user["_id"]


def _can_assign(user, complaint):
    if user["role"] in MANAGERS:
        return True
    return (
        user["role"] == HOD
        and user.get("department_id") is not None
        and complaint.get("department_id") == user.get("department_id")
    )


def _and_query(*clauses):
    present = [clause for clause in clauses if clause]
    if not present:
        return {}
    if len(present) == 1:
        return present[0]
    return {"$and": present}


def _directory_query(user, args):
    scope = _visible_query(user)
    filters = []

    search = args.get("q", "").strip()[:120]
    if search:
        candidate_id = search[4:] if search.upper().startswith("CMP-") else search
        if re.fullmatch(r"[a-f0-9]{24}", candidate_id, re.IGNORECASE):
            filters.append({"_id": ObjectId(candidate_id)})
        elif search.upper().startswith("CMP-"):
            filters.append({"complaint_no": {"$regex": f"^{re.escape(search)}$", "$options": "i"}})
        else:
            matched_reporter_ids = [
                person["_id"] for person in users.find(
                    {"name": {"$regex": re.escape(search)[:100], "$options": "i"}},
                    {"_id": 1},
                ).limit(100)
            ]
            filters.append({"$or": [
                {"$text": {"$search": search}},
                {"location": {"$regex": re.escape(search), "$options": "i"}},
                {"reporter_id": {"$in": matched_reporter_ids}},
            ]})

    category_id = args.get("category_id", "").strip()
    if category_id:
        filters.append({"category_id": _as_oid_or_400(category_id)})
    for argument, field in (
        ("building", "building"),
        ("floor", "floor"),
        ("room", "room"),
        ("subcategory", "subcategory"),
        ("asset", "asset"),
    ):
        value = args.get(argument, "").strip()[:100]
        if value:
            if field == "subcategory":
                filters.append({field: {"$regex": re.escape(value), "$options": "i"}})
            else:
                filters.append(_location_field_filter(field, value))

    priority = args.get("priority", "").strip().upper()
    if priority:
        if priority not in PRIORITIES:
            raise ComplaintValidationError("Choose a valid priority.")
        filters.append({"priority": priority})

    status = args.get("status", "").strip().upper()
    if status:
        if user["role"] == MAINTENANCE and status == "FINISHED":
            filters.append({"status": {"$in": ["RESOLVED", "CLOSED"]}})
        elif user["role"] == MAINTENANCE and status == "IN_PROGRESS":
            filters.append({"status": {"$in": ["IN_PROGRESS", "ON_HOLD"]}})
        elif status not in DIRECTORY_STATUSES:
            raise ComplaintValidationError("Choose a valid complaint status.")
        else:
            filters.append({"status": status})
    if args.get("unassigned") == "1" and user["role"] in ASSIGNERS:
        filters.append({"status": "OPEN"})
        filters.append(_unassigned_query())

    date_from = args.get("date_from", "").strip()
    date_to = args.get("date_to", "").strip()
    date_filter = {}
    try:
        if date_from:
            date_filter["$gte"] = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if date_to:
            date_filter["$lt"] = (
                datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            ).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ComplaintValidationError("Enter valid dates.")
    if date_from and date_to and date_from > date_to:
        raise ComplaintValidationError("The start date must be on or before the end date.")
    if date_filter:
        filters.append({"created_at": date_filter})

    updated_from = args.get("updated_from", "").strip()
    updated_to = args.get("updated_to", "").strip()
    updated_filter = {}
    try:
        if updated_from:
            updated_filter["$gte"] = datetime.strptime(updated_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if updated_to:
            updated_filter["$lt"] = (datetime.strptime(updated_to, "%Y-%m-%d") + timedelta(days=1)).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ComplaintValidationError("Enter valid updated dates.")
    if updated_filter:
        filters.append({"updated_at": updated_filter})

    due_from = args.get("due_from", "").strip()
    due_to = args.get("due_to", "").strip()
    due_filter = {}
    try:
        if due_from:
            due_filter["$gte"] = datetime.strptime(due_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if due_to:
            due_filter["$lt"] = (datetime.strptime(due_to, "%Y-%m-%d") + timedelta(days=1)).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ComplaintValidationError("Enter valid due dates.")
    if due_filter:
        filters.append({"due_at": due_filter})

    sla_status = args.get("sla_status", "").strip().lower()
    if sla_status:
        _now_val = _utcnow()
        if sla_status == "overdue":
            filters.append({"due_at": {"$lt": _now_val}, "status": {"$nin": list(FINAL_STATUSES) + ["REJECTED"]}})
        elif sla_status == "due_soon":
            filters.append({"due_at": {"$gte": _now_val, "$lt": _now_val + timedelta(hours=24)}, "status": {"$in": list(ACTIVE_STATUSES)}})
        elif sla_status == "within_sla":
            filters.append({"$or": [
                {"due_at": {"$gte": _now_val}},
                {"status": {"$in": list(FINAL_STATUSES)}},
            ]})
        elif sla_status == "resolved_within_sla":
            # Actual within-SLA check requires comparing resolved_at vs due_at (two date fields);
            # done in Python after fetch. Here we narrow to resolved/closed with a resolved_at field.
            filters.append({"status": {"$in": ["RESOLVED", "CLOSED"]}, "resolved_at": {"$exists": True}})
        else:
            raise ComplaintValidationError("Choose a valid SLA status filter.")

    # has_photos filter: requires a boolean field on complaints or a subquery against complaint_photos.
    # Skipped here — add a has_photos boolean field when saving photos to enable this filter efficiently.

    # has_comments filter: requires a subquery against complaint_updates.
    # Skipped here — add a has_comments boolean field on complaints to enable this filter efficiently.

    if args.get("reopened") == "1":
        filters.append({"status": {"$in": ["OPEN", "ASSIGNED", "IN_PROGRESS"]}, "reopened_at": {"$exists": True}})

    department_id = args.get("department_id", "").strip()
    if department_id and user["role"] in MANAGERS:
        filters.append({"department_id": _as_oid_or_400(department_id)})

    assigned_to = args.get("assigned_to", "").strip()
    if assigned_to and user["role"] in ASSIGNERS:
        if assigned_to.lower() == "unassigned":
            filters.append(_unassigned_query())
        else:
            assignee_id = _as_oid_or_400(assigned_to)
            filters.append({"$or": [
                {"assigned_to": assignee_id},
                {"assignee_id": assignee_id},
                {"assignedTo": assignee_id},
            ]})

    sort_options = {
        "newest": [("created_at", -1)],
        "oldest": [("created_at", 1)],
        "priority": [("priority_rank", 1), ("created_at", -1)],
        "updated": [("updated_at", -1)],
        "sla": [("due_at", 1), ("priority_rank", 1)],
    }
    sort_key = args.get("sort", "newest").strip()
    if sort_key not in sort_options:
        sort_key = "newest"
    return _and_query(scope, *filters), sort_options[sort_key], sort_key


def _directory_summary(complaint):
    return {
        "id": str(complaint["_id"]),
        "complaint_no": complaint.get("complaint_no", f"CMP-{complaint['_id']}"),
        "title": complaint.get("title") or complaint.get("description", "Complaint")[:100],
        "category": complaint.get("category") or "Uncategorized",
        "subcategory": complaint.get("subcategory"),
        "location": _location_label(complaint),
        "priority": complaint.get("priority", "MEDIUM"),
        "status": complaint.get("status", "OPEN"),
        "created_at": complaint.get("created_at").isoformat() if complaint.get("created_at") else None,
        "updated_at": complaint.get("updated_at").isoformat() if complaint.get("updated_at") else None,
    }


def _duplicate_matches(user, fields):
    category_id = fields.get("category_id")
    if isinstance(category_id, str) and category_id:
        category_id = _as_oid_or_400(category_id)
    location = fields.get("location") or {}
    building = str(location.get("building") or fields.get("building") or "").strip()
    floor = str(location.get("floor") or fields.get("floor") or "").strip()
    room = str(location.get("room") or fields.get("room") or "").strip()
    asset = str(location.get("asset") or fields.get("asset") or "").strip()
    subcategory = str(fields.get("subcategory") or "").strip().lower()
    title = str(fields.get("title") or "").lower()
    description = str(fields.get("description") or "").lower()
    words = {
        word for word in re.findall(r"[a-z0-9]{3,}", f"{title} {description}")
        if word not in {"the", "and", "for", "with", "not", "are", "was"}
    }

    anchors = []
    if category_id:
        anchors.append({"category_id": category_id})
    if building:
        anchors.append(_location_field_filter("building", building))
    if floor:
        anchors.append(_location_field_filter("floor", floor))
    if room:
        anchors.append(_location_field_filter("room", room))
    if asset:
        anchors.append(_location_field_filter("asset", asset))
    if not anchors:
        return [], False, False, []

    candidates = list(complaints.find(
        _and_query({"status": {"$in": list(ACTIVE_STATUSES)}},
                   {"$or": anchors}),
    ).sort("updated_at", -1).limit(200))
    matches = []
    restricted_match = False
    repeat_asset = False
    repeat_asset_departments = set()
    for candidate in candidates:
        candidate_location = _location_details(candidate)
        candidate_asset = str(candidate_location.get("asset") or "").strip()
        candidate_label = _location_label(candidate).lower()
        same_asset = bool(asset and candidate_asset.lower() == asset.lower())
        repeat_asset = repeat_asset or same_asset
        if same_asset and candidate.get("department_id") is not None:
            repeat_asset_departments.add(candidate["department_id"])
        candidate_text = f"{candidate.get('title', '')} {candidate.get('description', '')}".lower()
        candidate_words = set(re.findall(r"[a-z0-9]{3,}", candidate_text))
        shared_words = words & candidate_words
        score = 0
        if category_id and candidate.get("category_id") == category_id:
            score += 1
        if building and (
            str(candidate_location.get("building", "")).lower() == building.lower()
            or building.lower() in candidate_label
        ):
            score += 1
        if floor and (
            str(candidate_location.get("floor", "")).lower() == floor.lower()
            or f"floor {floor.lower()}" in candidate_label
        ):
            score += 1
        if room and (
            str(candidate_location.get("room", "")).lower() == room.lower()
            or f"room {room.lower()}" in candidate_label
        ):
            score += 2
        if same_asset:
            score += 4
        if subcategory and str(candidate.get("subcategory", "")).strip().lower() == subcategory:
            score += 1
        if len(shared_words) >= 2:
            score += 2
        elif shared_words:
            score += 1
        if score < 3:
            continue
        if _can_view(user, candidate):
            matches.append((score, candidate))
        else:
            restricted_match = True
    def match_sort_key(item):
        updated_at = item[1].get("updated_at")
        if not isinstance(updated_at, datetime):
            updated_at = datetime.min.replace(tzinfo=timezone.utc)
        elif updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        return item[0], updated_at

    matches.sort(key=match_sort_key, reverse=True)
    return (
        [candidate for _score, candidate in matches[:5]],
        restricted_match,
        repeat_asset,
        list(repeat_asset_departments),
    )


def _submission_enabled(user):
    if user["role"] == MAINTENANCE:
        return False
    if user["role"] != STUDENT:
        return True
    setting = campus_settings.find_one({"key": "student_complaints_enabled"}, {"value": 1})
    return setting is None or setting.get("value") is True


@complaints_bp.route("/search")
@roles_required(*ALL_ROLES)
def search_directory():
    user = g.current_user
    try:
        query, sort_order, _sort_key = _directory_query(user, request.args)
    except ComplaintValidationError as error:
        return jsonify({"error": str(error)}), 400
    rows = list(complaints.find(query).sort(sort_order).limit(10))
    return jsonify({"items": [_directory_summary(row) for row in rows]})


@complaints_bp.route("/check-duplicates", methods=["POST"])
@roles_required(*ALL_ROLES)
def check_duplicates():
    user = g.current_user
    if not _submission_enabled(user):
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Submit complaint details as JSON."}), 400
    title = str(data.get("title", "")).strip()[:160]
    description = str(data.get("description", "")).strip()[:5000]
    if len(title) < 5 or not description:
        return jsonify({"error": "Enter a title and description first."}), 400
    try:
        category_id = _as_oid_or_400(data.get("category_id", ""))
        category = complaint_categories.find_one({"_id": category_id, "is_active": {"$ne": False}})
        if not category:
            return jsonify({"error": "Choose a valid complaint category."}), 400
        location = _parse_location(data)
    except ComplaintValidationError as error:
        return jsonify({"error": str(error)}), 400
    matches, restricted_match, _repeat_asset, _repeat_asset_departments = _duplicate_matches(user, {
        "category_id": category_id,
        "subcategory": str(data.get("subcategory", "")).strip()[:80],
        "title": title,
        "description": description,
        "location": location,
    })
    log_action(
        user["_id"],
        "check_complaint_duplicates",
        "complaints",
        "complaints",
        details={"visible_matches": len(matches), "restricted_match": restricted_match},
    )
    return jsonify({
        "matches": [_directory_summary(match) for match in matches],
        "restricted_match": restricted_match,
    })


def _notify(recipients, title, message, complaint_id, target_url=None):
    target_url = target_url or url_for("complaints.list_complaints")
    sent = set()
    for recipient_id in recipients:
        if recipient_id is None or str(recipient_id) in sent:
            continue
        create_notification(
            recipient_id,
            title,
            message,
            "complaints",
            reference_id=complaint_id,
            target_url=target_url,
        )
        sent.add(str(recipient_id))


def _admins():
    return [row["_id"] for row in users.find(
        {"role": {"$in": list(MANAGERS)}, "is_active": True},
        {"_id": 1},
    )]


def _maintenance_users():
    return [row["_id"] for row in users.find(
        {"role": MAINTENANCE, "is_active": True},
        {"_id": 1},
    )]


def _deadline_recipients(complaint):
    recipients = _admins()
    recipients.extend([complaint.get("reporter_id"), _assigned_to(complaint)])
    department_id = complaint.get("department_id")
    if department_id:
        recipients.extend(
            person["_id"]
            for person in users.find(
                {"role": HOD, "department_id": department_id, "is_active": True},
                {"_id": 1},
            )
        )
    return recipients


def process_complaint_deadlines(now=None):
    now = now or _utcnow()
    feedback_cutoff = now - REPORTER_RESPONSE_WINDOW
    auto_closed = 0
    escalated = 0

    due_for_auto_close = complaints.find({
        "status": "RESOLVED",
        "resolved_at": {"$lte": feedback_cutoff},
        "auto_closed_at": {"$exists": False},
    }).sort("resolved_at", 1).limit(500)
    for complaint in due_for_auto_close:
        result = complaints.update_one(
            {
                "_id": complaint["_id"],
                "status": "RESOLVED",
                "resolved_at": {"$lte": feedback_cutoff},
                "auto_closed_at": {"$exists": False},
            },
            {"$set": {
                "status": "CLOSED",
                "closed_at": now,
                "auto_closed_at": now,
                "updated_at": now,
            }},
        )
        if result.modified_count != 1:
            continue
        complaint_updates.insert_one({
            "_id": ObjectId(),
            "complaint_id": complaint["_id"],
            "actor_id": None,
            "type": "AUTO_CLOSED",
            "note": "Automatically closed after the three-day reporter feedback window.",
            "created_at": now,
        })
        log_action(None, "auto_close_complaint", "complaints", "complaints", complaint["_id"])
        _notify(
            [complaint.get("reporter_id")],
            "Complaint automatically closed",
            "The three-day feedback window ended without a response.",
            complaint["_id"],
            target_url="/complaints/",
        )
        auto_closed += 1

    overdue_complaints = complaints.find({
        "status": {"$in": list(ACTIVE_STATUSES)},
        "due_at": {"$lt": now},
        "overdue_notified_at": {"$exists": False},
    }).sort("due_at", 1).limit(500)
    for complaint in overdue_complaints:
        result = complaints.update_one(
            {
                "_id": complaint["_id"],
                "status": complaint.get("status"),
                "due_at": {"$lt": now},
                "overdue_notified_at": {"$exists": False},
            },
            {"$set": {"overdue_notified_at": now, "updated_at": now}},
        )
        if result.modified_count != 1:
            continue
        complaint_updates.insert_one({
            "_id": ObjectId(),
            "complaint_id": complaint["_id"],
            "actor_id": None,
            "type": "SLA_ESCALATED",
            "note": "SLA deadline passed; responsible administrators were notified.",
            "created_at": now,
        })
        log_action(None, "escalate_overdue_complaint", "complaints", "complaints", complaint["_id"])
        _notify(
            _deadline_recipients(complaint),
            "Complaint overdue",
            f"{complaint.get('complaint_no', 'A complaint')} has passed its SLA deadline.",
            complaint["_id"],
            target_url="/complaints/",
        )
        escalated += 1
    return {"auto_closed": auto_closed, "escalated": escalated}


@complaints_bp.cli.command("process-deadlines")
def process_deadlines_command():
    result = process_complaint_deadlines()
    print(f"Auto-closed: {result['auto_closed']}; overdue escalations: {result['escalated']}")


def _maintenance_user(user_id):
    return users.find_one(
        {"_id": user_id, "role": MAINTENANCE, "is_active": True},
        {"_id": 1, "name": 1, "email": 1},
    )


def _attach_rows(rows, categories, user):
    category_names = {str(category["_id"]): category["name"] for category in categories}
    now = _utcnow()
    user_ids = set()
    photos_by_complaint = {}
    updates_by_complaint = {}
    for row in rows:
        reporter_id = row.get("reporter_id")
        if reporter_id:
            user_ids.add(reporter_id)
        assigned_to = _assigned_to(row)
        if assigned_to:
            user_ids.add(assigned_to)
        photos = list(complaint_photos.find({"complaint_id": row["_id"]}).sort("created_at", 1))
        updates = list(complaint_updates.find({"complaint_id": row["_id"]}).sort("created_at", 1))
        photos_by_complaint[row["_id"]] = photos
        updates_by_complaint[row["_id"]] = updates
        user_ids.update(update["actor_id"] for update in updates if update.get("actor_id"))

    people = {}
    if user_ids:
        people = {
            str(person["_id"]): person.get("name", "Unknown")
            for person in users.find({"_id": {"$in": list(user_ids)}}, {"name": 1})
        }

    for row in rows:
        row["category_name"] = row.get("category") or category_names.get(str(row.get("category_id")), "Uncategorized")
        row["complaint_no"] = row.get("complaint_no", f"CMP-{row['_id']}")
        row["title"] = row.get("title") or row.get("description", "Complaint")[:100]
        row["assignee_id"] = _assigned_to(row)
        row["assignee_name"] = people.get(str(row["assignee_id"]), "Unassigned") if row["assignee_id"] else "Unassigned"
        row["reporter_name"] = people.get(str(row.get("reporter_id")), "Unknown reporter")
        due_at = row.get("due_at")
        if isinstance(due_at, datetime) and due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=timezone.utc)
        row["sla_overdue"] = bool(
            isinstance(due_at, datetime)
            and due_at <= _utcnow()
            and row.get("status") not in FINAL_STATUSES
        )
        row["repeat_asset_visible"] = bool(
            row.get("repeat_asset")
            if user["role"] in MANAGERS
            else user.get("department_id") in row.get("repeat_asset_departments", [])
            if user["role"] == HOD
            else False
        )
        row["photos"] = photos_by_complaint[row["_id"]]
        row["updates"] = updates_by_complaint[row["_id"]]
        assignment_updates = [
            update for update in row["updates"]
            if update.get("type") in ("ASSIGNED", "REASSIGNED")
        ]
        row["assigned_at"] = assignment_updates[-1].get("created_at") if assignment_updates else None
        for update in row["updates"]:
            update["actor_name"] = people.get(str(update.get("actor_id")), "System")
        resolved_at = row.get("resolved_at")
        if isinstance(resolved_at, datetime):
            if resolved_at.tzinfo is None:
                resolved_at = resolved_at.replace(tzinfo=timezone.utc)
            row["feedback_due_at"] = resolved_at + REPORTER_RESPONSE_WINDOW
            row["feedback_open"] = (
                row.get("status") in ("RESOLVED", "CLOSED")
                and now <= row["feedback_due_at"]
                and not row.get("auto_closed_at")
            )
        else:
            row["feedback_due_at"] = None
            row["feedback_open"] = False
    return rows


def _report_data(categories, scope=None):
    scope = scope or {}
    category_names = {str(category["_id"]): category["name"] for category in categories}
    records = list(complaints.find(
        scope,
        {"status": 1, "category_id": 1, "category": 1, "created_at": 1, "resolved_at": 1, "assigned_to": 1, "assignedTo": 1, "assignee_id": 1},
    ).limit(5000))
    assignment_query = {
        "type": {"$in": ["ASSIGNED", "REASSIGNED"]},
        "$or": [{"assigned_to": {"$ne": None}}, {"assignedTo": {"$ne": None}}],
    }
    if scope:
        assignment_query["complaint_id"] = {"$in": [record["_id"] for record in records]}
    assignment_events = list(complaint_updates.find(
        assignment_query,
        {"complaint_id": 1, "assigned_to": 1},
    ).limit(10000))
    open_counts = {}
    assigned_complaints = {}
    active_assignment_counts = {}
    active_user_ids = {}
    resolution_hours = []
    for event in assignment_events:
        assigned_to = _assigned_to(event)
        if not assigned_to:
            continue
        user_key = str(assigned_to)
        complaint_key = str(event["complaint_id"])
        assigned_complaints.setdefault(user_key, set()).add(complaint_key)

    for record in records:
        category_name = record.get("category") or category_names.get(str(record.get("category_id")), "Uncategorized")
        status = record.get("status", "OPEN")
        if status in ACTIVE_STATUSES:
            open_counts[category_name] = open_counts.get(category_name, 0) + 1

        assignee_id = _assigned_to(record)
        if assignee_id:
            user_key = str(assignee_id)
            complaint_key = str(record["_id"])
            assigned_complaints.setdefault(user_key, set()).add(complaint_key)
            if status in ACTIVE_STATUSES:
                active_assignment_counts[user_key] = active_assignment_counts.get(user_key, 0) + 1
                active_user_ids[user_key] = assignee_id

        created_at = record.get("created_at")
        resolved_at = record.get("resolved_at")
        if isinstance(created_at, datetime) and isinstance(resolved_at, datetime):
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if resolved_at.tzinfo is None:
                resolved_at = resolved_at.replace(tzinfo=timezone.utc)
            duration = (resolved_at - created_at).total_seconds() / 3600
            if duration >= 0:
                resolution_hours.append(duration)

    people = {}
    if assigned_complaints:
        user_ids = [
            _assigned_to(event)
            for event in assignment_events
            if _assigned_to(event) and str(_assigned_to(event)) in assigned_complaints
        ]
        user_ids.extend(active_user_ids.values())
        unique_user_ids = list({str(user_id): user_id for user_id in user_ids}.values())
        people = {
            str(person["_id"]): person.get("name", "Unknown")
            for person in users.find(
                {"_id": {"$in": unique_user_ids}},
                {"name": 1},
            )
        }
    per_person = [
        {
            "name": people.get(user_id, "Unknown"),
            "assigned": len(complaint_ids),
            "open": active_assignment_counts.get(user_id, 0),
        }
        for user_id, complaint_ids in sorted(
            assigned_complaints.items(),
            key=lambda item: people.get(item[0], "").lower(),
        )
    ]
    return {
        "open_by_category": [
            {"name": name, "count": count}
            for name, count in sorted(open_counts.items())
        ],
        "average_resolution_hours": round(sum(resolution_hours) / len(resolution_hours), 1) if resolution_hours else None,
        "resolved_count": len(resolution_hours),
        "per_person": per_person,
    }


def _dashboard_stats(user):
    scope = _visible_query(user)
    now = _utcnow()
    active = _and_query(scope, {"status": {"$in": list(ACTIVE_STATUSES)}})
    resolved = _and_query(scope, {"status": {"$in": ["RESOLVED", "CLOSED"]}})
    high_priority = _and_query(
        scope,
        {"$or": [
            {"priority": {"$in": ["HIGH", "CRITICAL"]}},
            {"requested_priority": {"$in": ["HIGH", "CRITICAL"]}},
        ]},
        {"status": {"$in": list(ACTIVE_STATUSES)}},
    )
    unassigned = _and_query(scope, {"status": "OPEN"}, _unassigned_query())
    overdue = _and_query(scope, {"due_at": {"$lt": now}, "status": {"$nin": ["RESOLVED", "CLOSED"]}})
    due_soon = _and_query(scope, {
        "due_at": {"$gte": now, "$lt": now + timedelta(hours=24)},
        "status": {"$in": list(ACTIVE_STATUSES)},
    })
    on_hold = _and_query(scope, {"status": "ON_HOLD"})
    critical = _and_query(
        scope,
        {"$or": [{"priority": "CRITICAL"}, {"requested_priority": "CRITICAL"}]},
        {"status": {"$in": list(ACTIVE_STATUSES)}},
    )
    in_progress = _and_query(scope, {"status": "IN_PROGRESS"})
    maintenance_in_progress = _and_query(scope, {"status": {"$in": ["IN_PROGRESS", "ON_HOLD"]}})
    assigned = _and_query(scope, {"status": "ASSIGNED"})
    opened = _and_query(scope, {"status": "OPEN"})
    pending = _and_query(scope, {"status": {"$in": ["ASSIGNED", "ON_HOLD"]}})
    repeat_asset = _and_query(
        scope,
        {"repeat_asset": True}
        if user["role"] in MANAGERS
        else {"repeat_asset_departments": user.get("department_id")}
        if user["role"] == HOD
        else {"_id": None},
    )
    return {
        "total": complaints.count_documents(scope),
        "active": complaints.count_documents(active),
        "resolved": complaints.count_documents(resolved),
        "high_priority": complaints.count_documents(high_priority),
        "unassigned": complaints.count_documents(unassigned) if user["role"] in ASSIGNERS else 0,
        "overdue": complaints.count_documents(overdue),
        "due_soon": complaints.count_documents(due_soon),
        "on_hold": complaints.count_documents(on_hold),
        "critical": complaints.count_documents(critical),
        "in_progress": complaints.count_documents(
            maintenance_in_progress if user["role"] == MAINTENANCE else in_progress
        ),
        "assigned": complaints.count_documents(assigned) if user["role"] == MAINTENANCE else 0,
        "finished": complaints.count_documents(resolved) if user["role"] == MAINTENANCE else 0,
        "opened": complaints.count_documents(opened),
        "pending": complaints.count_documents(pending),
        "repeat_asset": complaints.count_documents(repeat_asset) if user["role"] in MANAGERS + (HOD,) else 0,
    }


def _overview_analytics(user, categories, trend_days=14):
    try:
        trend_days = int(trend_days)
    except (TypeError, ValueError):
        trend_days = 14
    if trend_days not in (7, 14, 30, 90):
        trend_days = 14

    scope = _visible_query(user)
    now = _utcnow()
    today = now.date()
    first_day = today - timedelta(days=trend_days - 1)
    start = datetime.combine(first_day, datetime.min.time(), tzinfo=timezone.utc)
    end = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    trend_rows = list(complaints.find(
        _and_query(scope, {"created_at": {"$gte": start, "$lt": end}}),
        {"created_at": 1, "status": 1},
    ).limit(10000))

    labels = [(first_day + timedelta(days=offset)).strftime("%d-%m") for offset in range(trend_days)]
    daily = {
        (first_day + timedelta(days=offset)).isoformat(): {
            "open": 0,
            "assigned": 0,
            "in_progress": 0,
            "resolved": 0,
        }
        for offset in range(trend_days)
    }
    for row in trend_rows:
        created_at = row.get("created_at")
        if not isinstance(created_at, datetime):
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        day = created_at.astimezone(timezone.utc).date().isoformat()
        counts = daily.get(day)
        if counts is None:
            continue
        status = row.get("status")
        if status == "OPEN":
            counts["open"] += 1
        elif status == "ASSIGNED":
            counts["assigned"] += 1
        elif status in ("IN_PROGRESS", "ON_HOLD"):
            counts["in_progress"] += 1
        elif status in ("RESOLVED", "CLOSED"):
            counts["resolved"] += 1

    series_config = (
        ("Open", "open", "open"),
        ("Assigned", "assigned", "assigned"),
        ("In progress", "in_progress", "in-progress"),
        ("Resolved", "resolved", "resolved"),
    )
    max_value = max(
        (counts[key] for counts in daily.values() for _, key, _ in series_config),
        default=0,
    )
    max_value = max(max_value, 1)
    chart_width = 600
    chart_height = 180
    trend_series = []
    for label, key, css_class in series_config:
        points = []
        for index, counts in enumerate(daily.values()):
            x = round(index * chart_width / max(trend_days - 1, 1), 1)
            y = round(chart_height - counts[key] * chart_height / max_value, 1)
            points.append(f"{x},{y}")
        trend_series.append({
            "label": label,
            "class": css_class,
            "points": " ".join(points),
        })

    category_names = {
        str(category["_id"]): category["name"]
        for category in categories
    }
    category_counts = {}
    for row in complaints.find(scope, {"category_id": 1, "category": 1}).limit(10000):
        name = row.get("category") or category_names.get(str(row.get("category_id")), "Uncategorized")
        category_counts[name] = category_counts.get(name, 0) + 1
    max_category_count = max(category_counts.values(), default=0)
    category_data = [
        {
            "name": name,
            "count": count,
            "percent": round(count * 100 / max_category_count) if max_category_count else 0,
        }
        for name, count in sorted(category_counts.items(), key=lambda item: (-item[1], item[0].lower()))
    ][:8]

    completed = list(complaints.find(
        _and_query(scope, {"status": {"$in": ["RESOLVED", "CLOSED"]}}),
        {"due_at": 1, "resolved_at": 1},
    ).limit(10000))
    measured = 0
    met = 0
    for row in completed:
        due_at = row.get("due_at")
        resolved_at = row.get("resolved_at")
        if not isinstance(due_at, datetime) or not isinstance(resolved_at, datetime):
            continue
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=timezone.utc)
        if resolved_at.tzinfo is None:
            resolved_at = resolved_at.replace(tzinfo=timezone.utc)
        measured += 1
        met += int(resolved_at <= due_at)
    compliance = round(met * 100 / measured) if measured else None

    recent = list(complaints.find(
        scope,
        {
            "complaint_no": 1,
            "title": 1,
            "reporter_id": 1,
            "category_id": 1,
            "category": 1,
            "location": 1,
            "location_details": 1,
            "priority": 1,
            "status": 1,
            "created_at": 1,
            "assigned_to": 1,
            "assignedTo": 1,
            "assignee_id": 1,
            "due_at": 1,
        },
    ).sort("created_at", -1).limit(8))
    user_ids = set()
    for row in recent:
        if row.get("reporter_id"):
            user_ids.add(row["reporter_id"])
        assigned_to = _assigned_to(row)
        if assigned_to:
            user_ids.add(assigned_to)
    people = {
        str(person["_id"]): person.get("name", "Unknown")
        for person in users.find({"_id": {"$in": list(user_ids)}}, {"name": 1})
    } if user_ids else {}
    for row in recent:
        row["complaint_no"] = row.get("complaint_no", f"CMP-{row['_id']}")
        row["reporter_name"] = people.get(str(row.get("reporter_id")), "Unknown reporter")
        assigned_to = _assigned_to(row)
        row["assignee_name"] = people.get(str(assigned_to), "Unassigned") if assigned_to else "Unassigned"
        row["category_name"] = row.get("category") or category_names.get(str(row.get("category_id")), "Uncategorized")
        row["location_label"] = _location_label(row)

    return {
        "trend_days": trend_days,
        "trend_labels": [
            {"index": index, "label": labels[index]}
            for index in sorted({0, trend_days // 2, trend_days - 1})
        ],
        "trend_series": trend_series,
        "categories": category_data,
        "recent": recent,
        "sla": {
            "compliance": compliance,
            "target": _sla_target(),
            "measured": measured,
            "met": met,
        },
    }


def _kanban_columns(user, categories, args):
    board_args = dict(args)
    for key in ("view", "page", "status"):
        board_args.pop(key, None)
    query, sort_order, _sort_key = _directory_query(user, board_args)
    now = _utcnow()
    columns = []
    for status, label in KANBAN_STATUSES:
        column_query = _and_query(query, {"status": status})
        total = complaints.count_documents(column_query)
        rows = list(
            complaints.find(column_query)
            .sort(sort_order)
            .limit(10)
        )
        rows = _attach_rows(rows, categories, user)
        for row in rows:
            row["location_label"] = _location_label(row)
            row["location_display_details"] = _location_details(row)
        overdue = 0
        if status in ACTIVE_STATUSES:
            overdue = complaints.count_documents(_and_query(
                column_query,
                {"due_at": {"$lt": now}},
            ))
        columns.append({
            "status": status,
            "label": label,
            "count": total,
            "overdue": overdue,
            "rows": rows,
        })
    return columns


@complaints_bp.route("/", methods=["GET", "POST"])
@roles_required(*ALL_ROLES)
def list_complaints():
    user = g.current_user
    if request.method == "POST":
        if user["role"] == MAINTENANCE:
            abort(403)
        if not _submission_enabled(user):
            abort(403)

        description = request.form.get("description", "").strip()
        if not description or len(description) > 5000:
            flash("Describe the issue (up to 5,000 characters).")
            return redirect(url_for("complaints.list_complaints"))
        title = request.form.get("title", "").strip()
        if len(title) < 5 or len(title) > 160:
            flash("Enter a complaint title between 5 and 160 characters.")
            return redirect(url_for("complaints.list_complaints"))
        idempotency_key = (
            request.headers.get("Idempotency-Key", "").strip()
            or request.form.get("idempotency_key", "").strip()
        )
        if not re.fullmatch(r"[A-Za-z0-9-]{16,80}", idempotency_key):
            flash("Refresh the form and submit again.")
            return redirect(url_for("complaints.list_complaints"))
        if complaints.find_one({"idempotency_key": idempotency_key}, {"_id": 1}):
            flash("This complaint was already submitted.")
            return redirect(url_for("complaints.list_complaints"))
        try:
            category_id = _as_oid_or_400(request.form.get("category_id", ""))
            category = complaint_categories.find_one({"_id": category_id, "is_active": {"$ne": False}})
            if not category:
                raise ComplaintValidationError("Choose a valid complaint category.")
            location = _parse_location(request.form)
            requested_priority = request.form.get("requested_priority", "MEDIUM").strip().upper()
            if requested_priority not in PRIORITIES:
                raise ComplaintValidationError("Choose a valid requested priority.")
            sla_hours = _sla_hours()
            subcategory = request.form.get("subcategory", "").strip()[:80]
            duplicate_fields = {
                "category_id": category_id,
                "subcategory": subcategory,
                "title": title,
                "description": description,
                "location": location,
            }
            duplicate_matches, restricted_match, repeat_asset, repeat_asset_departments = _duplicate_matches(user, duplicate_fields)
            duplicate_confirmed = request.form.get("duplicate_confirmed") == "yes"
            duplicate_reason = request.form.get("duplicate_reason", "").strip()[:500]
            if (duplicate_matches or restricted_match) and not duplicate_confirmed:
                flash("A similar active complaint may already exist. Review the warning before submitting.")
                return redirect(url_for("complaints.list_complaints"))
            if (duplicate_matches or restricted_match) and len(duplicate_reason) < 8:
                raise ComplaintValidationError("Explain briefly why this is a different issue.")
            complaint_id = ObjectId()
            photo_records, photo_paths = _save_photos(
                complaint_id,
                user["_id"],
                request.files.getlist("photos"),
                "BEFORE",
                required=True,
            )
        except ComplaintValidationError as error:
            flash(str(error))
            return redirect(url_for("complaints.list_complaints"))

        now = _utcnow()
        complaint_doc = {
            "_id": complaint_id,
            "complaint_no": f"CMP-{complaint_id}",
            "reporter_id": user["_id"],
            "department_id": user.get("department_id"),
            "category_id": category_id,
            "category": category["name"],
            "subcategory": subcategory or None,
            "title": title,
            "description": description,
            "location": location["label"],
            "location_details": location,
            "priority": "MEDIUM",
            "priority_rank": 2,
            "due_at": now + timedelta(hours=sla_hours["MEDIUM"]),
            "requested_priority": requested_priority,
            "status": "OPEN",
            "assigned_to": None,
            "idempotency_key": idempotency_key,
            "duplicate_check": {
                "checked_at": now,
                "matched_count": len(duplicate_matches) + int(restricted_match),
                "restricted_match": restricted_match,
                "confirmed_different": bool(duplicate_matches or restricted_match),
                "confirmation_reason": duplicate_reason or None,
            },
            "repeat_asset": repeat_asset,
            "repeat_asset_departments": repeat_asset_departments,
            "created_at": now,
            "updated_at": now,
        }
        try:
            complaints.insert_one(complaint_doc)
            complaint_photos.insert_many(photo_records)
            complaint_updates.insert_one({
                "_id": ObjectId(),
                "complaint_id": complaint_id,
                "actor_id": user["_id"],
                "type": "OPENED",
                "note": "Complaint reported",
                "created_at": now,
            })
            if duplicate_matches or restricted_match:
                complaint_updates.insert_one({
                    "_id": ObjectId(),
                    "complaint_id": complaint_id,
                    "actor_id": user["_id"],
                    "type": "DUPLICATE_CHECK",
                    "matched_complaint_ids": [match["_id"] for match in duplicate_matches],
                    "restricted_match": restricted_match,
                    "confirmed_different": True,
                    "note": duplicate_reason,
                    "created_at": now,
                })
        except DuplicateKeyError as error:
            complaints.delete_one({"_id": complaint_id})
            complaint_photos.delete_many({"complaint_id": complaint_id})
            complaint_updates.delete_many({"complaint_id": complaint_id})
            _remove_files(photo_paths)
            if (
                "idempotency_key" in (error.details or {}).get("keyPattern", {})
                or complaints.find_one({"idempotency_key": idempotency_key}, {"_id": 1})
            ):
                flash("This complaint was already submitted.")
                return redirect(url_for("complaints.list_complaints"))
            raise
        except Exception:
            complaints.delete_one({"_id": complaint_id})
            complaint_photos.delete_many({"complaint_id": complaint_id})
            complaint_updates.delete_many({"complaint_id": complaint_id})
            _remove_files(photo_paths)
            raise

        log_action(
            user["_id"],
            "create_complaint",
            "complaints",
            "complaints",
            complaint_id,
            details={
                "duplicate_matches": len(duplicate_matches),
                "restricted_match": restricted_match,
                "confirmed_different": bool(duplicate_matches or restricted_match),
                "repeat_asset": repeat_asset,
            },
        )
        _notify(_admins(), "New complaint", "A new complaint needs categorization and assignment.", complaint_id)
        _notify(
            _maintenance_users(),
            "New complaint available",
            "A new complaint is available in the maintenance queue.",
            complaint_id,
            url_for("complaints.list_complaints", view="available"),
        )
        if repeat_asset:
            _notify(_admins(), "Repeat asset issue", "A complaint was reported against an asset with an active complaint.", complaint_id)
        flash("Complaint submitted.")
        return redirect(url_for("complaints.list_complaints"))

    categories = _ensure_categories()
    can_manage = user["role"] in MANAGERS
    can_assign = user["role"] in ASSIGNERS
    can_view_reports = can_assign
    default_view = "available" if user["role"] == MAINTENANCE else "overview" if can_assign else "mine"
    view = request.args.get("view", default_view).strip().lower()
    if view not in {"overview", "board", "table", "mine", "available", "assigned", "actions", "reports", "settings"}:
        view = default_view
    if view in {"overview", "board", "actions", "reports"} and not can_assign:
        view = "mine"
    if view == "settings" and not can_manage:
        view = "mine"
    if view in {"available", "assigned"} and user["role"] != MAINTENANCE:
        view = "mine"

    try:
        query, sort_order, sort_key = _directory_query(user, request.args)
    except ComplaintValidationError as error:
        flash(str(error))
        query, sort_order, sort_key = _directory_query(user, {})
    if view == "mine":
        # Always show ONLY the current user's own submitted complaints, regardless of role
        # Build the filter query ignoring role-based scope, then restrict to reporter_id
        try:
            mine_query, sort_order, sort_key = _directory_query(
                {"_id": user["_id"], "role": "student"},  # treat as student so scope = reporter_id only
                request.args,
            )
        except ComplaintValidationError as error:
            flash(str(error))
            mine_query, sort_order, sort_key = _directory_query(
                {"_id": user["_id"], "role": "student"}, {}
            )
        query = mine_query
    elif view == "available":
        query = _and_query(query, {"status": "OPEN"}, _unassigned_query())
    elif view == "assigned":
        query = _and_query(query, {"$or": [
            {"assigned_to": user["_id"]},
            {"assignee_id": user["_id"]},
            {"assignedTo": user["_id"]},
        ]})
        if not request.args.get("status"):
            query = _and_query(query, {"status": "ASSIGNED"})
    elif view == "actions":
        query = _and_query(query, {"$or": [
            {"status": "OPEN"},
            {"due_at": {"$lt": _utcnow()}, "status": {"$nin": ["RESOLVED", "CLOSED"]}},
        ]})

    detail_mode = False
    detail_id = request.args.get("detail", "").strip()
    board_columns = []
    page = pages = 1
    page_size = 20
    if detail_id:
        complaint_id = _as_oid_or_400(detail_id)
        complaint = complaints.find_one({"_id": complaint_id})
        if not complaint or not _can_view(user, complaint):
            abort(404)
        rows = [complaint]
        total = 1
        detail_mode = True
        view = "detail"
    elif view == "board":
        board_columns = _kanban_columns(user, categories, request.args)
        rows = []
        total = sum(column["count"] for column in board_columns)
    elif view in {"overview", "reports", "settings"}:
        rows = []
        total = 0
    else:
        try:
            page_size = int(request.args.get("page_size", 20))
            page_size = max(10, min(page_size, 100))
            if page_size not in (10, 20, 50, 100):
                page_size = 20
        except (TypeError, ValueError):
            page_size = 20
        total = complaints.count_documents(query)
        pages = max(1, (total + page_size - 1) // page_size)
        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page = 1
        page = min(page, pages)
        rows = list(
            complaints.find(query)
            .sort(sort_order)
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
    rows = _attach_rows(rows, categories, user)
    for row in rows:
        row["location_label"] = _location_label(row)
        row["location_display_details"] = _location_details(row)
    user_notifications = list(notifications_collection.find(
        {"recipient_id": user["_id"], "module": "complaints"},
        {"title": 1, "message": 1, "target_url": 1, "is_read": 1, "created_at": 1},
    ).sort("created_at", -1).limit(5))
    maintenance = list(users.find(
        {"role": MAINTENANCE, "is_active": True},
        {"_id": 1, "name": 1, "email": 1},
    ).sort("name", 1))
    can_submit = _submission_enabled(user)
    report_scope = _visible_query(user) if user["role"] == HOD else {}
    reports = _report_data(categories, report_scope) if can_view_reports and view == "reports" else None
    analytics = (
        _overview_analytics(user, categories, request.args.get("trend_days", 14))
        if can_view_reports and view in {"overview", "reports"}
        else None
    )
    department_list = list(departments.find({}, {"_id": 1, "name": 1}).sort("name", 1)) if can_manage else []
    sla_values = _sla_hours() if can_manage else None
    sla_target = _sla_target() if can_manage else None
    pagination_args = request.args.to_dict()
    previous_url = None
    next_url = None
    if page > 1 and not detail_mode:
        previous_url = url_for("complaints.list_complaints", **dict(pagination_args, page=page - 1))
    if page < pages and not detail_mode:
        next_url = url_for("complaints.list_complaints", **dict(pagination_args, page=page + 1))
    back_view = request.args.get("from", default_view).strip().lower()
    if back_view not in {"overview", "board", "table", "mine", "available", "assigned", "actions"}:
        back_view = default_view
    if (back_view in {"overview", "board", "table", "actions"} and not can_assign) or (
        back_view in {"available", "assigned"} and user["role"] != MAINTENANCE
    ):
        back_view = default_view
    back_status = request.args.get("status", "").strip().upper()
    if user["role"] != MAINTENANCE or back_status not in {"ASSIGNED", "IN_PROGRESS", "FINISHED"}:
        back_status = None
    return render_template(
        "modules/complaints.html",
        complaints=rows,
        categories=categories,
        maintenance=maintenance,
        can_submit=can_submit,
        can_manage=can_manage,
        can_assign=can_assign,
        can_view_reports=can_view_reports,
        reports=reports,
        analytics=analytics,
        stats=_dashboard_stats(user),
        filters=request.args.to_dict(),
        sort_key=sort_key,
        page=page,
        pages=pages,
        total=total,
        department_list=department_list,
        sla_values=sla_values,
        sla_target=sla_target,
        user_notifications=user_notifications,
        role=user["role"],
        current_user=user,
        view=view,
        detail_mode=detail_mode,
        board_columns=board_columns,
        back_view=back_view,
        back_status=back_status,
        idempotency_key=str(uuid.uuid4()),
        previous_url=previous_url,
        next_url=next_url,
        trend_days=analytics["trend_days"] if analytics else 14,
        page_size=page_size,
        sla_values_json=json.dumps(_sla_hours()) if can_manage else "null",
        available_page_sizes=[10, 20, 50, 100],
    )


@complaints_bp.route("/notifications/<notification_id>/open", methods=["POST"])
@roles_required(*ALL_ROLES)
def open_complaint_notification(notification_id):
    notification_oid = _as_oid_or_400(notification_id)
    notification = notifications_collection.find_one({
        "_id": notification_oid,
        "recipient_id": g.current_user["_id"],
        "module": "complaints",
    })
    if not notification:
        abort(404)

    reference_id = notification.get("reference_id")
    if reference_id is None:
        target_url = url_for("complaints.list_complaints")
    else:
        complaint_oid = _as_oid_or_400(reference_id)
        complaint = complaints.find_one({"_id": complaint_oid})
        if not complaint or not _can_view(g.current_user, complaint):
            abort(404)
        target_url = url_for("complaints.list_complaints", detail=complaint_oid)

    notifications_collection.update_one(
        {
            "_id": notification_oid,
            "recipient_id": g.current_user["_id"],
            "module": "complaints",
        },
        {"$set": {"is_read": True, "read_at": _utcnow()}},
    )
    return redirect(target_url)


@complaints_bp.route("/raise", methods=["GET", "POST"])
@roles_required(*ALL_ROLES)
def raise_complaint():
    """Dedicated page for submitting a new complaint — separate from My Complaints."""
    user = g.current_user
    if user["role"] == MAINTENANCE:
        abort(403)
    if not _submission_enabled(user):
        flash("Complaint submission is currently disabled.")
        return redirect(url_for("complaints.list_complaints", view="mine"))
    categories = _ensure_categories()
    maintenance = list(users.find(
        {"role": MAINTENANCE, "is_active": True},
        {"_id": 1, "name": 1, "email": 1},
    ).sort("name", 1))
    user_notifications = list(notifications_collection.find(
        {"recipient_id": user["_id"], "module": "complaints"},
        {"title": 1, "message": 1, "target_url": 1, "is_read": 1, "created_at": 1},
    ).sort("created_at", -1).limit(5))
    if request.method == "POST":
        # Reuse the same submission logic from list_complaints POST
        description = request.form.get("description", "").strip()
        if not description or len(description) > 5000:
            flash("Describe the issue (up to 5,000 characters).")
            return redirect(url_for("complaints.raise_complaint"))
        title = request.form.get("title", "").strip()
        if len(title) < 5 or len(title) > 160:
            flash("Enter a complaint title between 5 and 160 characters.")
            return redirect(url_for("complaints.raise_complaint"))
        idempotency_key = (
            request.headers.get("Idempotency-Key", "").strip()
            or request.form.get("idempotency_key", "").strip()
        )
        if not re.fullmatch(r"[A-Za-z0-9-]{16,80}", idempotency_key):
            flash("Refresh the form and submit again.")
            return redirect(url_for("complaints.raise_complaint"))
        if complaints.find_one({"idempotency_key": idempotency_key}, {"_id": 1}):
            flash("This complaint was already submitted.")
            return redirect(url_for("complaints.list_complaints", view="mine"))
        try:
            category_id = _as_oid_or_400(request.form.get("category_id", ""))
            category = complaint_categories.find_one({"_id": category_id, "is_active": {"$ne": False}})
            if not category:
                raise ComplaintValidationError("Choose a valid complaint category.")
            location = _parse_location(request.form)
            requested_priority = request.form.get("requested_priority", "MEDIUM").strip().upper()
            if requested_priority not in PRIORITIES:
                raise ComplaintValidationError("Choose a valid requested priority.")
            sla_hours = _sla_hours()
            subcategory = request.form.get("subcategory", "").strip()[:80]
            duplicate_fields = {
                "category_id": category_id,
                "subcategory": subcategory,
                "title": title,
                "description": description,
                "location": location,
            }
            duplicate_matches, restricted_match, repeat_asset, repeat_asset_departments = _duplicate_matches(user, duplicate_fields)
            duplicate_confirmed = request.form.get("duplicate_confirmed") == "yes"
            duplicate_reason = request.form.get("duplicate_reason", "").strip()[:500]
            if (duplicate_matches or restricted_match) and not duplicate_confirmed:
                flash("A similar active complaint may already exist. Review the warning before submitting.")
                return redirect(url_for("complaints.raise_complaint"))
            if (duplicate_matches or restricted_match) and len(duplicate_reason) < 8:
                raise ComplaintValidationError("Explain briefly why this is a different issue.")
            complaint_id = ObjectId()
            photo_records, photo_paths = _save_photos(
                complaint_id,
                user["_id"],
                request.files.getlist("photos"),
                "BEFORE",
                required=True,
            )
        except ComplaintValidationError as error:
            flash(str(error))
            return redirect(url_for("complaints.raise_complaint"))

        now = _utcnow()
        complaint_doc = {
            "_id": complaint_id,
            "complaint_no": f"CMP-{complaint_id}",
            "reporter_id": user["_id"],
            "department_id": user.get("department_id"),
            "category_id": category_id,
            "category": category["name"],
            "subcategory": subcategory or None,
            "title": title,
            "description": description,
            "location": location["label"],
            "location_details": location,
            "priority": "MEDIUM",
            "priority_rank": 2,
            "due_at": now + timedelta(hours=sla_hours["MEDIUM"]),
            "requested_priority": requested_priority,
            "status": "OPEN",
            "assigned_to": None,
            "idempotency_key": idempotency_key,
            "duplicate_check": {
                "checked_at": now,
                "matched_count": len(duplicate_matches) + int(restricted_match),
                "restricted_match": restricted_match,
                "confirmed_different": bool(duplicate_matches or restricted_match),
                "confirmation_reason": duplicate_reason or None,
            },
            "repeat_asset": repeat_asset,
            "repeat_asset_departments": repeat_asset_departments,
            "created_at": now,
            "updated_at": now,
        }
        try:
            complaints.insert_one(complaint_doc)
            complaint_photos.insert_many(photo_records)
            complaint_updates.insert_one({
                "_id": ObjectId(),
                "complaint_id": complaint_id,
                "actor_id": user["_id"],
                "type": "OPENED",
                "note": "Complaint reported",
                "created_at": now,
            })
            if duplicate_matches or restricted_match:
                complaint_updates.insert_one({
                    "_id": ObjectId(),
                    "complaint_id": complaint_id,
                    "actor_id": user["_id"],
                    "type": "DUPLICATE_CHECK",
                    "matched_complaint_ids": [match["_id"] for match in duplicate_matches],
                    "restricted_match": restricted_match,
                    "confirmed_different": True,
                    "note": duplicate_reason,
                    "created_at": now,
                })
        except DuplicateKeyError as error:
            complaints.delete_one({"_id": complaint_id})
            complaint_photos.delete_many({"complaint_id": complaint_id})
            complaint_updates.delete_many({"complaint_id": complaint_id})
            _remove_files(photo_paths)
            if (
                "idempotency_key" in (error.details or {}).get("keyPattern", {})
                or complaints.find_one({"idempotency_key": idempotency_key}, {"_id": 1})
            ):
                flash("This complaint was already submitted.")
                return redirect(url_for("complaints.list_complaints", view="mine"))
            raise
        except Exception:
            complaints.delete_one({"_id": complaint_id})
            complaint_photos.delete_many({"complaint_id": complaint_id})
            complaint_updates.delete_many({"complaint_id": complaint_id})
            _remove_files(photo_paths)
            raise

        log_action(
            user["_id"],
            "create_complaint",
            "complaints",
            "complaints",
            complaint_id,
            details={
                "duplicate_matches": len(duplicate_matches),
                "restricted_match": restricted_match,
                "confirmed_different": bool(duplicate_matches or restricted_match),
                "repeat_asset": repeat_asset,
            },
        )
        _notify(_admins(), "New complaint", "A new complaint needs categorization and assignment.", complaint_id)
        _notify(
            _maintenance_users(),
            "New complaint available",
            "A new complaint is available in the maintenance queue.",
            complaint_id,
            url_for("complaints.list_complaints", view="available"),
        )
        if repeat_asset:
            _notify(_admins(), "Repeat asset issue", "A complaint was reported against an asset with an active complaint.", complaint_id)
        flash("Complaint submitted successfully.")
        return redirect(url_for("complaints.list_complaints", view="mine"))

    return render_template(
        "modules/raise_complaint.html",
        categories=categories,
        maintenance=maintenance,
        user_notifications=user_notifications,
        role=user["role"],
        current_user=user,
        idempotency_key=str(uuid.uuid4()),
        can_submit=True,
        can_manage=user["role"] in MANAGERS,
        can_assign=user["role"] in ASSIGNERS,
    )


@complaints_bp.route("/<complaint_id>/assign", methods=["POST"])
@roles_required(*ASSIGNERS)
def assign_complaint(complaint_id):
    complaint_oid = _as_oid_or_400(complaint_id)
    complaint = complaints.find_one({"_id": complaint_oid})
    if not complaint:
        abort(404)
    if not _can_assign(g.current_user, complaint):
        abort(403)
    current_status = complaint.get("status", "OPEN")
    if current_status not in ACTIVE_STATUSES:
        abort(409)

    category_id = _as_oid_or_400(request.form.get("category_id", ""))
    category = complaint_categories.find_one({"_id": category_id, "is_active": {"$ne": False}})
    if not category:
        abort(400)
    priority = request.form.get("priority", "MEDIUM").strip().upper()
    if priority not in PRIORITIES:
        abort(400)

    raw_assignee_id = request.form.get("assigned_to", "").strip()
    if raw_assignee_id:
        assignee_id = _as_oid_or_400(raw_assignee_id)
    else:
        assignee_id = category.get("maintenance_user_id")
    assignee = _maintenance_user(assignee_id) if assignee_id else None
    if not assignee:
        flash("Choose an active maintenance user, or map one to this category first.")
        return redirect(url_for("complaints.list_complaints"))

    now = _utcnow()
    sla_start = complaint.get("created_at")
    if not isinstance(sla_start, datetime):
        sla_start = now
    elif sla_start.tzinfo is None:
        sla_start = sla_start.replace(tzinfo=timezone.utc)
    sla_hours = _sla_hours()
    assigned_status = "ASSIGNED" if current_status == "OPEN" else current_status
    changed = complaints.update_one(
        {"_id": complaint_oid, "status": current_status},
        {"$set": {
            "category_id": category_id,
            "category": category["name"],
            "priority": priority,
            "assigned_to": assignee_id,
            "assignedTo": assignee_id,
            "status": assigned_status,
            "priority_rank": len(PRIORITIES) - 1 - PRIORITIES.index(priority),
            "due_at": sla_start + timedelta(hours=sla_hours[priority]),
            "updated_at": now,
        }},
    )
    if changed.modified_count != 1:
        abort(409)
    complaint_updates.insert_one({
        "_id": ObjectId(),
        "complaint_id": complaint_oid,
        "actor_id": g.current_user["_id"],
        "category_id": category_id,
        "assigned_to": assignee_id,
        "priority": priority,
        "type": "REASSIGNED" if current_status != "OPEN" else "ASSIGNED",
        "note": f"{'Reassigned' if current_status != 'OPEN' else 'Assigned'} to {assignee.get('name', 'maintenance')}.",
        "created_at": now,
    })
    log_action(g.current_user["_id"], "assign_complaint", "complaints", "complaints", complaint_oid)
    _notify(
        [complaint.get("reporter_id"), assignee_id],
        "Complaint assigned",
        f"Your complaint was categorized as {category['name']} and assigned to maintenance.",
        complaint_oid,
    )
    flash("Complaint categorized and assigned.")
    return redirect(url_for("complaints.list_complaints"))


@complaints_bp.route("/<complaint_id>/reject", methods=["POST"])
@roles_required(*ASSIGNERS)
def reject_complaint(complaint_id):
    complaint_oid = _as_oid_or_400(complaint_id)
    complaint = complaints.find_one({"_id": complaint_oid})
    if not complaint:
        abort(404)
    if not _can_assign(g.current_user, complaint):
        abort(403)
    if complaint.get("status", "OPEN") != "OPEN":
        abort(409)
    reason = request.form.get("reason", "").strip()[:1000]
    if len(reason) < 8:
        flash("Add a brief reason before rejecting a complaint.")
        return redirect(url_for("complaints.list_complaints"))

    now = _utcnow()
    result = complaints.update_one(
        {"_id": complaint_oid, "status": "OPEN"},
        {"$set": {"status": "REJECTED", "rejected_at": now, "updated_at": now}},
    )
    if result.modified_count != 1:
        abort(409)
    complaint_updates.insert_one({
        "_id": ObjectId(),
        "complaint_id": complaint_oid,
        "actor_id": g.current_user["_id"],
        "type": "REJECTED",
        "note": reason,
        "created_at": now,
    })
    log_action(g.current_user["_id"], "reject_complaint", "complaints", "complaints", complaint_oid)
    _notify([complaint.get("reporter_id")], "Complaint rejected", "Your complaint was reviewed. Open the complaint to see the review note.", complaint_oid)
    flash("Complaint rejected.")
    return redirect(url_for("complaints.list_complaints"))


@complaints_bp.route("/categories", methods=["POST"])
@roles_required(*MANAGERS)
def save_category():
    name = request.form.get("name", "").strip()
    category_id = request.form.get("category_id", "").strip()
    if category_id:
        category_oid = _as_oid_or_400(category_id)
        category = complaint_categories.find_one({"_id": category_oid})
        if not category:
            abort(404)
        name = category["name"]
    else:
        if len(name) < 2 or len(name) > 60:
            flash("Category names must be between 2 and 60 characters.")
            return redirect(url_for("complaints.list_complaints"))
        slug = _slugify(name)
        if not slug:
            flash("Enter a valid category name.")
            return redirect(url_for("complaints.list_complaints"))
        if complaint_categories.find_one({"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}}):
            flash("That complaint category already exists.")
            return redirect(url_for("complaints.list_complaints"))
        category_oid = ObjectId()

    raw_assignee_id = request.form.get("maintenance_user_id", "").strip()
    if raw_assignee_id:
        maintenance_user_id = _as_oid_or_400(raw_assignee_id)
        if not _maintenance_user(maintenance_user_id):
            flash("Select an active maintenance user.")
            return redirect(url_for("complaints.list_complaints"))
    else:
        maintenance_user_id = None

    now = _utcnow()
    if category_id:
        complaint_categories.update_one(
            {"_id": category_oid},
            {"$set": {"maintenance_user_id": maintenance_user_id, "updated_at": now}},
        )
    else:
        try:
            complaint_categories.insert_one({
                "_id": category_oid,
                "name": name,
                "slug": slug,
                "maintenance_user_id": maintenance_user_id,
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            })
        except DuplicateKeyError:
            flash("That complaint category already exists.")
            return redirect(url_for("complaints.list_complaints"))
    log_action(g.current_user["_id"], "save_complaint_category", "complaints", "complaint_categories", category_oid)
    flash(f"Category routing saved for {name}.")
    return redirect(url_for("complaints.list_complaints"))


@complaints_bp.route("/settings/sla", methods=["POST"])
@roles_required(*MANAGERS)
def save_sla_settings():
    values = {}
    for priority in PRIORITIES:
        field = f"sla_{priority.lower()}_hours"
        try:
            hours = int(request.form.get(field, ""))
        except ValueError:
            flash(f"Enter a whole number of hours for {priority.lower()} priority.")
            return redirect(url_for("complaints.list_complaints"))
        if not 1 <= hours <= 8760:
            flash("SLA values must be between 1 and 8,760 hours.")
            return redirect(url_for("complaints.list_complaints"))
        values[priority] = hours

    target_raw = request.form.get("sla_target_percentage", "").strip()
    if target_raw:
        try:
            target = int(target_raw)
        except ValueError:
            flash("Enter a whole-number SLA compliance target.")
            return redirect(url_for("complaints.list_complaints", view="settings"))
        if not 1 <= target <= 100:
            flash("The SLA compliance target must be between 1% and 100%.")
            return redirect(url_for("complaints.list_complaints", view="settings"))
    else:
        target = _sla_target()

    now = _utcnow()
    campus_settings.update_one(
        {"key": "complaint_sla_hours"},
        {"$set": {"value": values, "updated_at": now}},
        upsert=True,
    )
    campus_settings.update_one(
        {"key": "complaint_sla_target_percentage"},
        {"$set": {"value": target, "updated_at": now}},
        upsert=True,
    )
    log_action(
        g.current_user["_id"],
        "update_complaint_sla",
        "complaints",
        "campus_settings",
        details={"sla_hours": values, "sla_target_percentage": target},
    )
    flash("SLA targets saved. They apply to new complaints and assignments.")
    return redirect(url_for("complaints.list_complaints", view="settings"))


@complaints_bp.route("/<complaint_id>/work", methods=["POST"])
@roles_required(MAINTENANCE)
def update_work(complaint_id):
    complaint_oid = _as_oid_or_400(complaint_id)
    complaint = complaints.find_one({"_id": complaint_oid})
    if not complaint:
        abort(404)
    action = request.form.get("action", "").strip()
    if action == "claim":
        if complaint.get("status") != "OPEN" or _assigned_to(complaint) is not None:
            abort(409)
    elif str(_assigned_to(complaint)) != str(g.current_user["_id"]):
        abort(403)

    note = request.form.get("note", "").strip()
    try:
        new_status, update_type = _work_transition(action, complaint.get("status", "OPEN"))
        if action in ("note", "resolve", "hold") and not note:
            raise ComplaintValidationError("Add a short progress note.")
        photo_records = []
        photo_paths = []
        if action == "resolve":
            photo_records, photo_paths = _save_photos(
                complaint_oid,
                g.current_user["_id"],
                [request.files.get("after_photo")],
                "AFTER",
                required=True,
                max_count=1,
            )
    except ComplaintValidationError as error:
        flash(str(error))
        return redirect(url_for("complaints.list_complaints"))

    now = _utcnow()
    update_doc = {
        "_id": ObjectId(),
        "complaint_id": complaint_oid,
        "actor_id": g.current_user["_id"],
        "type": update_type,
        "note": note or {
            "claim": "Claimed and started work.",
            "start": "Started work.",
            "resume": "Resumed work.",
        }[action],
        "created_at": now,
    }
    try:
        if photo_records:
            complaint_photos.insert_many(photo_records)
        complaint_updates.insert_one(update_doc)
        update_filter = {
            "_id": complaint_oid,
            "status": complaint.get("status", "OPEN"),
        }
        fields = {
            "status": new_status,
            "updated_at": now,
            **({"resolved_at": now} if action == "resolve" else {}),
            **({"on_hold_at": now} if action == "hold" else {}),
            **({"resumed_at": now} if action == "resume" else {}),
            **({
                "assigned_to": g.current_user["_id"],
                "assignedTo": g.current_user["_id"],
                "started_at": now,
            } if action == "claim" else {}),
        }
        if action == "claim":
            update_filter.update(_unassigned_query())
        changed = complaints.update_one(
            update_filter,
            {"$set": fields},
        )
        if changed.modified_count != 1:
            raise WorkflowConflict()
    except WorkflowConflict:
        complaint_updates.delete_one({"_id": update_doc["_id"]})
        _remove_photo_records(photo_records, photo_paths)
        abort(409)
    except Exception:
        complaint_updates.delete_one({"_id": update_doc["_id"]})
        _remove_photo_records(photo_records, photo_paths)
        raise

    log_action(g.current_user["_id"], f"{action}_complaint", "complaints", "complaints", complaint_oid)
    if action in ("claim", "start", "note", "hold", "resume", "resolve"):
        _notify(
            [complaint.get("reporter_id")],
            "Complaint update",
            f"Maintenance updated your complaint: {new_status.replace('_', ' ').lower()}.",
            complaint_oid,
        )
    flash("Complaint progress saved.")
    next_status = "FINISHED" if action == "resolve" else "IN_PROGRESS"
    return redirect(url_for("complaints.list_complaints", view="assigned", status=next_status))


@complaints_bp.route("/<complaint_id>/feedback", methods=["POST"])
@roles_required(*ALL_ROLES)
def complaint_feedback(complaint_id):
    complaint_oid = _as_oid_or_400(complaint_id)
    complaint = complaints.find_one({"_id": complaint_oid})
    if not complaint:
        abort(404)
    if complaint.get("reporter_id") != g.current_user["_id"]:
        abort(403)

    action = request.form.get("action", "").strip()
    note = request.form.get("note", "").strip()
    try:
        new_status, update_type = _feedback_transition(action, complaint.get("status", "OPEN"))
    except ComplaintValidationError as error:
        flash(str(error))
        return redirect(url_for("complaints.list_complaints"))

    now = _utcnow()
    if action == "reopen" and complaint.get("auto_closed_at"):
        flash("This complaint was automatically closed after the feedback window ended.")
        return redirect(url_for("complaints.list_complaints"))
    resolved_at = complaint.get("resolved_at")
    if isinstance(resolved_at, datetime):
        if resolved_at.tzinfo is None:
            resolved_at = resolved_at.replace(tzinfo=timezone.utc)
        if now > resolved_at + REPORTER_RESPONSE_WINDOW:
            flash("The three-day feedback window has ended.")
            return redirect(url_for("complaints.list_complaints"))
    update = {
        "_id": ObjectId(),
        "complaint_id": complaint_oid,
        "actor_id": g.current_user["_id"],
        "type": update_type,
        "note": note or None,
        "created_at": now,
    }
    fields = {"status": new_status, "updated_at": now}
    unset = {}
    if action == "close":
        fields["closed_at"] = now
    else:
        fields["reopened_at"] = now
        unset = {"assigned_to": "", "assignedTo": "", "assignee_id": "", "resolved_at": "", "closed_at": ""}
    change = {"$set": fields}
    if unset:
        change["$unset"] = unset
    result = complaints.update_one(
        {"_id": complaint_oid, "status": complaint.get("status", "OPEN")},
        change,
    )
    if result.modified_count != 1:
        abort(409)
    complaint_updates.insert_one(update)
    log_action(g.current_user["_id"], f"{action}_complaint", "complaints", "complaints", complaint_oid)
    if action == "close":
        _notify([_assigned_to(complaint)], "Complaint closed", "The reporter confirmed that the issue is fixed.", complaint_oid)
    else:
        _notify(_admins(), "Complaint reopened", "A reporter reopened a complaint; it needs reassignment.", complaint_oid)
    flash("Complaint closed." if action == "close" else "Complaint reopened for review.")
    return redirect(url_for("complaints.list_complaints"))


@complaints_bp.route("/<complaint_id>/withdraw", methods=["POST"])
@roles_required(*ALL_ROLES)
def withdraw_complaint(complaint_id):
    complaint_oid = _as_oid_or_400(complaint_id)
    user = g.current_user
    complaint = complaints.find_one({"_id": complaint_oid})
    if not complaint or complaint.get("reporter_id") != user["_id"]:
        abort(404)
    if complaint.get("status") != "OPEN" or _assigned_to(complaint) is not None:
        flash("This complaint can no longer be deleted because processing has begun.")
        return redirect(url_for("complaints.list_complaints", view="mine"))

    now = _utcnow()
    result = complaints.update_one(
        _and_query(
            {"_id": complaint_oid, "reporter_id": user["_id"], "status": "OPEN"},
            _unassigned_query(),
        ),
        {"$set": {
            "status": "WITHDRAWN",
            "withdrawn_at": now,
            "withdrawn_by": user["_id"],
            "updated_at": now,
        }},
    )
    if result.matched_count != 1:
        flash("This complaint can no longer be deleted because processing has begun.")
        return redirect(url_for("complaints.list_complaints", view="mine"))

    complaint_updates.insert_one({
        "_id": ObjectId(),
        "complaint_id": complaint_oid,
        "actor_id": user["_id"],
        "type": "WITHDRAWN",
        "note": "Reporter removed the complaint before work began.",
        "created_at": now,
    })
    log_action(user["_id"], "withdraw_complaint", "complaints", "complaints", complaint_oid)
    recipients = [admin_id for admin_id in _admins() if str(admin_id) != str(user["_id"])]
    _notify(
        recipients,
        "Complaint withdrawn",
        "A requester withdrew an unassigned complaint.",
        complaint_oid,
    )
    flash("Complaint removed from active reports. Its history is retained.")
    return redirect(url_for("complaints.list_complaints", view="mine"))


@complaints_bp.route("/<complaint_id>/comments", methods=["POST"])
@roles_required(*ALL_ROLES)
def add_comment(complaint_id):
    complaint_oid = _as_oid_or_400(complaint_id)
    complaint = complaints.find_one({"_id": complaint_oid})
    if not complaint:
        abort(404)
    if not _can_view(g.current_user, complaint):
        abort(404)
    if complaint.get("status") == "WITHDRAWN":
        flash("Withdrawn complaints cannot receive new comments.")
        return redirect(url_for("complaints.list_complaints", view="mine"))
    note = request.form.get("note", "").strip()
    if not note or len(note) > 1000:
        flash("Enter a comment of up to 1,000 characters.")
        return redirect(url_for("complaints.list_complaints"))

    now = _utcnow()
    complaint_updates.insert_one({
        "_id": ObjectId(),
        "complaint_id": complaint_oid,
        "actor_id": g.current_user["_id"],
        "type": "COMMENT",
        "note": note,
        "created_at": now,
    })
    complaints.update_one({"_id": complaint_oid}, {"$set": {"updated_at": now}})
    log_action(g.current_user["_id"], "comment_on_complaint", "complaints", "complaints", complaint_oid)

    recipients = [complaint.get("reporter_id"), _assigned_to(complaint)] + _admins()
    department_id = complaint.get("department_id")
    if department_id:
        recipients.extend(
            person["_id"]
            for person in users.find(
                {"role": HOD, "department_id": department_id, "is_active": True},
                {"_id": 1},
            )
        )
    recipients = [recipient for recipient in recipients if str(recipient) != str(g.current_user["_id"])]
    _notify(recipients, "Complaint comment added", "A comment was added to a complaint you can access.", complaint_oid)
    flash("Comment added.")
    return redirect(url_for("complaints.list_complaints"))


@complaints_bp.route("/photos/<photo_id>")
@roles_required(*ALL_ROLES)
def serve_photo(photo_id):
    photo_oid = _as_oid_or_400(photo_id)
    photo = complaint_photos.find_one({"_id": photo_oid})
    if not photo:
        abort(404)
    complaint = complaints.find_one({"_id": photo.get("complaint_id")})
    if not complaint or not _can_view(g.current_user, complaint):
        abort(404)
    root = UPLOAD_ROOT.resolve()
    path = (root / photo.get("file_path", "")).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        abort(404)
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype=photo.get("mime_type"), conditional=True)


@complaints_bp.route("/reports")
@roles_required(*ASSIGNERS)
def reports():
    return redirect(url_for("complaints.list_complaints", view="reports"))


@complaints_bp.route("/location-suggestions")
@roles_required(*ALL_ROLES)
def location_suggestions():
    if g.current_user["role"] == MAINTENANCE:
        abort(403)

    field = request.args.get("field", "").strip()
    if field not in {"building", "floor", "room", "asset"}:
        abort(400, description="Choose a valid classroom location field.")

    query_text = request.args.get("q", "").strip()[:80]
    pattern = re.escape(query_text)
    building = request.args.get("building", "").strip()[:100]
    floor = request.args.get("floor", "").strip()[:40]
    room = request.args.get("room", "").strip()[:80]
    query = {}

    if field != "building" and building:
        query["building"] = {
            "$regex": f"^{re.escape(building)}$",
            "$options": "i",
        }

    if field in {"room", "asset"} and floor:
        floor_number = re.search(r"-?\d+(?:\.\d+)?", floor)
        if floor_number:
            numeric_floor = float(floor_number.group())
            query["floor"] = (
                int(numeric_floor) if numeric_floor.is_integer() else numeric_floor
            )

    if field == "building":
        if pattern:
            query["building"] = {"$regex": pattern, "$options": "i"}
        values = classrooms.distinct("building", query)
        items = [
            {"value": value, "label": value}
            for value in sorted({
                value.strip() for value in values
                if isinstance(value, str) and value.strip()
            }, key=str.casefold)[:40]
        ]
    elif field == "floor":
        values = classrooms.distinct("floor", query)
        floor_options = set()
        for value in values:
            if value is None or not str(value).strip():
                continue
            text = str(value).strip()
            try:
                number = float(text)
            except ValueError:
                option = text if "floor" in text.casefold() else f"Floor {text}"
            else:
                if number.is_integer():
                    floor_number = int(number)
                    suffix = (
                        "th" if 10 <= floor_number % 100 <= 20 else
                        {1: "st", 2: "nd", 3: "rd"}.get(floor_number % 10, "th")
                    )
                    option = f"{floor_number}{suffix} Floor"
                else:
                    option = f"Floor {text}"
            if not query_text or query_text.casefold() in option.casefold():
                floor_options.add(option)
        items = [
            {"value": value, "label": value}
            for value in sorted(floor_options, key=str.casefold)[:40]
        ]
    elif field == "room":
        if pattern:
            query["$or"] = [
                {"room_code": {"$regex": pattern, "$options": "i"}},
                {"room_name": {"$regex": pattern, "$options": "i"}},
            ]
        rows = classrooms.find(
            query,
            {"room_code": 1, "room_name": 1, "building": 1, "floor": 1},
        ).limit(40)
        items = []
        seen = set()
        for row in rows:
            value = str(row.get("room_code") or row.get("room_name") or "").strip()
            if not value or value.casefold() in seen:
                continue
            seen.add(value.casefold())
            label_parts = [
                str(part).strip()
                for part in (row.get("room_code"), row.get("room_name"))
                if part and str(part).strip()
            ]
            location_parts = [
                str(part).strip()
                for part in (row.get("building"), row.get("floor"))
                if part is not None and str(part).strip()
            ]
            label = " — ".join(label_parts)
            if location_parts:
                label += f" ({', '.join(location_parts)})"
            items.append({"value": value, "label": label or value})
    else:
        if room:
            room_pattern = f"^{re.escape(room)}$"
            query["$or"] = [
                {"room_code": {"$regex": room_pattern, "$options": "i"}},
                {"room_name": {"$regex": room_pattern, "$options": "i"}},
            ]
        if pattern:
            query["facilities"] = {"$regex": pattern, "$options": "i"}
        values = classrooms.distinct("facilities", query)
        items = [
            {"value": value, "label": value}
            for value in sorted({
                value.strip() for value in values
                if isinstance(value, str) and value.strip()
            }, key=str.casefold)[:40]
        ]

    return jsonify({"items": items})


@complaints_bp.route("/filter-options")
@roles_required(*ALL_ROLES)
def filter_options():
    user = g.current_user
    can_assign = user["role"] in ASSIGNERS
    can_manage = user["role"] in MANAGERS

    categories = list(complaint_categories.find({"is_active": {"$ne": False}}).sort("name", 1))
    categories_data = [{"id": str(cat["_id"]), "name": cat["name"]} for cat in categories]

    maintenance_users = []
    if can_assign:
        maintenance_users = [
            {"id": str(person["_id"]), "name": person.get("name", "")}
            for person in users.find(
                {"role": MAINTENANCE, "is_active": True},
                {"_id": 1, "name": 1},
            ).sort("name", 1)
        ]

    dept_list = []
    if can_manage:
        dept_list = [
            {"id": str(dept["_id"]), "name": dept.get("name", "")}
            for dept in departments.find({}, {"_id": 1, "name": 1}).sort("name", 1)
        ]

    scope = _visible_query(user)
    buildings_raw = complaints.distinct("location_details.building", scope)
    buildings = sorted([b for b in buildings_raw if isinstance(b, str) and b.strip()])[:100]
    floors_raw = complaints.distinct("location_details.floor", scope)
    floors = sorted([f for f in floors_raw if isinstance(f, str) and f.strip()])[:100]

    return jsonify({
        "categories": categories_data,
        "maintenance_users": maintenance_users,
        "departments": dept_list,
        "buildings": buildings,
        "floors": floors,
        "priorities": list(PRIORITIES),
        "statuses": list(DIRECTORY_STATUSES),
    })


@complaints_bp.route("/dashboard-data")
@roles_required(*ASSIGNERS)
def dashboard_data():
    user = g.current_user
    categories = list(complaint_categories.find({"is_active": {"$ne": False}}).sort("name", 1))
    stats = _dashboard_stats(user)
    trend_days = request.args.get("trend_days", 14)
    analytics = _overview_analytics(user, categories, trend_days)
    report_scope = _visible_query(user) if user["role"] == HOD else {}
    reports_data = _report_data(categories, report_scope)
    return jsonify({
        "stats": {k: v for k, v in stats.items() if isinstance(v, (int, float, type(None)))},
        "analytics": {
            "trend_days": analytics["trend_days"],
            "trend_series": analytics["trend_series"],
            "trend_labels": analytics["trend_labels"],
            "categories": analytics["categories"],
            "sla": analytics["sla"],
            "recent": [
                {
                    "id": str(row["_id"]),
                    "complaint_no": row.get("complaint_no", ""),
                    "title": row.get("title", ""),
                    "category_name": row.get("category_name", ""),
                    "location_label": row.get("location_label", ""),
                    "priority": row.get("priority", "MEDIUM"),
                    "status": row.get("status", "OPEN"),
                    "assignee_name": row.get("assignee_name", "Unassigned"),
                    "reporter_name": row.get("reporter_name", ""),
                    "created_at": row["created_at"].isoformat() if isinstance(row.get("created_at"), datetime) else None,
                }
                for row in analytics.get("recent", [])
            ],
        },
        "reports": {
            "resolved_count": reports_data["resolved_count"],
            "average_resolution_hours": reports_data["average_resolution_hours"],
            "open_by_category": reports_data["open_by_category"],
        },
    })
