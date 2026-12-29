import base64
import hashlib
import hmac
import math
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import qrcode
from pymongo.errors import DuplicateKeyError
from qrcode.image.svg import SvgPathImage

from database import (
    campus_settings,
    departments,
    gate_pass_approver_assignments,
    gate_pass_settings,
    gate_passes,
    gate_scans,
    gate_verification_attempts,
    geofences,
    to_oid,
    users,
)
from services.audit import log_action
from services.geofence import point_in_polygon
from services.notifications import create_notification

ACTIVE_STATUSES = (
    "PENDING_MENTOR", "PENDING_FACULTY", "PENDING_HOD",
    "PENDING_ADMIN", "PENDING", "APPROVED", "OUT", "EXITED", "OVERDUE",
)
APPROVAL_STATUSES = {
    "MENTOR": "PENDING_MENTOR",
    "FACULTY": "PENDING_FACULTY",
    "HOD": "PENDING_HOD",
    "CAMPUS_ADMIN": "PENDING_ADMIN",
}
CONFIGURABLE_APPROVAL_LEVELS = ("FACULTY", "HOD", "CAMPUS_ADMIN")
DEFAULT_SETTINGS = {
    "moduleEnabled": True,
    "applicationsEnabled": True,
    "maxAdvanceDays": 365,
    "workflowVersion": 1,
    "policyVersion": 1,
    "notificationEvents": {
        "new_request": True,
        "pending_approval": True,
        "decision": True,
        "movement": True,
        "return_reminder": True,
        "overdue_return": True,
        "verification_failure": True,
    },
    "approvalWorkflow": ["FACULTY", "HOD"],
    "lateReturnThresholds": [
        {"maxMinutes": 0, "classification": "ON_TIME"},
        {"maxMinutes": 10, "classification": "MINOR_DELAY"},
        {"maxMinutes": 20, "classification": "MODERATE_DELAY"},
        {"maxMinutes": 30, "classification": "MAJOR_DELAY"},
        {"maxMinutes": 2147483647, "classification": "SEVERE_DELAY"},
    ],
    "maxGpsAccuracyMeters": 100,
    "returnQrValidityDays": 30,
    "maxPassHours": 72,
    "earlyExitMinutes": 15,
    "graceMinutes": 0,
    "requireGateGeofence": False,
    "minTripSeconds": 60,
    "reasonTypes": [
        "Medical", "Home visit", "Personal / Shopping",
        "Internship / Interview", "Event / Competition", "Other",
    ],
}
ADMIN_ROLES = {"super_admin", "campus_admin"}
MINUTE = 60


class GatePassError(ValueError):
    def __init__(self, message, status=422, code="validation_error", pass_id=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.pass_id = str(pass_id) if pass_id is not None else None


def _now():
    return datetime.now(timezone.utc)


def _value(document, *keys, default=None):
    if not document:
        return default
    for key in keys:
        if key in document and document[key] is not None:
            return document[key]
    return default


def _safe_oid(value):
    if value is None:
        return None
    try:
        return to_oid(str(value))
    except ValueError:
        return None


def _role(user):
    role = str(_value(user, "role", "roleName", default="")).strip().lower()
    return {"faculty": "faculty_staff", "admin": "super_admin"}.get(role, role)


def _is_active(user):
    status = _value(user, "status")
    if isinstance(status, str):
        return status.upper() == "ACTIVE"
    return bool(_value(user, "is_active", "isActive", default=False))


def _profile(user):
    value = _value(user, "studentProfile", "student_profile", default={})
    if not isinstance(value, dict):
        value = {}
    merged = dict(value)
    if not merged.get("roll_no") and user.get("roll_no"):
        merged["roll_no"] = user["roll_no"]
    if not merged.get("name") and user.get("name"):
        merged["name"] = user["name"]
    if not merged.get("department") and user.get("department_id"):
        merged["department"] = user["department_id"]
    return merged

def _settings():
    stored = gate_pass_settings.find_one({"_id": "gatepass"}) or {}
    settings = {**DEFAULT_SETTINGS, **stored}
    workflow = settings.get("approvalWorkflow")
    if not isinstance(workflow, list) or not workflow or any(
        level not in APPROVAL_STATUSES for level in workflow
    ):
        raise RuntimeError("GatePass approval workflow configuration is invalid.")
    normalized_workflow = []
    for level in workflow:
        level = "FACULTY" if level == "MENTOR" else level
        if level not in normalized_workflow:
            normalized_workflow.append(level)
    settings["approvalWorkflow"] = normalized_workflow
    reasons = settings.get("reasonTypes")
    if not isinstance(reasons, list) or not reasons or any(
        not isinstance(reason, str) or not reason.strip() for reason in reasons
    ):
        raise RuntimeError("GatePass reason type configuration is invalid.")
    if not isinstance(settings.get("moduleEnabled"), bool) or not isinstance(
        settings.get("applicationsEnabled"), bool
    ):
        raise RuntimeError("GatePass module policy configuration is invalid.")
    try:
        settings["maxAdvanceDays"] = int(settings["maxAdvanceDays"])
    except (TypeError, ValueError):
        raise RuntimeError("GatePass advance booking policy is invalid.")
    if not 0 <= settings["maxAdvanceDays"] <= 730:
        raise RuntimeError("GatePass advance booking policy is outside the allowed range.")
    notification_events = settings.get("notificationEvents", {})
    if not isinstance(notification_events, dict) or any(
        not isinstance(value, bool) for value in notification_events.values()
    ):
        raise RuntimeError("GatePass notification policy configuration is invalid.")
    return settings


def settings_for_ui():
    settings = _settings()
    return {
        "approval_workflow": settings["approvalWorkflow"],
        "late_return_thresholds": settings["lateReturnThresholds"],
        "max_gps_accuracy_m": settings["maxGpsAccuracyMeters"],
        "return_qr_validity_days": settings["returnQrValidityDays"],
        "max_pass_hours": settings["maxPassHours"],
        "early_exit_minutes": settings["earlyExitMinutes"],
        "grace_minutes": settings["graceMinutes"],
        "require_gate_geofence": settings["requireGateGeofence"],
        "min_trip_seconds": settings["minTripSeconds"],
        "reason_types": settings["reasonTypes"],
        "module_enabled": settings["moduleEnabled"],
        "applications_enabled": settings["applicationsEnabled"],
        "max_advance_days": settings["maxAdvanceDays"],
        "workflow_version": settings.get("workflowVersion", 1),
        "policy_version": settings.get("policyVersion", 1),
        "notification_events": settings.get("notificationEvents", {}),
    }


def student_profile_for_ui(user):
    profile = _profile(user)
    department_id = _value(user, "departmentId", "department_id")
    department = departments.find_one({"_id": _safe_oid(department_id)}, {"name": 1}) if department_id else None
    return {
        "name": _value(user, "name", default=""),
        "email": _value(user, "email", default=""),
        "reg_no": _value(profile, "rollNo", "roll_no", default=""),
        "department": _value(department, "name", default=_value(user, "department", default="")),
        "year": _value(profile, "year", default=""),
        "phone": _value(user, "phone", default=""),
    }


def request_form_defaults():
    local_now = _now().astimezone(ZoneInfo(current_app_timezone()))
    rounded_minute = ((local_now.minute + 4) // 5) * 5
    departure = local_now.replace(second=0, microsecond=0)
    if rounded_minute == 60:
        departure = (departure + timedelta(hours=1)).replace(minute=0)
    else:
        departure = departure.replace(minute=rounded_minute)
    expected_return = departure + timedelta(hours=1)
    return {
        "departure_date": departure.strftime("%d-%m-%Y"),
        "departure_time": departure.strftime("%H:%M"),
        "return_date": expected_return.strftime("%d-%m-%Y"),
        "return_time": expected_return.strftime("%H:%M"),
    }


def _parse_datetime(value, label):
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            raise GatePassError(f"Enter a valid {label}.")
    if parsed.tzinfo is None and isinstance(value, datetime):
        parsed = parsed.replace(tzinfo=timezone.utc)
    elif parsed.tzinfo is None:
        parsed = parsed.replace(
            tzinfo=ZoneInfo(current_app_timezone())
        )
    return parsed.astimezone(timezone.utc)


def _parse_request_datetime(body, date_field, time_field, legacy_field, label):
    legacy_value = body.get(legacy_field)
    if legacy_value:
        return _parse_datetime(legacy_value, label)

    date_value = str(body.get(date_field) or "").strip()
    time_value = str(body.get(time_field) or "").strip()
    try:
        try:
            local_date = datetime.strptime(date_value, "%d-%m-%Y").date()
        except ValueError:
            local_date = datetime.strptime(date_value, "%d/%m/%Y").date()
        local_time = datetime.strptime(time_value, "%H:%M").time()
    except ValueError:
        raise GatePassError(f"Enter a valid {label}.")
    local_datetime = datetime.combine(
        local_date,
        local_time,
        tzinfo=ZoneInfo(current_app_timezone()),
    )
    return local_datetime.astimezone(timezone.utc)


def _destination_location(body):
    latitude = str(body.get("destination_lat") or "").strip()
    longitude = str(body.get("destination_lng") or "").strip()
    if not latitude and not longitude:
        return None
    if not latitude or not longitude:
        raise GatePassError("Choose a complete map location or clear the pin.")
    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        raise GatePassError("The selected map coordinates are invalid.")
    if (
        not math.isfinite(latitude) or not -90 <= latitude <= 90
        or not math.isfinite(longitude) or not -180 <= longitude <= 180
    ):
        raise GatePassError("The selected map coordinates are outside the allowed range.")
    provider = str(body.get("destination_provider") or "openstreetmap").strip().lower()
    if provider not in {"google_maps", "openstreetmap"}:
        raise GatePassError("The selected map provider is invalid.")
    return {
        "lat": latitude,
        "lng": longitude,
        "provider": provider,
    }


def _parse_datetime_filter(value, label, end_of_day=False):
    value = str(value).strip()
    if end_of_day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        value += "T23:59:59.999999"
    return _parse_datetime(value, label)


def _pass_times(document, settings=None):
    created = _value(document, "createdAt", "created_at")
    if not created:
        created = _now()
    else:
        created = _parse_datetime(created, "submission timestamp")
    departure_value = _value(document, "outTime", "out_time")
    return_value = _value(document, "expectedReturn", "expected_return")
    departure = _parse_stored_time(departure_value, created, "departure")
    if return_value is None:
        settings = settings or _settings()
        expected_return = departure + timedelta(hours=int(settings["maxPassHours"]))
    else:
        expected_return = _parse_stored_time(return_value, departure, "expected return")
    if (
        isinstance(return_value, str)
        and re.fullmatch(r"\d{1,2}:\d{2}", return_value.strip())
        and expected_return <= departure
    ):
        expected_return += timedelta(days=1)
    return departure, expected_return


def _parse_stored_time(value, fallback, label):
    try:
        return _parse_datetime(value, label)
    except GatePassError:
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value.strip()):
            raise
        local_zone = ZoneInfo(current_app_timezone())
        local_date = fallback.astimezone(local_zone).date()
        try:
            local_time = datetime.strptime(value.strip(), "%H:%M").time()
        except ValueError:
            raise GatePassError(f"Enter a valid {label}.")
        return datetime.combine(local_date, local_time, tzinfo=local_zone).astimezone(timezone.utc)


def current_app_timezone():
    from flask import current_app

    return current_app.config.get("CAMPUS_TIMEZONE", "Asia/Kolkata")


def _iso(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return value


def _display_time(value):
    if value is None:
        return ""
    try:
        parsed = _parse_datetime(value, "timestamp")
    except GatePassError:
        return str(value)
    return parsed.astimezone(ZoneInfo(current_app_timezone())).strftime("%d-%m-%Y, %I:%M %p")


def _status(document):
    status = str(_value(document, "status", default="UNKNOWN")).upper()
    if status == "EXITED":
        return "OUT"
    if status == "RETURNED":
        return "CLOSED"
    if status == "PENDING":
        stage = str(_value(document, "approvalStage", "approval_stage", default="HOD")).upper()
        return APPROVAL_STATUSES.get(stage, "PENDING_HOD")
    return status


def _and_query(*clauses):
    items = [clause for clause in clauses if clause]
    if not items:
        return {}
    if len(items) == 1:
        return items[0]
    return {"$and": items}


def _role_user_query(role_names):
    names = {str(name) for role in role_names for name in (role, role.upper())}
    return {"$or": [
        {"role": {"$in": sorted(names)}},
        {"roleName": {"$in": sorted(names)}},
    ]}


def _active_role_users(role_names, query=None):
    candidates = list(users.find(_and_query(_role_user_query(role_names), query or {})))
    return [candidate for candidate in candidates if _is_active(candidate)]


def _user_by_id(user_id, expected_roles):
    oid = _safe_oid(user_id)
    if oid is None:
        return None
    candidate = users.find_one({"_id": oid})
    return candidate if candidate and _is_active(candidate) and _role(candidate) in expected_roles else None


def _resolve_approvers(user, settings, reason_type=None):
    department_id = _value(user, "departmentId", "department_id")
    if not department_id:
        raise GatePassError(
            "A department must be assigned to your COREX account before requesting a pass.",
            409,
            "department_required",
        )
    department_oid = _safe_oid(department_id)
    if department_oid is None:
        raise GatePassError(
            "Your COREX department assignment is invalid. Ask an administrator to correct it.",
            409,
            "invalid_department",
        )
    stages = []
    profile = _profile(user)
    for level in settings["approvalWorkflow"]:
        approver = None
        configured_assignment = None
        categories = [reason_type, "all"] if reason_type else ["all"]
        for category in categories:
            if not category:
                continue
            configured_assignment = gate_pass_approver_assignments.find_one({
                "department_id": department_oid,
                "level": {"$in": [level, "MENTOR"]} if level == "FACULTY" else level,
                "category": category,
                "active": True,
            })
            if configured_assignment:
                break
        if configured_assignment:
            expected_roles = {
                "MENTOR": {"faculty_staff"},
                "FACULTY": {"faculty_staff"},
                "HOD": {"hod"},
                "CAMPUS_ADMIN": {"campus_admin", "super_admin"},
            }[level]
            approver = _user_by_id(
                configured_assignment.get("user_id"),
                expected_roles,
            )
        if level in ("MENTOR", "FACULTY"):
            faculty_id = _value(
                profile, "facultyId", "faculty_id", "mentorId", "mentor_id"
            ) or _value(
                user, "facultyId", "faculty_id", "mentorId", "mentor_id"
            )
            if not approver and faculty_id:
                approver = _user_by_id(faculty_id, {"faculty_staff"})
            if not approver:
                raise GatePassError(
                    "An active Faculty account must be assigned to your student profile or department/category.",
                    409,
                    "faculty_not_configured",
                )
        elif level == "HOD":
            department = departments.find_one({"_id": department_oid}) if department_oid else None
            hod_id = _value(department, "hodUserId", "hod_user_id")
            if not approver and hod_id:
                approver = _user_by_id(hod_id, {"hod"})
            if not approver and department_oid:
                approvers = _active_role_users(
                    {"hod"},
                    {"$or": [
                        {"departmentId": department_oid},
                        {"department_id": department_oid},
                        {"departmentId": str(department_oid)},
                        {"department_id": str(department_oid)},
                    ]},
                )
                approver = approvers[0] if approvers else None
            if not approver:
                raise GatePassError(
                    "No active HOD is configured for your department.",
                    409,
                    "hod_not_configured",
                )
        elif level == "CAMPUS_ADMIN":
            if not approver:
                approvers = _active_role_users({"campus_admin", "super_admin"})
                approver = approvers[0] if approvers else None
            if not approver:
                raise GatePassError(
                    "No active campus administrator is configured for pass approval.",
                    409,
                    "admin_not_configured",
                )
        if approver is None:
            raise RuntimeError(f"No approver could be resolved for workflow stage {level}.")
        stages.append({"level": level, "approverId": approver["_id"]})
    return department_oid, stages


def _secret_key():
    from flask import current_app

    configured = current_app.config.get("GATE_PASS_QR_SECRET") or current_app.config.get("SECRET_KEY")
    if not isinstance(configured, str) or len(configured.encode("utf-8")) < 32:
        raise RuntimeError("Configure GATE_PASS_QR_SECRET or a SECRET_KEY of at least 32 bytes.")
    return configured.encode("utf-8")


def _notify(event, recipient_id, title, message, module, reference_id=None, target_url=None):
    settings = _settings()
    if settings.get("notificationEvents", {}).get(event, True) is False:
        return None
    return create_notification(
        recipient_id,
        title,
        message,
        module,
        reference_id,
        target_url,
    )


def record_verification_attempt(
    user,
    *,
    success,
    reason,
    token=None,
    pass_no=None,
    document=None,
    method="MANUAL",
):
    token_value = str(token or "").strip()
    student_id = _value(document, "studentId", "student_id")
    department_id = _value(document, "departmentId", "department_id")
    campus_id = _value(user, "campusId", "campus_id")
    if not campus_id and document:
        campus_id = _value(document, "campusId", "campus_id")
    record = {
        "actor_id": user["_id"],
        "pass_id": _value(document, "_id"),
        "pass_no": str(pass_no or _value(document, "passNo", "pass_no", default=""))[:60] or None,
        "student_id": student_id,
        "department_id": department_id,
        "campus_id": campus_id,
        "success": bool(success),
        "reason": str(reason or "")[:120],
        "method": str(method or "MANUAL").upper()[:20],
        "token_fingerprint": hashlib.sha256(token_value.encode("utf-8")).hexdigest() if token_value else None,
        "created_at": _now(),
    }
    return gate_verification_attempts.insert_one(record).inserted_id


def _qr_token(pass_id, nonce, kind):
    message = f"corex-gate-pass-v1:{pass_id}:{nonce}:{kind}".encode("utf-8")
    digest = hmac.new(_secret_key(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _qr_hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _prepare_qr(pass_id, expected_return, settings):
    nonce = secrets.token_urlsafe(24)
    exit_token = _qr_token(str(pass_id), nonce, "exit")
    return_token = _qr_token(str(pass_id), nonce, "return")
    return {
        "qrNonce": nonce,
        "exitQrTokenHash": _qr_hash(exit_token),
        "returnQrTokenHash": _qr_hash(return_token),
        "exitQrExpiresAt": expected_return,
        "returnQrExpiresAt": expected_return + timedelta(
            days=int(settings["returnQrValidityDays"])
        ),
    }


def _expire_approved_pass(document, actor_id, settings):
    if _status(document) != "APPROVED":
        return False
    _, expected_return = _pass_times(document, settings)
    now = _now()
    if now <= expected_return:
        return False
    changed = gate_passes.update_one(
        {"_id": document["_id"], "status": _value(document, "status")},
        {
            "$set": {"status": "EXPIRED", "updatedAt": now},
            "$unset": {
                "activeKey": "",
                "approvalStage": "",
                "qrNonce": "",
                "exitQrTokenHash": "",
                "returnQrTokenHash": "",
                "exitQrExpiresAt": "",
                "returnQrExpiresAt": "",
            },
        },
    )
    if changed.matched_count != 1:
        return False
    student_id = _value(document, "studentId", "student_id")
    log_action(actor_id, "pass.expire", "gate_pass", "gate_passes", document["_id"])
    _notify(
        "overdue_return",
        student_id,
        "Gate pass expired",
        f"Pass {_value(document, 'passNo', 'pass_no', default='')} expired before an exit was recorded.",
        "gate_pass",
        document["_id"],
        f"/gate-pass/{document['_id']}",
    )
    return True


def _active_pass_message(document):
    if not document or _status(document) not in ACTIVE_STATUSES:
        return (
            "A pass record is blocking this request. Check Pending and Approved "
            "on your Dashboard; if it is not listed, contact Campus Admin."
        )
    status = _status(document)
    destination_view = "Pending" if status.startswith("PENDING") else "Approved"
    pass_no = _value(document, "passNo", "pass_no", default=str(document.get("_id", "")))
    return (
        f"You already have active pass {pass_no}. "
        f"Find it in your {destination_view} list on the Dashboard."
    )


def create_pass(user, body):
    if _role(user) != "student":
        raise GatePassError("Only students can request a gate pass.", 403, "forbidden")
    settings = _settings()
    if not settings.get("moduleEnabled", True):
        raise GatePassError("Gate Pass is temporarily unavailable.", 503, "module_disabled")
    if not settings.get("applicationsEnabled", True):
        raise GatePassError("Gate Pass applications are currently disabled.", 403, "applications_disabled")
    now = _now()
    departure = _parse_request_datetime(
        body, "departure_date", "departure_time", "from_time",
        "departure date and time",
    )
    expected_return = _parse_request_datetime(
        body, "return_date", "return_time", "to_time",
        "expected return date and time",
    )
    if departure < now:
        raise GatePassError("Departure cannot be in the past.")
    if departure > now + timedelta(days=int(settings["maxAdvanceDays"])):
        raise GatePassError(
            f"Requests can be submitted at most {settings['maxAdvanceDays']} days in advance."
        )
    if expected_return <= departure:
        raise GatePassError("Expected return must be after departure.")
    duration_hours = (expected_return - departure).total_seconds() / 3600
    if duration_hours > int(settings["maxPassHours"]):
        raise GatePassError(
            f"A pass can be at most {settings['maxPassHours']} hours long."
        )

    reason_type = str(body.get("reason_type") or "").strip()
    if reason_type not in settings["reasonTypes"]:
        raise GatePassError("Choose a valid reason for leaving.")
    description = str(body.get("reason") or "").strip()
    destination = str(body.get("destination") or "").strip()
    if not destination or len(destination) > 200:
        raise GatePassError("Destination is required and must be 200 characters or fewer.")
    destination_location = _destination_location(body)
    if not description or len(description) > 500:
        raise GatePassError("A reason is required and must be 500 characters or fewer.")

    student_id = user["_id"]
    active_query = _and_query(
        _pass_scope(user),
        {"status": {"$in": list(ACTIVE_STATUSES)}},
    )
    existing = gate_passes.find_one(active_query)
    if existing and _expire_approved_pass(existing, user["_id"], settings):
        existing = gate_passes.find_one(active_query)
    if existing:
        raise GatePassError(
            _active_pass_message(existing),
            409,
            "active_pass_exists",
            pass_id=existing["_id"],
        )

    department_id, approval_stages = _resolve_approvers(user, settings, reason_type)
    profile = _profile(user)
    document = {
        "studentId": student_id,
        "departmentId": department_id,
        "reason": description,
        "reasonType": reason_type,
        "description": description,
        "destination": destination,
        "destinationLocation": destination_location,
        "outTime": departure,
        "expectedReturn": expected_return,
        "status": APPROVAL_STATUSES[approval_stages[0]["level"]],
        "approvalStage": approval_stages[0]["level"],
        "approvalStages": approval_stages,
        "workflowVersion": int(settings.get("workflowVersion", 1)),
        "approvals": [],
        "movements": [],
        "activeKey": str(student_id),
        "lateReturn": False,
        "delayMinutes": 0,
        "createdAt": now,
        "updatedAt": now,
    }
    if _value(profile, "rollNo", "roll_no"):
        document["studentRegisterNo"] = _value(profile, "rollNo", "roll_no")
    if _value(profile, "year"):
        document["studentYear"] = _value(profile, "year")

    inserted_id = None
    for attempt in range(5):
        day = departure.astimezone(ZoneInfo(current_app_timezone())).strftime("%Y%m%d")
        document["passNo"] = f"GP-{day}-{secrets.token_hex(3).upper()}"
        try:
            inserted_id = gate_passes.insert_one(document).inserted_id
            break
        except DuplicateKeyError as error:
            if (error.details or {}).get("keyPattern", {}).get("activeKey"):
                existing = gate_passes.find_one(_pass_scope(user))
                raise GatePassError(
                    _active_pass_message(existing),
                    409,
                    "active_pass_exists",
                    pass_id=existing.get("_id") if existing else None,
                )
            if attempt == 4:
                raise GatePassError(
                    "A unique pass number could not be allocated. Please try again.",
                    409,
                    "pass_number_conflict",
                )
    if inserted_id is None:
        raise RuntimeError("GatePass request was not inserted.")

    stage = approval_stages[0]
    log_action(user["_id"], "pass.create", "gate_pass", "gate_passes", inserted_id)
    _notify(
        "new_request",
        stage["approverId"],
        "New gate pass request",
        f"{user.get('name', 'A student')} submitted a {reason_type.lower()} request to {destination}.",
        "gate_pass",
        inserted_id,
        f"/gate-pass/{inserted_id}",
    )
    _notify(
        "new_request",
        user["_id"],
        "Gate pass request submitted",
        f"Your request {document['passNo']} is waiting for {stage['level'].lower()} approval.",
        "gate_pass",
        inserted_id,
        f"/gate-pass/{inserted_id}",
    )
    return get_pass(inserted_id)


def _assigned_stage(document):
    approvals = _value(document, "approvals", default=[]) or []
    stages = _value(document, "approvalStages", "approval_stages", default=[]) or []
    if stages and len(approvals) < len(stages):
        return stages[len(approvals)]
    if not stages:
        legacy_pending_levels = {
            "PENDING_MENTOR": "MENTOR",
            "PENDING_FACULTY": "FACULTY",
            "PENDING_HOD": "HOD",
            "PENDING_ADMIN": "CAMPUS_ADMIN",
        }
        level = legacy_pending_levels.get(_status(document))
        if level:
            return {"level": level, "approverId": None}
    return None


def _is_assigned(document, user):
    role = _role(user)
    stage = _assigned_stage(document)
    stage_id = _value(stage, "approverId", "approver_id")
    if stage_id:
        return str(stage_id) == str(user["_id"])
    if role == "hod":
        user_department = _value(user, "departmentId", "department_id")
        pass_department = _value(document, "departmentId", "department_id")
        return user_department is not None and str(user_department) == str(pass_department)
    if role == "faculty_staff":
        student_id = _value(document, "studentId", "student_id")
        student = users.find_one({"_id": student_id}) if student_id else None
        profile = _profile(student)
        faculty_id = _value(
            profile, "facultyId", "faculty_id", "mentorId", "mentor_id"
        ) or _value(
            student, "facultyId", "faculty_id", "mentorId", "mentor_id"
        )
        return faculty_id is not None and str(faculty_id) == str(user["_id"])
    return False


def _pass_scope(user):
    role = _role(user)
    user_id = user["_id"]
    if role == "student":
        student_ids = [user_id, str(user_id)]
        return {"$or": [
            {"studentId": {"$in": student_ids}},
            {"student_id": {"$in": student_ids}},
        ]}
    if role == "hod":
        department_id = _value(user, "departmentId", "department_id")
        if not department_id:
            return {"_id": {"$exists": False}}
        return {"$or": [
            {"departmentId": department_id},
            {"department_id": department_id},
            {"departmentId": str(department_id)},
            {"department_id": str(department_id)},
        ]}
    if role == "faculty_staff":
        mentees = _faculty_student_ids(user)
        return {"$or": [
            {"approvalStages.approverId": user_id},
            {"approvalStages.approverId": str(user_id)},
            {"approval_stages.approver_id": user_id},
            {"approval_stages.approver_id": str(user_id)},
            {"studentId": {"$in": mentees}},
            {"student_id": {"$in": mentees}},
        ]}
    if role in ADMIN_ROLES:
        campus_id = _value(user, "campusId", "campus_id")
        if role == "campus_admin" and campus_id:
            campus_departments = list(departments.find({
                "$or": [{"campusId": campus_id}, {"campus_id": campus_id}]
            }, {"_id": 1}))
            department_ids = [item["_id"] for item in campus_departments]
            campus_students = list(users.find({
                "$or": [
                    {"campusId": campus_id},
                    {"campus_id": campus_id},
                    {"departmentId": {"$in": department_ids}},
                    {"department_id": {"$in": department_ids}},
                    {"departmentId": {"$in": [str(item) for item in department_ids]}},
                    {"department_id": {"$in": [str(item) for item in department_ids]}},
                ]
            }, {"_id": 1}))
            student_ids = [item["_id"] for item in campus_students]
            return {"$or": [
                {"campusId": campus_id},
                {"campus_id": campus_id},
                {"departmentId": {"$in": department_ids}},
                {"department_id": {"$in": department_ids}},
                {"departmentId": {"$in": [str(item) for item in department_ids]}},
                {"department_id": {"$in": [str(item) for item in department_ids]}},
                {"studentId": {"$in": student_ids}},
                {"student_id": {"$in": student_ids}},
            ]}
        return {}
    return {"_id": {"$exists": False}}


def _faculty_student_ids(user):
    user_id = user["_id"]
    students = users.find(
        {"$or": [
            {"studentProfile.facultyId": {"$in": [user_id, str(user_id)]}},
            {"student_profile.faculty_id": {"$in": [user_id, str(user_id)]}},
            {"facultyId": {"$in": [user_id, str(user_id)]}},
            {"faculty_id": {"$in": [user_id, str(user_id)]}},
            {"studentProfile.mentorId": {"$in": [user_id, str(user_id)]}},
            {"student_profile.mentor_id": {"$in": [user_id, str(user_id)]}},
            {"mentorId": {"$in": [user_id, str(user_id)]}},
            {"mentor_id": {"$in": [user_id, str(user_id)]}},
        ]},
        {"_id": 1},
    )
    return [student["_id"] for student in students]


def _status_filter(status):
    statuses = {
        "PENDING": {"$regex": "^PENDING"},
        "ACTIVE": {"$in": ["APPROVED", "OUT", "EXITED", "OVERDUE"]},
        "RETURNED": {"$in": ["CLOSED", "RETURNED"]},
        "COMPLETED": {"$in": ["CLOSED", "RETURNED"]},
        "OUT": {"$in": ["OUT", "EXITED", "OVERDUE"]},
        "OVERDUE": {"$in": ["OUT", "EXITED", "OVERDUE"]},
        "APPROVED": "APPROVED",
        "REJECTED": "REJECTED",
        "CANCELLED": "CANCELLED",
        "EXPIRED": "EXPIRED",
        "REVOKED": "REVOKED",
    }
    selected = [item.strip().upper() for item in str(status).split(",") if item.strip()]
    if not selected:
        return None
    clauses = []
    for item in selected:
        if item not in statuses:
            raise GatePassError(f"Unsupported pass status: {item}")
        value = statuses[item]
        clauses.append({"status": value} if isinstance(value, str) else {"status": value})
    return clauses[0] if len(clauses) == 1 else {"$or": clauses}


def list_passes(user, filters=None):
    filters = filters or {}
    query = _pass_scope(user)
    clauses = [query] if query else []
    status_clause = _status_filter(filters.get("status", ""))
    if status_clause:
        clauses.append(status_clause)
    if "OVERDUE" in {
        item.strip().upper() for item in str(filters.get("status") or "").split(",")
    } or str(filters.get("overdue") or "").lower() in {"1", "true", "yes"}:
        overdue_cutoff = _now() - timedelta(minutes=int(_settings()["graceMinutes"]))
        clauses.extend([
            {"status": {"$in": ["OUT", "EXITED", "OVERDUE"]}},
            {"$or": [
                {"expectedReturn": {"$lte": overdue_cutoff}},
                {"expected_return": {"$lte": overdue_cutoff}},
            ]},
        ])
    if filters.get("department_id") and _role(user) in ADMIN_ROLES:
        department_id = _safe_oid(filters["department_id"])
        if not department_id:
            raise GatePassError("Department filter is invalid.")
        clauses.append({"$or": [
            {"departmentId": department_id},
            {"department_id": department_id},
            {"departmentId": str(department_id)},
            {"department_id": str(department_id)},
        ]})
    for lower_key, upper_key, fields, label in (
        ("submitted_from", "submitted_to", ("createdAt", "created_at"), "submission date"),
        ("actual_exit_from", "actual_exit_to", ("actualExitAt", "actual_exit_at"), "actual exit date"),
        ("actual_return_from", "actual_return_to", ("actualReturnAt", "actual_return_at"), "actual return date"),
    ):
        if filters.get(lower_key) or filters.get(upper_key):
            time_query = {}
            if filters.get(lower_key):
                time_query["$gte"] = _parse_datetime_filter(filters[lower_key], label)
            if filters.get(upper_key):
                time_query["$lte"] = _parse_datetime_filter(filters[upper_key], label, True)
            clauses.append({"$or": [{field: time_query} for field in fields]})
    if filters.get("from") or filters.get("to"):
        time_query = {}
        if filters.get("from"):
            time_query["$gte"] = _parse_datetime_filter(filters["from"], "start date")
        if filters.get("to"):
            time_query["$lte"] = _parse_datetime_filter(filters["to"], "end date", True)
        clauses.append({"$or": [
            {"outTime": time_query},
            {"out_time": time_query},
        ]})
    reason_type = str(filters.get("reason_type") or "").strip()
    if reason_type:
        clauses.append({"$or": [
            {"reasonType": reason_type},
            {"reason_type": reason_type},
        ]})
    destination = str(filters.get("destination") or "").strip()
    if destination:
        pattern = re.escape(destination)[:100]
        clauses.append({"destination": {"$regex": pattern, "$options": "i"}})
    approval_stage = str(filters.get("approval_stage") or "").strip().upper()
    if approval_stage:
        if approval_stage not in APPROVAL_STATUSES:
            raise GatePassError("Approval stage filter is invalid.")
        clauses.append({"$or": [
            {"status": APPROVAL_STATUSES[approval_stage]},
            {"$and": [
                {"status": "PENDING"},
                {"$or": [
                    {"approvalStage": {"$in": [approval_stage, approval_stage.lower()]}},
                    {"approval_stage": {"$in": [approval_stage, approval_stage.lower()]}},
                    *([{"approvalStage": None}, {"approval_stage": None}] if approval_stage == "HOD" else []),
                ]},
            ]},
        ]})
    waiting_hours = filters.get("waiting_hours")
    if waiting_hours not in (None, ""):
        try:
            waiting_hours = int(waiting_hours)
        except (TypeError, ValueError):
            raise GatePassError("Waiting duration must be a whole number of hours.")
        if not 0 <= waiting_hours <= 8760:
            raise GatePassError("Waiting duration must be between 0 and 8760 hours.")
        created_before = _now() - timedelta(hours=waiting_hours)
        clauses.extend([
            {"status": {"$in": list(APPROVAL_STATUSES.values()) + ["PENDING"]}},
            {"$or": [
                {"createdAt": {"$lte": created_before}},
                {"created_at": {"$lte": created_before}},
            ]},
        ])
    assigned_approver = str(filters.get("assigned_approver") or "").strip()
    if assigned_approver:
        pattern = re.escape(assigned_approver)[:100]
        approver_query = {"$or": [
            {"name": {"$regex": pattern, "$options": "i"}},
            {"email": {"$regex": pattern, "$options": "i"}},
        ]}
        approver_ids = {
            str(person["_id"])
            for person in users.find(approver_query, {"_id": 1}).limit(250)
        }
        try:
            approver_ids.add(str(to_oid(assigned_approver)))
        except ValueError:
            pass
        approver_oids = [_safe_oid(value) for value in approver_ids]
        approver_values = list(approver_ids) + [value for value in approver_oids if value]
        if not approver_values:
            clauses.append({"_id": {"$exists": False}})
        else:
            assigned_by_stage = []
            for level, pending_status in APPROVAL_STATUSES.items():
                stage_match = {"$or": [
                    {"approvalStages": {"$elemMatch": {
                        "level": level,
                        "approverId": {"$in": approver_values},
                    }}},
                    {"approval_stages": {"$elemMatch": {
                        "level": level,
                        "approver_id": {"$in": approver_values},
                    }}},
                ]}
                current_status = {"$or": [
                    {"status": pending_status},
                    {"$and": [
                        {"status": "PENDING"},
                        {"$or": [
                            {"approvalStage": {"$in": [level, level.lower()]}},
                            {"approval_stage": {"$in": [level, level.lower()]}},
                            *([{"approvalStage": None}, {"approval_stage": None}] if level == "HOD" else []),
                        ]},
                    ]},
                ]}
                assigned_by_stage.append({"$and": [current_status, stage_match]})
            clauses.append({"$or": assigned_by_stage})
    search_term = str(filters.get("q") or "").strip()
    if search_term:
        pattern = re.escape(search_term)[:100]
        matching_users = [
            item["_id"]
            for item in users.find(
                {"$or": [
                    {"name": {"$regex": pattern, "$options": "i"}},
                    {"studentProfile.rollNo": {"$regex": pattern, "$options": "i"}},
                    {"student_profile.roll_no": {"$regex": pattern, "$options": "i"}},
                ]},
                {"_id": 1},
            ).limit(500)
        ]
        clauses.append({"$or": [
            {"passNo": {"$regex": pattern, "$options": "i"}},
            {"pass_no": {"$regex": pattern, "$options": "i"}},
            {"destination": {"$regex": pattern, "$options": "i"}},
            {"reason": {"$regex": pattern, "$options": "i"}},
            {"studentId": {"$in": matching_users}},
            {"student_id": {"$in": matching_users}},
        ]})
    try:
        limit = min(max(int(filters.get("limit", 50)), 1), 200)
        offset = max(int(filters.get("offset", 0)), 0)
    except (TypeError, ValueError):
        raise GatePassError("Pagination values must be valid integers.")
    query = _and_query(*clauses)
    sort_by = str(filters.get("sort_by") or "").strip()
    if sort_by:
        sort_expressions = {
            "submitted": {"$ifNull": ["$createdAt", "$created_at"]},
            "departure": {"$ifNull": ["$outTime", "$out_time"]},
            "expected_return": {"$ifNull": ["$expectedReturn", "$expected_return"]},
            "status": "$status",
            "pass_no": {"$ifNull": ["$passNo", "$pass_no"]},
        }
        if sort_by not in sort_expressions:
            raise GatePassError("Sort field is invalid.")
        sort_order = str(filters.get("sort_order") or "desc").lower()
        if sort_order not in {"asc", "desc"}:
            raise GatePassError("Sort direction is invalid.")
        direction = 1 if sort_order == "asc" else -1
        rows = list(gate_passes.aggregate([
            {"$match": query},
            {"$set": {"_gate_sort_value": sort_expressions[sort_by]}},
            {"$sort": {"_gate_sort_value": direction, "_id": -1}},
            {"$skip": offset},
            {"$limit": limit},
        ]))
    else:
        rows = list(
            gate_passes.find(query)
            .sort([("createdAt", -1), ("created_at", -1)])
            .skip(offset)
            .limit(limit)
        )
    count = gate_passes.count_documents(query)
    shaped = shape_passes(rows)
    return {"items": shaped, "total": count, "limit": limit, "offset": offset}


def _shape_status_time(document, settings):
    _, expected = _pass_times(document, settings)
    current = _status(document)
    overdue = bool(
        current == "OUT" and expected
        and _now() > expected + timedelta(minutes=int(settings["graceMinutes"]))
    )
    minutes_overdue = max(0, int((_now() - expected).total_seconds() // MINUTE)) if overdue else 0
    return current, overdue, minutes_overdue


def _format_overdue_duration(minutes):
    days, remaining_minutes = divmod(minutes, 24 * 60)
    hours, remaining_minutes = divmod(remaining_minutes, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {remaining_minutes}m" if remaining_minutes else f"{hours}h"
    return f"{remaining_minutes}m"


def _shape_one(document, people, department_map, settings):
    student_id = _value(document, "studentId", "student_id")
    student = people.get(str(student_id), {})
    profile = _profile(student)
    department_id = _value(document, "departmentId", "department_id")
    department = department_map.get(str(department_id), {})
    status, overdue, minutes_overdue = _shape_status_time(document, settings)
    overdue_display = _format_overdue_duration(minutes_overdue) if overdue else ""
    stages = _value(document, "approvalStages", "approval_stages", default=[]) or []
    assigned_stage = _assigned_stage(document)
    raw_approvals = _value(document, "approvals", default=[]) or []
    approvals = []
    for item in raw_approvals:
        by_id = _value(item, "byUserId", "by_user_id")
        approver = people.get(str(by_id), {})
        approvals.append({
            "level": _value(item, "level", default=""),
            "decision": _value(item, "decision", default=""),
            "note": _value(item, "comment", "note"),
            "at": _iso(_value(item, "at")),
            "by_user_id": str(by_id or ""),
            "by_name": _value(approver, "name", default="Approver"),
        })
    current_stage_level = str(
        _value(assigned_stage, "level", default="")
    ).upper()
    approval_by_level = {
        str(item["level"]).upper(): item
        for item in approvals
        if item.get("level")
    }
    stage_rows = stages or ([assigned_stage] if assigned_stage else [])
    approval_stage_rows = []
    for stage in stage_rows:
        level = str(_value(stage, "level", default="")).upper()
        if level not in APPROVAL_STATUSES:
            continue
        decision = approval_by_level.get(level)
        decision_name = str(decision.get("decision", "")).lower() if decision else ""
        if decision_name in {"reject", "rejected"}:
            stage_state = "rejected"
        elif decision:
            stage_state = "complete"
        elif level == current_stage_level and status.startswith("PENDING"):
            stage_state = "active"
        else:
            stage_state = "waiting"
        approver_id = _value(stage, "approverId", "approver_id")
        approver = people.get(str(approver_id), {})
        approval_stage_rows.append({
            "level": level,
            "label": {
                "MENTOR": "Faculty approval",
                "FACULTY": "Faculty approval",
                "HOD": "Head of Department",
                "CAMPUS_ADMIN": "Campus administrator",
            }[level],
            "state": stage_state,
            "approver_name": _value(approver, "name", default="Unassigned"),
            "decision": decision.get("decision") if decision else None,
            "decision_by_name": decision.get("by_name") if decision else None,
            "note": decision.get("note") if decision else None,
            "at": decision.get("at") if decision else None,
        })
    movements = []
    for movement in _value(document, "movements", default=[]) or []:
        guard_id = _value(movement, "scannedBy", "scanned_by")
        guard = people.get(str(guard_id), {})
        movements.append({
            "type": str(_value(movement, "type", default="")).lower(),
            "at": _iso(_value(movement, "at")),
            "guard_id": str(guard_id or ""),
            "guard_name": _value(guard, "name", default="Security"),
            "gate": _value(movement, "gate"),
            "method": str(_value(movement, "method", default="MANUAL")).lower(),
            "lat": _value(movement, "lat"),
            "lng": _value(movement, "lng"),
            "accuracy": _value(movement, "accuracy"),
            "inside_fence": _value(movement, "insideFence", "inside_fence"),
            "note": _value(movement, "note"),
        })
    expected = _value(document, "expectedReturn", "expected_return")
    departure = _value(document, "outTime", "out_time")
    departure_time, expected_return_time = _pass_times(document, settings)
    qr_active_from = (
        departure_time - timedelta(minutes=int(settings["earlyExitMinutes"]))
        if departure_time else None
    )
    assigned_approver_id = _value(assigned_stage, "approverId", "approver_id")
    assigned_approver = people.get(str(assigned_approver_id), {})
    if status in {"REVOKED", "CANCELLED", "REJECTED", "EXPIRED"}:
        token_validity = status.title()
    elif status not in {"APPROVED", "OUT"}:
        token_validity = "Not yet active"
    elif status == "OUT":
        return_expiry = _value(document, "returnQrExpiresAt", "return_qr_expires_at")
        if not _value(document, "returnQrTokenHash", "return_qr_token_hash"):
            token_validity = "Return QR unavailable"
        else:
            try:
                token_validity = (
                    "Return QR expired"
                    if return_expiry and _parse_datetime(return_expiry, "return QR expiry") < _now()
                    else "Exit recorded"
                )
            except GatePassError:
                token_validity = "Unknown"
    else:
        exit_expiry = _value(document, "exitQrExpiresAt", "exit_qr_expires_at")
        if not _value(document, "exitQrTokenHash", "exit_qr_token_hash"):
            token_validity = "QR unavailable"
        else:
            try:
                token_validity = (
                    "Expired"
                    if exit_expiry and _parse_datetime(exit_expiry, "exit QR expiry") < _now()
                    else "Valid"
                )
            except GatePassError:
                token_validity = "Unknown"
    pass_id = document["_id"]
    return {
        "id": str(pass_id),
        "pass_no": _value(document, "passNo", "pass_no", default=f"GP-{pass_id}"),
        "student_id": str(student_id or ""),
        "student_name": _value(student, "name", default="Unknown student"),
        "reg_no": _value(profile, "rollNo", "roll_no")
        or _value(document, "studentRegisterNo", "student_register_no"),
        "department": _value(department, "name", default=_value(student, "department")),
        "department_id": str(department_id or ""),
        "year": _value(profile, "year") or _value(document, "studentYear", "student_year"),
        "student_phone": _value(student, "phone"),
        "mentor_id": next(
            (str(_value(stage, "approverId", "approver_id")) for stage in stages
             if str(_value(stage, "level", default="")).upper() in ("MENTOR", "FACULTY")),
            None,
        ),
        "approver_name": approvals[-1]["by_name"] if approvals else None,
        "reason_type": _value(document, "reasonType", "reason_type"),
        "reason": _value(document, "description", "reason", default=""),
        "destination": _value(document, "destination", default=""),
        "destination_location": _value(
            document, "destinationLocation", "destination_location"
        ),
        "from_time": _iso(departure),
        "to_time": _iso(expected),
        "from_time_display": _display_time(departure_time),
        "qr_active_from_display": _display_time(qr_active_from),
        "to_time_display": _display_time(expected_return_time),
        "created_at": _iso(_value(document, "createdAt", "created_at")),
        "created_at_display": _display_time(_value(document, "createdAt", "created_at")),
        "updated_at": _iso(_value(document, "updatedAt", "updated_at")),
        "exit_at": _iso(_value(document, "actualExitAt", "actual_exit_at")),
        "exit_at_display": _display_time(_value(document, "actualExitAt", "actual_exit_at")),
        "return_at": _iso(_value(document, "actualReturnAt", "actual_return_at")),
        "return_at_display": _display_time(_value(document, "actualReturnAt", "actual_return_at")),
        "status": status,
        "can_cancel": status.startswith("PENDING") or (
            status == "APPROVED" and departure_time > _now()
        ),
        "token_validity": token_validity,
        "approval_stage": (
            "faculty" if current_stage_level == "MENTOR"
            else current_stage_level.lower() or None
        ),
        "assigned_approver_id": str(
            assigned_approver_id or ""
        ),
        "assigned_approver_name": (
            _value(assigned_approver, "name", default="Unassigned")
            if assigned_stage else ""
        ),
        "decision_note": approvals[-1]["note"] if approvals else None,
        "approvals": approvals,
        "approval_stages": approval_stage_rows,
        "movements": movements,
        "late_return": bool(_value(document, "lateReturn", "late_return", default=False)),
        "late_minutes": int(_value(document, "delayMinutes", "delay_minutes", default=0) or 0),
        "late_classification": _value(document, "lateClassification", "late_classification"),
        "overdue": overdue,
        "minutes_overdue": minutes_overdue,
        "overdue_display": overdue_display,
        "active": status in ACTIVE_STATUSES,
        "can_show_qr": (
            status == "APPROVED" and token_validity == "Valid"
        ) or (
            status == "OUT" and token_validity == "Exit recorded"
        ),
    }


def shape_passes(documents):
    documents = list(documents)
    if not documents:
        return []
    user_ids = set()
    department_ids = set()
    for document in documents:
        student_id = _value(document, "studentId", "student_id")
        if student_id:
            user_ids.add(str(student_id))
        for stage in _value(document, "approvalStages", "approval_stages", default=[]) or []:
            approver_id = _value(stage, "approverId", "approver_id")
            if approver_id:
                user_ids.add(str(approver_id))
        for approval in _value(document, "approvals", default=[]) or []:
            approver_id = _value(approval, "byUserId", "by_user_id")
            if approver_id:
                user_ids.add(str(approver_id))
        for movement in _value(document, "movements", default=[]) or []:
            guard_id = _value(movement, "scannedBy", "scanned_by")
            if guard_id:
                user_ids.add(str(guard_id))
        department_id = _value(document, "departmentId", "department_id")
        if department_id:
            department_ids.add(str(department_id))
    object_ids = [_safe_oid(value) for value in user_ids | department_ids]
    object_ids = [value for value in object_ids if value]
    people = {
        str(person["_id"]): person
        for person in users.find({"_id": {"$in": object_ids}})
    } if user_ids else {}
    department_map = {
        str(department["_id"]): department
        for department in departments.find({"_id": {"$in": object_ids}})
    } if department_ids else {}
    settings = _settings()
    return [_shape_one(document, people, department_map, settings) for document in documents]


def get_document(pass_id):
    try:
        object_id = to_oid(str(pass_id))
    except ValueError:
        return None
    if object_id is None:
        return None
    return gate_passes.find_one({"_id": object_id})


def get_pass(pass_id):
    document = get_document(pass_id)
    return shape_passes([document])[0] if document else None


def _is_involved_approver(document, user):
    role = _role(user)
    user_id = str(user["_id"])
    if role == "hod":
        user_department = _value(user, "departmentId", "department_id")
        pass_department = _value(document, "departmentId", "department_id")
        if user_department and pass_department and str(user_department) == str(pass_department):
            return True
    stage_roles = {
        "faculty_staff": {"MENTOR", "FACULTY"},
        "hod": {"HOD"},
    }
    allowed_levels = stage_roles.get(role, set())
    participated_in_stage = any(
        str(_value(stage, "level", default="")).upper() in allowed_levels
        and str(_value(stage, "approverId", "approver_id", default="")) == user_id
        for stage in _value(document, "approvalStages", "approval_stages", default=[]) or []
    )
    participated_in_approval = any(
        str(_value(approval, "level", default="")).upper() in allowed_levels
        and str(_value(approval, "byUserId", "by_user_id", default="")) == user_id
        for approval in _value(document, "approvals", default=[]) or []
    )
    return participated_in_stage or participated_in_approval or _is_assigned(document, user)


def get_visible_document(pass_id, user):
    document = get_document(pass_id)
    if not document:
        raise GatePassError("Gate pass not found.", 404, "not_found")
    role = _role(user)
    student_id = _value(document, "studentId", "student_id")
    if role == "student" and str(student_id) == str(user["_id"]):
        return document
    if role in ADMIN_ROLES or (
        role in {"faculty_staff", "hod"} and _is_involved_approver(document, user)
    ):
        return document
    raise GatePassError("You do not have access to this gate pass.", 403, "forbidden")


def get_visible_pass(user, pass_id):
    return shape_passes([get_visible_document(pass_id, user)])[0]


def pass_activity(user, pass_id):
    document = get_visible_document(pass_id, user)
    pass_view = shape_passes([document])[0]
    history = [{
        "type": "request",
        "at": pass_view["created_at"],
        "at_display": pass_view["created_at_display"],
        "actor": pass_view["student_name"],
        "note": "Gate-pass request submitted.",
    }]
    history.extend({
        "type": str(item["decision"]).lower(),
        "at": item["at"],
        "at_display": _display_time(item["at"]),
        "actor": item["by_name"],
        "note": item["note"] or f"{item['level'].title()} approval {item['decision'].lower()}.",
    } for item in pass_view["approvals"])
    history.extend({
        "type": item["type"],
        "at": item["at"],
        "at_display": _display_time(item["at"]),
        "actor": item["guard_name"],
        "note": f"{item['type'].title()} recorded at {item['gate'] or 'the gate'}.",
    } for item in pass_view["movements"])
    return sorted(
        [item for item in history if item["at"]],
        key=lambda item: item["at"],
    )


def decide_pass(pass_id, user, action, note=""):
    document = get_visible_document(pass_id, user)
    role = _role(user)
    if role not in {"faculty_staff", "hod", *ADMIN_ROLES}:
        raise GatePassError("Approver access is required.", 403, "forbidden")
    if str(_value(document, "studentId", "student_id")) == str(user["_id"]):
        raise GatePassError("You cannot review your own request.", 403, "forbidden")
    status = _status(document)
    stage = _assigned_stage(document)
    if not stage or status != APPROVAL_STATUSES.get(
        str(_value(stage, "level", default="")).upper(), "PENDING_HOD"
    ):
        raise GatePassError("This request is no longer waiting for approval.", 409, "invalid_state")
    stage_level = str(_value(stage, "level", default="")).upper()
    stage_roles = {
        "MENTOR": {"faculty_staff"},
        "FACULTY": {"faculty_staff"},
        "HOD": {"hod"},
        "CAMPUS_ADMIN": ADMIN_ROLES,
    }
    if role in ADMIN_ROLES:
        if stage_level != "CAMPUS_ADMIN" or not _is_assigned(document, user):
            raise GatePassError(
                "Administrators can only decide requests assigned to an administrator workflow stage.",
                403,
                "forbidden",
            )
    elif role not in stage_roles.get(stage_level, set()):
        raise GatePassError("This approval stage is not assigned to your role.", 403, "forbidden")
    elif not _is_assigned(document, user):
        raise GatePassError("This request is not assigned to you.", 403, "forbidden")
    if action not in ("approve", "reject"):
        raise GatePassError("Choose approve or reject.")
    if action == "approve":
        departure, expected_return = _pass_times(document, _settings())
        now = _now()
        if departure <= now or expected_return <= now:
            raise GatePassError(
                "This request can no longer be approved because its planned time has passed.",
                409,
                "invalid_state",
            )
    comment = str(note or "").strip()[:300]
    if action == "reject" and not comment:
        raise GatePassError("A reason is required when rejecting a request.")

    approvals = _value(document, "approvals", default=[]) or []
    stages = _value(document, "approvalStages", "approval_stages", default=[]) or []
    next_stage = stages[len(approvals) + 1] if action == "approve" and len(approvals) + 1 < len(stages) else None
    now = _now()
    approval = {
        "byUserId": user["_id"],
        "level": _value(stage, "level", default="HOD"),
        "decision": "APPROVED" if action == "approve" else "REJECTED",
        "at": now,
    }
    if comment:
        approval["comment"] = comment
    update = {
        "$push": {"approvals": approval},
        "$set": {"updatedAt": now},
    }
    settings = _settings()
    if action == "reject":
        update["$set"]["status"] = "REJECTED"
        update["$unset"] = {"activeKey": "", "approvalStage": ""}
    elif next_stage:
        level = str(_value(next_stage, "level", default="HOD")).upper()
        update["$set"]["status"] = APPROVAL_STATUSES[level]
        update["$set"]["approvalStage"] = level
    else:
        update["$set"].update(
            _prepare_qr(document["_id"], expected_return, settings)
        )
        update["$set"]["status"] = "APPROVED"
        update["$unset"] = {"approvalStage": ""}

    filter_query = {"_id": document["_id"], "status": _value(document, "status")}
    if "approvals" in document:
        filter_query["approvals"] = {"$size": len(approvals)}
    else:
        filter_query["approvals"] = {"$exists": False}
    changed = gate_passes.update_one(filter_query, update)
    if changed.matched_count != 1:
        raise GatePassError("This request has already changed.", 409, "concurrent_update")

    current_status = "REJECTED" if action == "reject" else (
        APPROVAL_STATUSES[str(_value(next_stage, "level")).upper()] if next_stage else "APPROVED"
    )
    log_action(
        user["_id"],
        f"pass.{action}",
        "gate_pass",
        "gate_passes",
        document["_id"],
        {"level": _value(stage, "level", default="HOD"), "note": comment or None},
    )
    student_id = _value(document, "studentId", "student_id")
    pass_no = _value(document, "passNo", "pass_no", default=str(document["_id"]))
    if action == "reject":
        _notify(
            "decision",
            student_id,
            "Gate pass request rejected",
            f"Pass {pass_no} was rejected. Reason: {comment}",
            "gate_pass",
            document["_id"],
            f"/gate-pass/{document['_id']}",
        )
    elif next_stage:
        approver_id = _value(next_stage, "approverId", "approver_id")
        _notify(
            "pending_approval",
            approver_id,
            "Gate pass approval required",
            f"Pass {pass_no} is waiting for {str(_value(next_stage, 'level')).lower()} approval.",
            "gate_pass",
            document["_id"],
            f"/gate-pass/{document['_id']}",
        )
        _notify(
            "decision",
            student_id,
            "Gate pass approval updated",
            f"An approval step is complete. Pass {pass_no} is now {current_status.replace('_', ' ').lower()}.",
            "gate_pass",
            document["_id"],
            f"/gate-pass/{document['_id']}",
        )
    else:
        _notify(
            "decision",
            student_id,
            "Gate pass approved",
            f"Pass {pass_no} is approved. Open its details to display the exit QR code.",
            "gate_pass",
            document["_id"],
            f"/gate-pass/{document['_id']}",
        )
    return get_pass(document["_id"])


def cancel_pass(pass_id, user, revoke=False, note=""):
    document = get_visible_document(pass_id, user)
    role = _role(user)
    student_id = _value(document, "studentId", "student_id")
    if revoke:
        if role not in ADMIN_ROLES:
            raise GatePassError("Only campus administrators can revoke an approved pass.", 403, "forbidden")
        allowed = {"APPROVED"}
        new_status = "REVOKED"
        action = "pass.revoke"
        if not str(note).strip():
            raise GatePassError("A reason is required when revoking a pass.")
    else:
        if str(student_id) != str(user["_id"]) and role not in ADMIN_ROLES:
            raise GatePassError("You can only cancel your own request.", 403, "forbidden")
        if role == "student" and _status(document) == "APPROVED":
            scheduled_departure, _ = _pass_times(document)
            if _now() >= scheduled_departure:
                raise GatePassError(
                    "Approved passes can only be cancelled before the scheduled departure.",
                    409,
                    "cancel_window_closed",
                )
        allowed = set(APPROVAL_STATUSES.values()) | {"APPROVED"}
        new_status = "CANCELLED"
        action = "pass.cancel"
    if _status(document) not in allowed:
        raise GatePassError("This pass can no longer be cancelled or revoked.", 409, "invalid_state")
    update = {
        "$set": {"status": new_status, "updatedAt": _now()},
        "$unset": {
            "activeKey": "",
            "approvalStage": "",
            "exitQrTokenHash": "",
            "returnQrTokenHash": "",
            "qrNonce": "",
        },
    }
    changed = gate_passes.update_one(
        {"_id": document["_id"], "status": _value(document, "status")},
        update,
    )
    if changed.matched_count != 1:
        raise GatePassError("This pass has already changed.", 409, "concurrent_update")
    log_action(
        user["_id"],
        action,
        "gate_pass",
        "gate_passes",
        document["_id"],
        {"note": str(note).strip()[:300] or None},
    )
    _notify(
        "decision",
        student_id,
        "Gate pass revoked" if revoke else "Gate pass cancelled",
        f"Pass {_value(document, 'passNo', 'pass_no', default='')} was {new_status.lower()}.",
        "gate_pass",
        document["_id"],
        f"/gate-pass/{document['_id']}",
    )
    return get_pass(document["_id"])


def qr_token(document, kind):
    status = _status(document)
    if status not in ("APPROVED", "OUT"):
        raise GatePassError("A QR code is available only for an approved active pass.", 409, "qr_unavailable")
    if kind not in ("exit", "return"):
        raise GatePassError("QR type must be exit or return.")
    if kind == "exit" and status != "APPROVED":
        raise GatePassError("The exit QR code has already been used.", 409, "qr_used")
    if kind == "return" and status != "OUT":
        raise GatePassError("The return QR code is not active yet.", 409, "qr_inactive")
    nonce = _value(document, "qrNonce", "qr_nonce")
    if not nonce:
        raise GatePassError("This pass needs an administrator to reissue its QR code.", 409, "qr_not_issued")
    token = _qr_token(str(document["_id"]), nonce, kind)
    stored_hash = _value(
        document,
        "exitQrTokenHash" if kind == "exit" else "returnQrTokenHash",
        "exit_qr_hash" if kind == "exit" else "return_qr_hash",
    )
    if not stored_hash or not hmac.compare_digest(stored_hash, _qr_hash(token)):
        raise GatePassError("This QR code has been invalidated.", 409, "qr_invalidated")
    expiry = _value(
        document,
        "exitQrExpiresAt" if kind == "exit" else "returnQrExpiresAt",
        "exit_qr_expires_at" if kind == "exit" else "return_qr_expires_at",
    )
    if expiry and _parse_datetime(expiry, "QR expiry") < _now():
        raise GatePassError("This QR code has expired.", 410, "qr_expired")
    return token


def qr_svg(document, kind):
    token = qr_token(document, kind)
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2, box_size=8)
    code.add_data(token)
    code.make(fit=True)
    return code.make_image(image_factory=SvgPathImage).to_string(encoding="unicode")


def _find_pass_for_scan(token=None, pass_no=None, actor_id=None):
    if token:
        token = str(token).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            raise GatePassError("QR token is invalid.", 400, "invalid_qr")
        token_hash = _qr_hash(token)
        document = gate_passes.find_one({"$or": [
            {"exitQrTokenHash": token_hash},
            {"returnQrTokenHash": token_hash},
        ]})
        if not document:
            raise GatePassError("QR token is invalid or has been replaced.", 404, "invalid_qr")
        exit_hash = _value(document, "exitQrTokenHash")
        return_kind = "exit" if exit_hash == token_hash else "return"
        expiry = _value(
            document,
            "exitQrExpiresAt" if return_kind == "exit" else "returnQrExpiresAt",
        )
        if not expiry or _parse_datetime(expiry, "QR expiry") < _now():
            if return_kind == "exit" and actor_id:
                _expire_approved_pass(document, actor_id, _settings())
            raise GatePassError("This QR code has expired.", 410, "qr_expired")
        return document, return_kind, "QR"
    if pass_no:
        value = str(pass_no).strip().upper()
        if not value or len(value) > 60:
            raise GatePassError("Enter a valid Gate Pass ID.")
        document = gate_passes.find_one({"$or": [
            {"passNo": value},
            {"pass_no": value},
        ]})
        if not document:
            raise GatePassError("No pass was found with that ID.", 404, "not_found")
        return document, None, "MANUAL"
    raise GatePassError("Scan a QR code or enter a Gate Pass ID.")


def _recorded_exit_at(document):
    exit_at = _value(document, "actualExitAt", "actual_exit_at")
    if exit_at:
        return exit_at
    for movement in _value(document, "movements", default=[]) or []:
        if str(_value(movement, "type", default="")).upper() == "EXIT":
            return _value(movement, "at")
    return None


def _evaluation(document, token_kind=None, now=None):
    now = now or _now()
    settings = _settings()
    status = _status(document)
    departure, expected_return = _pass_times(document, settings)
    if status == "APPROVED":
        if token_kind == "return":
            return {"ok": False, "action": None, "code": "return_inactive", "reason": "The return QR code is not active until an exit is recorded."}
        qr_active_from = departure - timedelta(minutes=int(settings["earlyExitMinutes"]))
        if now < qr_active_from:
            return {
                "ok": False,
                "action": None,
                "code": "too_early",
                "reason": (
                    "This pass is approved, but its exit QR is not active yet. "
                    f"It becomes valid at {_display_time(qr_active_from)}."
                ),
            }
        if now > expected_return:
            return {"ok": False, "action": None, "code": "expired", "reason": "The pass time window has ended."}
        return {"ok": True, "action": "exit", "code": None, "reason": "Approved pass. Confirm the exit."}
    if status in ("OUT", "EXITED", "OVERDUE"):
        if token_kind == "exit":
            return {"ok": False, "action": None, "code": "exit_used", "reason": "Exit is already recorded. Use the return QR code."}
        exit_at = _recorded_exit_at(document)
        if not exit_at:
            return {"ok": False, "action": None, "code": "exit_not_recorded", "reason": "A verified exit must be recorded before a return."}
        elapsed = (now - _parse_datetime(exit_at, "exit timestamp")).total_seconds()
        if elapsed < int(settings["minTripSeconds"]):
            return {"ok": False, "action": None, "code": "duplicate_scan", "reason": "Exit was just recorded. Wait before recording a return."}
        return {"ok": True, "action": "return", "code": None, "reason": "Exit is recorded. Confirm the return."}
    messages = {
        "PENDING_MENTOR": "Waiting for Faculty approval.",
        "PENDING_FACULTY": "Waiting for faculty approval.",
        "PENDING_HOD": "Waiting for HOD approval.",
        "PENDING_ADMIN": "Waiting for campus administrator approval.",
        "REJECTED": "This pass request was rejected.",
        "CANCELLED": "This pass was cancelled.",
        "REVOKED": "This pass approval was revoked.",
        "CLOSED": "This pass has already been completed.",
        "EXPIRED": "This pass has expired.",
    }
    return {
        "ok": False,
        "action": None,
        "code": status.lower(),
        "reason": messages.get(status, "This pass cannot be used."),
    }


def _haversine_m(lat1, lng1, lat2, lng2):
    radius = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _inside_geofence(lat, lng, kind):
    fences = list(geofences.find({"active": True, "kind": kind.upper()}))
    if not fences and kind == "campus":
        legacy = campus_settings.find_one({"active": True}, {"boundary": 1})
        polygon = (legacy or {}).get("boundary")
        if polygon:
            return True, bool(point_in_polygon(lat, lng, polygon)), None
    for fence in fences:
        polygon = _value(fence, "polygon")
        if str(_value(fence, "shape", default="CIRCLE")).upper() == "POLYGON" and polygon:
            if point_in_polygon(lat, lng, polygon):
                return True, True, _value(fence, "name")
            continue
        center_lat = _value(fence, "centerLat", "center_lat")
        center_lng = _value(fence, "centerLng", "center_lng")
        radius = _value(fence, "radiusMeters", "radius_m")
        if center_lat is None or center_lng is None or radius is None:
            continue
        if _haversine_m(lat, lng, float(center_lat), float(center_lng)) <= float(radius):
            return True, True, _value(fence, "name")
    return bool(fences), False if fences else None, None


def _check_position(user, settings, body):
    lat_value, lng_value = body.get("lat"), body.get("lng")
    accuracy_value = body.get("accuracy")
    lat_value = None if lat_value == "" else lat_value
    lng_value = None if lng_value == "" else lng_value
    accuracy_value = None if accuracy_value == "" else accuracy_value
    override_note = str(body.get("override_note") or "").strip()[:250]
    override = bool(body.get("override_geofence"))
    if override and (_role(user) not in ADMIN_ROLES or not override_note):
        raise GatePassError("Only a campus administrator can override geofencing, and a reason is required.", 403, "forbidden")
    if (lat_value is None) != (lng_value is None):
        raise GatePassError("Provide both latitude and longitude.")
    if lat_value is None:
        if settings["requireGateGeofence"] and not override:
            raise GatePassError("Location is required for this gate scan.", 422, "location_required")
        return {"lat": None, "lng": None, "accuracy": None, "inside": None, "fence": None, "override": override}
    try:
        lat, lng = float(lat_value), float(lng_value)
        accuracy = float(accuracy_value) if accuracy_value is not None else None
    except (TypeError, ValueError):
        raise GatePassError("Location values must be valid numbers.")
    if not math.isfinite(lat) or not -90 <= lat <= 90 or not math.isfinite(lng) or not -180 <= lng <= 180:
        raise GatePassError("Location coordinates are outside the valid range.")
    if accuracy is not None and (not math.isfinite(accuracy) or accuracy < 0):
        raise GatePassError("GPS accuracy must be a non-negative number.")
    if settings["requireGateGeofence"] and accuracy is None and not override:
        raise GatePassError("GPS accuracy is required for gate verification.", 422, "accuracy_required")
    if accuracy is not None and accuracy > int(settings["maxGpsAccuracyMeters"]) and not override:
        raise GatePassError("GPS accuracy is too low. Retry location verification outdoors.", 422, "inaccurate_location")
    gate_configured, gate_inside, gate_name = _inside_geofence(lat, lng, "gate")
    campus_configured, campus_inside, campus_name = _inside_geofence(lat, lng, "campus")
    configured = gate_configured or campus_configured
    inside = gate_inside if gate_configured else campus_inside
    fence_name = gate_name if gate_configured else campus_name
    if settings["requireGateGeofence"] and not configured and not override:
        raise GatePassError("No authorised gate geofence is configured.", 422, "geofence_unconfigured")
    if settings["requireGateGeofence"] and inside is not True and not override:
        raise GatePassError("The security device is outside an authorised gate.", 422, "outside_geofence")
    return {
        "lat": lat,
        "lng": lng,
        "accuracy": accuracy,
        "inside": inside,
        "fence": fence_name,
        "override": override,
        "override_note": override_note,
    }


def verify_pass(user, token=None, pass_no=None):
    if _role(user) != "security":
        raise GatePassError("Security access is required to verify a pass.", 403, "forbidden")
    document = None
    try:
        document, token_kind, method = _find_pass_for_scan(token, pass_no, user["_id"])
        settings = _settings()
        if _expire_approved_pass(document, user["_id"], settings):
            document = get_document(document["_id"])
        evaluation = _evaluation(document, token_kind)
        record_verification_attempt(
            user,
            success=evaluation["ok"],
            reason=evaluation.get("code") or "verified",
            token=token,
            pass_no=pass_no,
            document=document,
            method=method,
        )
        shaped = shape_passes([document])[0]
        return {
            "pass": shaped,
            "method": method.lower(),
            "token_type": token_kind,
            "evaluation": evaluation,
        }
    except GatePassError as error:
        record_verification_attempt(
            user,
            success=False,
            reason=error.code,
            token=token,
            pass_no=pass_no,
            document=document,
        )
        raise


def record_movement(user, body):
    if _role(user) != "security":
        raise GatePassError("Security access is required to record gate activity.", 403, "forbidden")
    document = None
    try:
        document, token_kind, method = _find_pass_for_scan(
            token=body.get("token"),
            pass_no=body.get("pass_no"),
            actor_id=user["_id"],
        )
    except GatePassError as error:
        record_verification_attempt(
            user,
            success=False,
            reason=error.code,
            token=body.get("token"),
            pass_no=body.get("pass_no"),
        )
        raise
    settings = _settings()
    if _expire_approved_pass(document, user["_id"], settings):
        record_verification_attempt(
            user,
            success=False,
            reason="expired",
            token=body.get("token"),
            pass_no=body.get("pass_no"),
            document=document,
            method=method,
        )
        raise GatePassError("This pass expired before an exit was recorded.", 409, "expired")
    evaluation = _evaluation(document, token_kind)
    if not evaluation["ok"]:
        record_verification_attempt(
            user,
            success=False,
            reason=evaluation.get("code"),
            token=body.get("token"),
            pass_no=body.get("pass_no"),
            document=document,
            method=method,
        )
        raise GatePassError(evaluation["reason"], 409, evaluation["code"] or "invalid_state")
    try:
        position = _check_position(user, settings, body)
    except GatePassError as error:
        record_verification_attempt(
            user,
            success=False,
            reason=error.code,
            token=body.get("token"),
            pass_no=body.get("pass_no"),
            document=document,
            method=method,
        )
        raise
    action = evaluation["action"]
    now = _now()
    gate_name = str(body.get("gate") or position["fence"] or "").strip()[:60] or None
    configured_gates = list(geofences.find({"kind": "GATE"}, {
        "_id": 1, "name": 1, "active": 1, "assignedSecurityIds": 1,
    }))
    checkpoint = None
    if configured_gates:
        checkpoint = next(
            (
                gate for gate in configured_gates
                if gate.get("name", "").casefold() == (gate_name or "").casefold()
            ),
            None,
        )
        failure_reason = (
            "unknown_checkpoint" if checkpoint is None
            else "inactive_checkpoint" if not checkpoint.get("active")
            else "unassigned_security" if checkpoint.get("assignedSecurityIds")
            and str(user["_id"]) not in {str(value) for value in checkpoint["assignedSecurityIds"]}
            else None
        )
        if failure_reason:
            record_verification_attempt(
                user,
                success=False,
                reason=failure_reason,
                token=body.get("token"),
                pass_no=body.get("pass_no"),
                document=document,
                method=method,
            )
            raise GatePassError(
                "Choose an active checkpoint assigned to your security account.",
                403,
                failure_reason,
            )
    note = str(body.get("note") or "").strip()[:300] or None
    if position["override"]:
        note = f"{note + ' | ' if note else ''}GEOFENCE OVERRIDE: {position['override_note'][:250]}"
    movement = {
        "type": "EXIT" if action == "exit" else "RETURN",
        "scannedBy": user["_id"],
        "at": now,
        "method": method,
        "insideFence": position["inside"] is True,
    }
    if gate_name:
        movement["gate"] = gate_name
    if checkpoint:
        movement["checkpointId"] = checkpoint["_id"]
    if note:
        movement["note"] = note
    if position["lat"] is not None:
        movement.update({
            "lat": position["lat"],
            "lng": position["lng"],
            "accuracy": position["accuracy"],
        })
    filter_query = {"_id": document["_id"], "status": _value(document, "status")}
    update = {"$push": {"movements": movement}, "$set": {"updatedAt": now}}
    if action == "exit":
        filter_query["status"] = {"$in": ["APPROVED"]}
        filter_query["movements"] = {
            "$not": {"$elemMatch": {"type": {"$in": ["EXIT", "exit"]}}}
        }
        if token_kind == "exit":
            filter_query["exitQrTokenHash"] = _qr_hash(str(body.get("token")).strip())
            filter_query["exitQrUsedAt"] = {"$exists": False}
        update["$set"].update({
            "status": "OUT",
            "actualExitAt": now,
            "exitQrUsedAt": now,
            "returnQrActivatedAt": now,
        })
    else:
        filter_query["status"] = {"$in": ["OUT", "EXITED", "OVERDUE"]}
        movement_guards = [
            {"movements": {"$not": {"$elemMatch": {"type": {"$in": ["RETURN", "return"]}}}}},
        ]
        if "actualExitAt" in document:
            filter_query["actualExitAt"] = {"$exists": True}
        elif "actual_exit_at" in document:
            filter_query["actual_exit_at"] = {"$exists": True}
        else:
            movement_guards.append({
                "movements": {"$elemMatch": {"type": {"$in": ["EXIT", "exit"]}}}
            })
        filter_query["$and"] = movement_guards
        if token_kind == "return":
            filter_query["returnQrTokenHash"] = _qr_hash(str(body.get("token")).strip())
            filter_query["returnQrActivatedAt"] = {"$lte": now}
            filter_query["returnQrUsedAt"] = {"$exists": False}
        _, expected = _pass_times(document, settings)
        late_minutes = max(0, int((now - expected).total_seconds() // MINUTE))
        thresholds = settings["lateReturnThresholds"]
        classification = next(
            (
                item["classification"]
                for item in thresholds
                if late_minutes <= int(item["maxMinutes"])
            ),
            "SEVERE_DELAY",
        )
        update["$set"].update({
            "status": "CLOSED",
            "actualReturnAt": now,
            "returnQrUsedAt": now,
            "lateReturn": late_minutes > int(settings["graceMinutes"]),
            "delayMinutes": late_minutes,
            "lateClassification": classification,
            "isOverdue": False,
        })
        update["$unset"] = {"activeKey": ""}
    changed = gate_passes.update_one(filter_query, update)
    if changed.matched_count != 1:
        raise GatePassError(
            "This pass has already changed or this QR code has already been used.",
            409,
            "concurrent_scan",
        )

    scan_record = {
        "gatePassId": document["_id"],
        "passNo": _value(document, "passNo", "pass_no"),
        "studentId": _value(document, "studentId", "student_id"),
        "type": movement["type"],
        "scannedBy": user["_id"],
        "at": now,
        "method": method,
        "gate": gate_name,
        "checkpointId": checkpoint["_id"] if checkpoint else None,
        "lat": position["lat"],
        "lng": position["lng"],
        "accuracy": position["accuracy"],
        "insideFence": position["inside"],
        "note": note,
    }
    gate_scans.insert_one(scan_record)
    record_verification_attempt(
        user,
        success=True,
        reason="movement_recorded",
        token=body.get("token"),
        pass_no=body.get("pass_no"),
        document=document,
        method=method,
    )
    log_action(
        user["_id"],
        f"gate.{action}",
        "gate_pass",
        "gate_passes",
        document["_id"],
        {"method": method.lower(), "gate": gate_name, "geofence_override": position["override"]},
    )
    if position["override"]:
        log_action(
            user["_id"],
            "gate.geofence_override",
            "gate_pass",
            "gate_passes",
            document["_id"],
            {"note": position["override_note"], "lat": position["lat"], "lng": position["lng"]},
        )
    pass_view = get_pass(document["_id"])
    student_id = _value(document, "studentId", "student_id")
    if action == "exit":
        title = "Exit recorded"
        body_text = f"Exit recorded for {pass_view['pass_no']}. Please return by {pass_view['to_time']}."
    else:
        title = "Return recorded"
        body_text = (
            f"Return recorded for {pass_view['pass_no']}."
            if not pass_view["late_return"]
            else f"Return recorded {pass_view['late_minutes']} minutes late."
        )
    _notify(
        "movement",
        student_id,
        title,
        body_text,
        "gate_pass",
        document["_id"],
        f"/gate-pass/{document['_id']}",
    )
    return {
        "action": action,
        "pass": pass_view,
        "method": method.lower(),
        "inside_fence": position["inside"],
        "late": pass_view["late_return"],
        "late_minutes": pass_view["late_minutes"],
    }


def reissue_qr(pass_id, user):
    if _role(user) not in ADMIN_ROLES:
        raise GatePassError("Campus administrator access is required.", 403, "forbidden")
    document = get_document(pass_id)
    if not document:
        raise GatePassError("Gate pass not found.", 404, "not_found")
    if _status(document) != "APPROVED":
        raise GatePassError("Only approved passes that have not exited can receive a new QR code.", 409, "invalid_state")
    settings = _settings()
    _, expected_return = _pass_times(document, settings)
    update = _prepare_qr(
        document["_id"],
        expected_return,
        settings,
    )
    changed = gate_passes.update_one(
        {"_id": document["_id"], "status": _value(document, "status")},
        {"$set": {**update, "updatedAt": _now()}},
    )
    if changed.matched_count != 1:
        raise GatePassError("This pass has already changed.", 409, "concurrent_update")
    log_action(user["_id"], "pass.qr_reissue", "gate_pass", "gate_passes", document["_id"])
    _notify(
        "decision",
        _value(document, "studentId", "student_id"),
        "Gate pass QR code reissued",
        f"A new QR code was issued for {_value(document, 'passNo', 'pass_no', default='your pass')}.",
        "gate_pass",
        document["_id"],
        f"/gate-pass/{document['_id']}",
    )
    return get_pass(document["_id"])


def recent_activity(filters=None, limit=100, user=None):
    filters = filters or {}
    query = {}
    clauses = []
    if filters.get("type") in ("exit", "return"):
        query["type"] = filters["type"].upper()
    if filters.get("from") or filters.get("to"):
        query["at"] = {}
        if filters.get("from"):
            query["at"]["$gte"] = _parse_datetime_filter(filters["from"], "start date")
        if filters.get("to"):
            query["at"]["$lte"] = _parse_datetime_filter(filters["to"], "end date", True)
    if filters.get("gate"):
        query["gate"] = {"$regex": re.escape(str(filters["gate"])[:60]), "$options": "i"}
    if filters.get("security_id"):
        security_id = _safe_oid(filters["security_id"])
        if not security_id:
            raise GatePassError("Security personnel filter is invalid.")
        clauses.append({"$or": [
            {"scannedBy": security_id},
            {"scanned_by": security_id},
            {"scannedBy": str(security_id)},
            {"scanned_by": str(security_id)},
        ]})
    department_filter = str(filters.get("department_id") or "").strip()
    if department_filter:
        department_id = _safe_oid(department_filter)
        if not department_id:
            raise GatePassError("Department filter is invalid.")
        student_ids = [
            user["_id"] for user in users.find({
                "$or": [
                    {"departmentId": department_id},
                    {"department_id": department_id},
                    {"departmentId": department_filter},
                    {"department_id": department_filter},
                ]
            }, {"_id": 1})
        ]
        clauses.append({"$or": [
            {"studentId": {"$in": student_ids}},
            {"student_id": {"$in": student_ids}},
        ]})
    search_term = str(filters.get("q") or "").strip()
    if search_term:
        pattern = re.escape(search_term)[:100]
        matching_users = [
            user["_id"] for user in users.find({"$or": [
                {"name": {"$regex": pattern, "$options": "i"}},
                {"studentProfile.rollNo": {"$regex": pattern, "$options": "i"}},
                {"student_profile.roll_no": {"$regex": pattern, "$options": "i"}},
            ]}, {"_id": 1}).limit(500)
        ]
        clauses.append({"$or": [
            {"passNo": {"$regex": pattern, "$options": "i"}},
            {"pass_no": {"$regex": pattern, "$options": "i"}},
            {"studentId": {"$in": matching_users}},
            {"student_id": {"$in": matching_users}},
        ]})
    if clauses:
        query["$and"] = clauses
    if user and _role(user) in ADMIN_ROLES and _pass_scope(user):
        pass_ids = [
            item["_id"] for item in gate_passes.find(_pass_scope(user), {"_id": 1}).limit(10000)
        ]
        clauses = query.get("$and", [])
        clauses.append({"$or": [
            {"gatePassId": {"$in": pass_ids}},
            {"gate_pass_id": {"$in": pass_ids}},
        ]})
        query["$and"] = clauses
    rows = list(gate_scans.find(query).sort("at", -1).limit(min(max(int(limit), 1), 500)))
    user_ids = {
        str(_value(row, "studentId", "student_id")) for row in rows
        if _value(row, "studentId", "student_id")
    } | {
        str(_value(row, "scannedBy", "scanned_by")) for row in rows
        if _value(row, "scannedBy", "scanned_by")
    }
    ids = [_safe_oid(value) for value in user_ids]
    people = {
        str(person["_id"]): person
        for person in users.find({"_id": {"$in": [item for item in ids if item]}})
    } if ids else {}
    items = []
    for row in rows:
        student_id = _value(row, "studentId", "student_id")
        guard_id = _value(row, "scannedBy", "scanned_by")
        student = people.get(str(student_id), {})
        guard = people.get(str(guard_id), {})
        items.append({
            "id": str(row.get("_id", "")),
            "pass_id": str(_value(row, "gatePassId", "gate_pass_id", default="")),
            "pass_no": _value(row, "passNo", "pass_no", default=""),
            "student_name": _value(student, "name", default="Unknown student"),
            "reg_no": _value(_profile(student), "rollNo", "roll_no"),
            "department": _value(student, "department"),
            "type": str(_value(row, "type", default="")).lower(),
            "at": _iso(_value(row, "at")),
            "at_display": _display_time(_value(row, "at")),
            "gate": _value(row, "gate"),
            "security_name": _value(guard, "name", default="Security"),
            "scanned_by_name": _value(guard, "name", default="Security"),
            "method": str(_value(row, "method", default="MANUAL")).lower(),
            "inside_fence": _value(row, "insideFence", "inside_fence"),
        })
    return items


def dashboard_stats(user):
    role = _role(user)
    scope = {} if role == "security" else _pass_scope(user)
    def count_status(*statuses):
        return gate_passes.count_documents(
            _and_query(scope, {"status": {"$in": list(statuses)}})
        )

    local_now = _now().astimezone(ZoneInfo(current_app_timezone()))
    today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_start = today_start + timedelta(days=1)
    today_start_utc = today_start.astimezone(timezone.utc)
    tomorrow_start_utc = tomorrow_start.astimezone(timezone.utc)
    today_window = {"$gte": today_start_utc, "$lt": tomorrow_start_utc}
    pending_query = _and_query(scope, {"$or": [
        {"status": {"$in": list(APPROVAL_STATUSES.values())}},
        {"status": "PENDING"},
    ]})
    overdue_cutoff = _now() - timedelta(minutes=int(_settings()["graceMinutes"]))

    def count_today_decisions(decision):
        rows = list(gate_passes.aggregate([
            {"$match": scope},
            {"$unwind": "$approvals"},
            {"$set": {
                "_decision_at": {
                    "$convert": {
                        "input": "$approvals.at",
                        "to": "date",
                        "onError": None,
                        "onNull": None,
                    }
                }
            }},
            {"$match": {
                "approvals.decision": {"$in": [decision, decision.lower()]},
                "_decision_at": today_window,
            }},
            {"$count": "total"},
        ]))
        return int(rows[0]["total"]) if rows else 0

    def count_today_movements(movement_types):
        rows = list(gate_passes.aggregate([
            {"$match": scope},
            {"$unwind": "$movements"},
            {"$set": {
                "_movement_at": {
                    "$convert": {
                        "input": "$movements.at",
                        "to": "date",
                        "onError": None,
                        "onNull": None,
                    }
                }
            }},
            {"$match": {
                "movements.type": {"$in": movement_types},
                "_movement_at": today_window,
            }},
            {"$count": "total"},
        ]))
        return int(rows[0]["total"]) if rows else 0

    stats = {
        "total": gate_passes.count_documents(scope),
        "pending": gate_passes.count_documents(pending_query),
        "approved": count_status("APPROVED"),
        "rejected": count_status("REJECTED"),
        "outside": count_status("OUT", "EXITED", "OVERDUE"),
        "returned": count_status("CLOSED", "RETURNED"),
        "overdue": gate_passes.count_documents(_and_query(
            scope,
            {"status": {"$in": ["OUT", "EXITED", "OVERDUE"]}},
            {"$or": [
                {"expectedReturn": {"$lte": overdue_cutoff}},
                {"expected_return": {"$lte": overdue_cutoff}},
            ]},
        )),
        "approved_today": count_today_decisions("APPROVED"),
        "rejected_today": count_today_decisions("REJECTED"),
        "exits_today": count_today_movements(["EXIT", "exit"]),
        "returns_today": count_today_movements(["RETURN", "return"]),
    }
    stats["scope_limited"] = _role(user) in {"student", "faculty_staff", "hod"}
    return stats


def admin_analytics(user=None, filters=None):
    filters = filters or {}
    now = _now()
    since = (
        _parse_datetime_filter(filters["from"], "start date")
        if filters.get("from") else now - timedelta(days=180)
    )
    until = (
        _parse_datetime_filter(filters["to"], "end date", True)
        if filters.get("to") else now
    )
    if until < since:
        raise GatePassError("The report end date must be on or after its start date.")
    created_date_match = {"$gte": since, "$lte": until}
    date_expression = {
        "$convert": {
            "input": {"$ifNull": ["$createdAt", "$created_at"]},
            "to": "date",
            "onError": None,
            "onNull": None,
        }
    }
    time_match = {"$or": [
        {"createdAt": created_date_match},
        {"created_at": created_date_match},
    ]}
    pass_scope = _pass_scope(user) if user else {}
    clauses = [pass_scope, time_match]
    if filters.get("department_id"):
        department_id = _safe_oid(filters["department_id"])
        if department_id is None:
            raise GatePassError("Department filter is invalid.")
        clauses.append({"$or": [
            {"departmentId": department_id},
            {"department_id": department_id},
            {"departmentId": str(department_id)},
            {"department_id": str(department_id)},
        ]})
    first_match = _and_query(*clauses)
    base = [
        {"$match": first_match},
        {"$set": {"createdDate": date_expression}},
        {"$match": {"createdDate": created_date_match}},
    ]
    monthly = list(gate_passes.aggregate(base + [
        {"$group": {
            "_id": {"$dateToString": {
                "format": "%Y-%m", "date": "$createdDate",
                "timezone": current_app_timezone(),
            }},
            "requests": {"$sum": 1},
            "approved": {"$sum": {"$cond": [{"$eq": ["$status", "APPROVED"]}, 1, 0]}},
            "rejected": {"$sum": {"$cond": [{"$eq": ["$status", "REJECTED"]}, 1, 0]}},
        }},
        {"$sort": {"_id": 1}},
    ]))
    reasons = list(gate_passes.aggregate(base + [
        {"$group": {"_id": {"$ifNull": ["$reasonType", {"$ifNull": ["$reason_type", "Other"]}]}, "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 8},
    ]))
    departments_by_id = {
        str(item["_id"]): item
        for item in departments.find({}, {"name": 1, "code": 1})
    }
    department_counts = list(gate_passes.aggregate(base + [
        {"$group": {
            "_id": {"$ifNull": ["$departmentId", "$department_id"]},
            "count": {"$sum": 1},
        }},
        {"$sort": {"count": -1}},
        {"$limit": 10},
    ]))
    approval_duration = list(gate_passes.aggregate(base + [
        {"$set": {
            "firstDecisionDate": {
                "$convert": {
                    "input": {"$arrayElemAt": ["$approvals.at", 0]},
                    "to": "date",
                    "onError": None,
                    "onNull": None,
                }
            }
        }},
        {"$match": {"firstDecisionDate": {"$ne": None}}},
        {"$group": {
            "_id": None,
            "averageMilliseconds": {"$avg": {"$subtract": ["$firstDecisionDate", "$createdDate"]}},
        }},
    ]))
    avg_hours = (
        round(approval_duration[0]["averageMilliseconds"] / 3_600_000, 1)
        if approval_duration else None
    )
    return {
        "monthly": monthly,
        "reasons": [{"label": str(item["_id"] or "Other"), "count": item["count"]} for item in reasons],
        "departments": [{
            "label": departments_by_id.get(str(item["_id"]), {}).get("name", "Unassigned"),
            "count": item["count"],
        } for item in department_counts],
        "average_approval_hours": avg_hours,
        "period_days": max(1, (until.date() - since.date()).days + 1),
    }


def validate_approval_workflow(workflow):
    errors = []
    supported = set(CONFIGURABLE_APPROVAL_LEVELS)
    if not isinstance(workflow, list) or not workflow:
        return {
            "valid": False,
            "errors": ["Add at least one supported approval stage."],
        }
    if any(not isinstance(level, str) or level not in supported for level in workflow):
        errors.append("The workflow contains an unsupported approval stage.")
    if len(workflow) > len(supported):
        errors.append("The workflow contains more stages than the supported stage library.")
    if all(isinstance(level, str) for level in workflow) and len(set(workflow)) != len(workflow):
        errors.append("An approval stage can only appear once in the workflow.")
    return {"valid": not errors, "errors": errors}


def save_settings(user, values):
    if _role(user) != "super_admin":
        raise GatePassError(
            "Only a Super Admin can change global Gate Pass policies.",
            403,
            "forbidden",
        )
    settings = _settings()
    updated = {}
    if "approval_workflow" in values:
        workflow = values["approval_workflow"]
        validation = validate_approval_workflow(workflow)
        if not validation["valid"]:
            raise GatePassError(" ".join(validation["errors"]))
        expected_version = values.get("expected_workflow_version")
        if expected_version is not None:
            try:
                expected_version = int(expected_version)
            except (TypeError, ValueError):
                raise GatePassError("The workflow version is invalid.")
            current_version = int(settings.get("workflowVersion", 1))
            if expected_version != current_version:
                raise GatePassError(
                    "The workflow changed after this page was loaded. Reload and review the current version.",
                    409,
                    "concurrent_update",
                )
        updated["approvalWorkflow"] = workflow
    integer_ranges = {
        "max_pass_hours": ("maxPassHours", 1, 168),
        "early_exit_minutes": ("earlyExitMinutes", 0, 1440),
        "grace_minutes": ("graceMinutes", 0, 1440),
        "return_qr_validity_days": ("returnQrValidityDays", 1, 365),
        "max_gps_accuracy_m": ("maxGpsAccuracyMeters", 1, 5000),
        "min_trip_seconds": ("minTripSeconds", 0, 3600),
    }
    for field, (stored_field, minimum, maximum) in integer_ranges.items():
        if field in values:
            try:
                number = int(values[field])
            except (TypeError, ValueError):
                raise GatePassError(f"{field.replace('_', ' ').title()} must be a whole number.")
            if not minimum <= number <= maximum:
                raise GatePassError(
                    f"{field.replace('_', ' ').title()} must be between {minimum} and {maximum}."
                )
            updated[stored_field] = number
    if "require_gate_geofence" in values:
        updated["requireGateGeofence"] = bool(values["require_gate_geofence"])
    if "reason_types" in values:
        reasons = values["reason_types"]
        if not isinstance(reasons, list) or not 1 <= len(reasons) <= 30:
            raise GatePassError("Provide between 1 and 30 reason types.")
        clean_reasons = [str(reason).strip()[:60] for reason in reasons]
        if any(not reason for reason in clean_reasons) or len(set(clean_reasons)) != len(clean_reasons):
            raise GatePassError("Reason types must be non-empty and unique.")
        updated["reasonTypes"] = clean_reasons
    boolean_settings = {
        "module_enabled": "moduleEnabled",
        "applications_enabled": "applicationsEnabled",
    }
    for form_key, stored_key in boolean_settings.items():
        if form_key in values:
            value = values[form_key]
            if not isinstance(value, bool):
                raise GatePassError(f"{form_key.replace('_', ' ').title()} must be boolean.")
            updated[stored_key] = value
    if "max_advance_days" in values:
        try:
            max_advance_days = int(values["max_advance_days"])
        except (TypeError, ValueError):
            raise GatePassError("Maximum advance days must be a whole number.")
        if not 0 <= max_advance_days <= 730:
            raise GatePassError("Maximum advance days must be between 0 and 730.")
        updated["maxAdvanceDays"] = max_advance_days
    if "notification_events" in values:
        events = values["notification_events"]
        allowed_events = {
            "new_request", "pending_approval", "decision",
            "movement", "return_reminder", "overdue_return",
            "verification_failure",
        }
        if not isinstance(events, dict) or set(events) - allowed_events:
            raise GatePassError("Notification settings contain unsupported events.")
        if any(not isinstance(enabled, bool) for enabled in events.values()):
            raise GatePassError("Notification event values must be boolean.")
        updated["notificationEvents"] = {
            **settings.get("notificationEvents", {}),
            **events,
        }
    if not updated:
        raise GatePassError("No supported settings were provided.")
    change_reason = str(values.get("change_reason") or "").strip()[:300]
    if not change_reason:
        raise GatePassError("Provide a reason for changing Gate Pass settings.")
    now = _now()
    old_workflow = list(settings["approvalWorkflow"])
    new_workflow = updated.get("approvalWorkflow", old_workflow)
    if new_workflow != old_workflow:
        current_version = int(settings.get("workflowVersion", 1))
        history = list(settings.get("workflowVersions", []))
        if not history:
            history.append({
                "version": current_version,
                "steps": old_workflow,
                "status": "published",
                "createdAt": settings.get("updatedAt") or now,
                "createdBy": settings.get("updatedBy") or user["_id"],
            })
        current_version += 1
        history.append({
            "version": current_version,
            "steps": new_workflow,
            "status": "published",
            "createdAt": now,
            "createdBy": user["_id"],
            "reason": change_reason,
        })
        updated["workflowVersion"] = current_version
        updated["workflowVersions"] = history[-50:]
    policy_keys = {
        "maxPassHours", "earlyExitMinutes", "graceMinutes",
        "returnQrValidityDays", "maxGpsAccuracyMeters", "minTripSeconds",
        "requireGateGeofence", "reasonTypes", "moduleEnabled",
        "applicationsEnabled", "maxAdvanceDays", "notificationEvents",
    }
    changed_policy_keys = [
        key for key in policy_keys
        if key in updated and updated[key] != settings.get(key)
    ]
    if changed_policy_keys:
        version = int(settings.get("policyVersion", 1)) + 1
        snapshot = {
            key: updated.get(key, settings.get(key))
            for key in policy_keys
        }
        policy_history = list(settings.get("policyVersions", []))
        if not policy_history:
            policy_history.append({
                "version": int(settings.get("policyVersion", 1)),
                "configuration": {key: settings.get(key) for key in policy_keys},
                "createdAt": settings.get("updatedAt") or now,
                "createdBy": settings.get("updatedBy") or user["_id"],
            })
        policy_history.append({
            "version": version,
            "configuration": snapshot,
            "createdAt": now,
            "createdBy": user["_id"],
            "reason": change_reason,
        })
        updated["policyVersion"] = version
        updated["policyVersions"] = policy_history[-50:]
    updated["updatedAt"] = now
    updated["updatedBy"] = user["_id"]
    if "approval_workflow" in values and values.get("expected_workflow_version") is not None:
        current_version = int(settings.get("workflowVersion", 1))
        version_query = {"_id": "gatepass", "$or": [{"workflowVersion": current_version}]}
        if current_version == 1:
            version_query["$or"].append({"workflowVersion": {"$exists": False}})
        try:
            result = gate_pass_settings.update_one(
                version_query,
                {"$set": updated},
                upsert=True,
            )
        except DuplicateKeyError:
            raise GatePassError(
                "The workflow changed while you were publishing. Reload and review the current version.",
                409,
                "concurrent_update",
            )
        if result.matched_count != 1 and result.upserted_id is None:
            raise GatePassError(
                "The workflow changed while you were publishing. Reload and review the current version.",
                409,
                "concurrent_update",
            )
    else:
        gate_pass_settings.update_one(
            {"_id": "gatepass"},
            {"$set": updated},
            upsert=True,
        )
    log_action(
        user["_id"],
        "gate.settings.update",
        "gate_pass",
        "gate_pass_settings",
        None,
        {
            "fields": sorted(key for key in updated if key not in {"updatedAt", "updatedBy"}),
            "previous": {
                key: settings.get(key)
                for key in changed_policy_keys + (["approvalWorkflow"] if new_workflow != old_workflow else [])
            },
            "new": {
                key: updated[key]
                for key in changed_policy_keys + (["approvalWorkflow"] if new_workflow != old_workflow else [])
            },
            "reason": change_reason,
        },
    )
    return {**settings, **updated}


def save_gate(user, values):
    if _role(user) not in ADMIN_ROLES:
        raise GatePassError("Campus administrator access is required.", 403, "forbidden")
    name = str(values.get("name") or "").strip()[:60]
    if not name:
        raise GatePassError("Enter a gate/checkpoint name.")
    change_reason = str(values.get("change_reason") or "").strip()[:300]
    if not change_reason:
        raise GatePassError("Provide a reason for changing checkpoint configuration.")
    gate_id = _safe_oid(values.get("id")) if values.get("id") else None
    if values.get("id") and gate_id is None:
        raise GatePassError("Checkpoint ID is invalid.")
    try:
        latitude = float(values.get("latitude"))
        longitude = float(values.get("longitude"))
        radius = float(values.get("radius_m"))
    except (TypeError, ValueError):
        raise GatePassError("Gate coordinates and radius must be valid numbers.")
    if (
        not math.isfinite(latitude) or not -90 <= latitude <= 90
        or not math.isfinite(longitude) or not -180 <= longitude <= 180
        or not math.isfinite(radius) or not 5 <= radius <= 10000
    ):
        raise GatePassError("Gate coordinates or radius are outside the allowed range.")
    active = values.get("active", True)
    if not isinstance(active, bool):
        raise GatePassError("Checkpoint status must be boolean.")
    security_ids = values.get("security_ids", [])
    if not isinstance(security_ids, list) or len(security_ids) > 100:
        raise GatePassError("Checkpoint security assignments are invalid.")
    security_oids = [_safe_oid(item) for item in security_ids]
    if any(item is None for item in security_oids):
        raise GatePassError("Checkpoint security assignment contains an invalid COREX user ID.")
    security_people = list(users.find(
        {"_id": {"$in": security_oids}},
        {"_id": 1, "role": 1, "roleName": 1},
    )) if security_oids else []
    if (
        len(security_people) != len(set(security_oids))
        or any(_role(person) != "security" for person in security_people)
    ):
        raise GatePassError("Checkpoint assignments must use existing security accounts.")
    query = {"_id": gate_id, "kind": "GATE"} if gate_id else {"name": name, "kind": "GATE"}
    existing = geofences.find_one(query)
    campus_id = _value(user, "campusId", "campus_id")
    if (
        existing and _role(user) == "campus_admin" and campus_id
        and _value(existing, "campusId", "campus_id") not in (None, campus_id)
    ):
        raise GatePassError("You cannot edit a checkpoint outside your campus.", 403, "forbidden")
    update = {
        "name": name,
        "kind": "GATE",
        "shape": "CIRCLE",
        "centerLat": latitude,
        "centerLng": longitude,
        "radiusMeters": radius,
        "location": str(values.get("location") or "").strip()[:200],
        "assignedSecurityIds": security_oids,
        "active": active,
        "updatedAt": _now(),
        "updatedBy": user["_id"],
    }
    if campus_id:
        update["campusId"] = campus_id
    geofences.update_one(
        query,
        {"$set": update},
        upsert=True,
    )
    log_action(
        user["_id"],
        "gate.geofence.update",
        "gate_pass",
        "geofences",
        existing["_id"] if existing else None,
        {
            "name": name,
            "active": active,
            "location": update["location"],
            "security_ids": [str(item) for item in security_oids],
            "reason": change_reason,
            "previous": {
                "name": existing.get("name"),
                "active": existing.get("active"),
                "location": existing.get("location"),
                "security_ids": [str(item) for item in existing.get("assignedSecurityIds", [])],
            } if existing else None,
        },
    )


def list_gates():
    return list(geofences.find({"kind": "GATE"}).sort("name", 1))
