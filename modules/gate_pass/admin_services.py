import re
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from bson.errors import InvalidId

from database import (
    audit_logs,
    departments,
    gate_pass_approver_assignments,
    gate_passes,
    gate_verification_attempts,
    geofences,
    serialize,
    users,
)
from services.audit import log_action

from . import services

ADMIN_ROLES = {"campus_admin", "super_admin"}
CAPABILITIES = (
    "view_dashboard", "view_passes", "view_pending", "view_outside",
    "lookup", "view_activity", "manage_approvers", "manage_checkpoints",
    "manage_operational_settings", "revoke_pass", "export_reports",
    "manage_workflow", "manage_permissions", "manage_security",
    "manage_policies", "view_audit", "manage_notifications",
    "manage_system_settings",
)
DEFAULT_PERMISSIONS = {
    "campus_admin": {
        "view_dashboard": True, "view_passes": True, "view_pending": True,
        "view_outside": True, "lookup": True, "view_activity": True,
        "manage_approvers": True, "manage_checkpoints": True,
        "manage_operational_settings": False, "revoke_pass": True,
        "export_reports": True, "view_audit": True,
    },
    "faculty_staff": {
        "view_passes": True, "view_pending": True, "view_outside": True, "lookup": True,
    },
    "hod": {
        "view_passes": True, "view_pending": True, "view_outside": True, "lookup": True,
    },
    "super_admin": {capability: True for capability in CAPABILITIES},
}
ROLE_CAPABILITIES = {
    "campus_admin": set(CAPABILITIES),
    "faculty_staff": {"view_passes", "view_pending", "view_outside", "lookup"},
    "hod": {"view_passes", "view_pending", "view_outside", "lookup"},
    "super_admin": set(CAPABILITIES),
}
PENDING_STATUSES = [
    "PENDING_MENTOR", "PENDING_FACULTY", "PENDING_HOD", "PENDING_ADMIN", "PENDING",
]


def _role(user):
    return str(user.get("role") or user.get("roleName") or "").lower()


def _require_admin(user):
    if _role(user) not in ROLE_CAPABILITIES:
        raise services.GatePassError("Gate Pass workspace access is required.", 403, "forbidden")


def _permissions():
    overrides = services._settings().get("adminPermissions", {})
    if not isinstance(overrides, dict):
        raise RuntimeError("Gate Pass admin permission settings are invalid.")
    result = {}
    for role, defaults in DEFAULT_PERMISSIONS.items():
        role_overrides = overrides.get(role, {})
        if not isinstance(role_overrides, dict):
            raise RuntimeError(f"Gate Pass permissions for {role} are invalid.")
        if any(not isinstance(value, bool) for value in role_overrides.values()):
            raise RuntimeError(f"Gate Pass permissions for {role} must be boolean.")
        result[role] = {
            **defaults,
            **{
                capability: value
                for capability, value in role_overrides.items()
                if capability in ROLE_CAPABILITIES[role]
            },
        }
    result["campus_admin"]["manage_operational_settings"] = False
    for capability in CAPABILITIES:
        result["super_admin"][capability] = True
    return result


def require_permission(user, capability):
    _require_admin(user)
    if capability not in CAPABILITIES:
        raise RuntimeError(f"Unknown Gate Pass admin permission: {capability}")
    if not _permissions().get(_role(user), {}).get(capability, False):
        raise services.GatePassError(
            "Your account is not permitted to perform this Gate Pass administration action.",
            403,
            "forbidden",
        )


def permission_matrix():
    return _permissions()


def save_permission_matrix(actor, matrix):
    if _role(actor) != "super_admin":
        raise services.GatePassError("Only Super Admin can manage Gate Pass permissions.", 403, "forbidden")
    editable_roles = {"campus_admin", "faculty_staff", "hod"}
    if (
        not isinstance(matrix, dict)
        or set(matrix) - {*editable_roles, "change_reason"}
        or not editable_roles.intersection(matrix)
    ):
        raise services.GatePassError("Provide permissions for Campus Admin, Faculty, or HOD.")
    reason = str(matrix.get("change_reason") or "").strip()[:300]
    if not reason:
        raise services.GatePassError("Provide a reason for changing delegated permissions.")
    current = _permissions()
    updated_by_role = {}
    for role in editable_roles.intersection(matrix):
        permissions = matrix[role]
        if (
            not isinstance(permissions, dict)
            or set(permissions) - ROLE_CAPABILITIES[role]
        ):
            raise services.GatePassError(
                f"The {role.replace('_', ' ')} permission matrix contains unsupported capabilities."
            )
        if any(not isinstance(value, bool) for value in permissions.values()):
            raise services.GatePassError("Permission values must be boolean.")
        if permissions.get("manage_operational_settings") is True:
            raise services.GatePassError(
                "Campus-scoped operational settings are not supported by the current settings store."
            )
        updated_by_role[role] = {
            **current[role],
            **permissions,
        }
    now = datetime.now(timezone.utc)
    previous = {role: current[role] for role in updated_by_role}
    update = {
        f"adminPermissions.{role}": permissions
        for role, permissions in updated_by_role.items()
    }
    update.update({"updatedAt": now, "updatedBy": actor["_id"]})
    services.gate_pass_settings.update_one(
        {"_id": "gatepass"},
        {"$set": update},
        upsert=True,
    )
    log_action(
        actor["_id"],
        "gate.permissions.update",
        "gate_pass",
        "gate_pass_settings",
        None,
        {"previous": previous, "new": updated_by_role, "reason": reason},
    )
    return _permissions()


def _scope(user):
    campus_id = user.get("campusId") or user.get("campus_id")
    if _role(user) == "campus_admin" and campus_id:
        department_ids = [
            row["_id"] for row in departments.find(
                {"$or": [{"campusId": campus_id}, {"campus_id": campus_id}]},
                {"_id": 1},
            )
        ]
        return {"$or": [
            {"campus_id": campus_id},
            {"department_id": {"$in": department_ids}},
            {"department_id": {"$in": [str(item) for item in department_ids]}},
        ]}
    return {}


def _campus_department_ids(user):
    campus_id = user.get("campusId") or user.get("campus_id")
    if _role(user) != "campus_admin" or not campus_id:
        return []
    campus_values = [campus_id, str(campus_id)]
    rows = list(departments.find(
        {"$or": [
            {"campusId": {"$in": campus_values}},
            {"campus_id": {"$in": campus_values}},
        ]},
        {"_id": 1},
    ))
    if rows:
        return [row["_id"] for row in rows]
    has_campus_metadata = departments.find_one(
        {"$or": [
            {"campusId": {"$exists": True}},
            {"campus_id": {"$exists": True}},
        ]},
        {"_id": 1},
    )
    if has_campus_metadata:
        return []
    return [row["_id"] for row in departments.find({}, {"_id": 1})]


def _campus_user_scope(user):
    campus_id = user.get("campusId") or user.get("campus_id")
    if _role(user) != "campus_admin" or not campus_id:
        return {}
    department_ids = _campus_department_ids(user)
    return {"$or": [
        {"campusId": campus_id},
        {"campus_id": campus_id},
        {"departmentId": {"$in": department_ids}},
        {"department_id": {"$in": department_ids}},
        {"departmentId": {"$in": [str(item) for item in department_ids]}},
        {"department_id": {"$in": [str(item) for item in department_ids]}},
    ]}


def _checkpoint_query(user):
    query = {"kind": "GATE"}
    campus_id = user.get("campusId") or user.get("campus_id")
    if _role(user) == "campus_admin" and campus_id:
        query["$or"] = [{"campusId": campus_id}, {"campus_id": campus_id}]
    return query


def _outside_query(user):
    return {
        "$and": [
            services._pass_scope(user),
            {"status": {"$in": ["OUT", "EXITED", "OVERDUE"]}},
            {"movements": {"$elemMatch": {"type": {"$in": ["EXIT", "exit"]}}}},
            {"movements": {"$not": {"$elemMatch": {"type": {"$in": ["RETURN", "return"]}}}}},
        ]
    }


def currently_outside(user, filters=None):
    require_permission(user, "view_outside")
    filters = filters or {}
    try:
        limit = min(max(int(filters.get("limit", 100)), 1), 200)
        offset = max(int(filters.get("offset", 0)), 0)
    except (TypeError, ValueError):
        raise services.GatePassError("Pagination values must be valid integers.")
    clauses = [_outside_query(user)]
    if filters.get("department_id"):
        department_id = services._safe_oid(filters["department_id"])
        if not department_id:
            raise services.GatePassError("Department filter is invalid.")
        clauses.append({"$or": [
            {"departmentId": department_id},
            {"department_id": department_id},
            {"departmentId": str(department_id)},
            {"department_id": str(department_id)},
        ]})
    if filters.get("overdue") in ("1", "true", "yes"):
        cutoff = services._now() - timedelta(minutes=int(services._settings()["graceMinutes"]))
        clauses.append({"$or": [
            {"expectedReturn": {"$lte": cutoff}},
            {"expected_return": {"$lte": cutoff}},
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
    search = str(filters.get("q") or "").strip()
    if search:
        pattern = re.escape(search)[:100]
        matched_users = [
            person["_id"] for person in users.find({"$or": [
                {"name": {"$regex": pattern, "$options": "i"}},
                {"studentProfile.rollNo": {"$regex": pattern, "$options": "i"}},
                {"student_profile.roll_no": {"$regex": pattern, "$options": "i"}},
            ]}, {"_id": 1}).limit(500)
        ]
        clauses.append({"$or": [
            {"passNo": {"$regex": pattern, "$options": "i"}},
            {"pass_no": {"$regex": pattern, "$options": "i"}},
            {"destination": {"$regex": pattern, "$options": "i"}},
            {"reason": {"$regex": pattern, "$options": "i"}},
            {"studentId": {"$in": matched_users}},
            {"student_id": {"$in": matched_users}},
        ]})
    if filters.get("from") or filters.get("to"):
        time_query = {}
        if filters.get("from"):
            time_query["$gte"] = services._parse_datetime_filter(filters["from"], "start date")
        if filters.get("to"):
            time_query["$lte"] = services._parse_datetime_filter(filters["to"], "end date", True)
        clauses.append({"$or": [
            {"actualExitAt": time_query},
            {"actual_exit_at": time_query},
        ]})
    query = {"$and": clauses}
    sort_by = str(filters.get("sort_by") or "").strip()
    sort_fields = {
        "actual_exit": ("actualExitAt", "actual_exit_at"),
        "expected_return": ("expectedReturn", "expected_return"),
        "pass_no": ("passNo", "pass_no"),
    }
    if sort_by and sort_by not in sort_fields:
        raise services.GatePassError("Sort field is invalid.")
    sort_order = str(filters.get("sort_order") or "desc").lower()
    if sort_order not in {"asc", "desc"}:
        raise services.GatePassError("Sort direction is invalid.")
    direction = 1 if sort_order == "asc" else -1
    fields = sort_fields.get(sort_by, ("actualExitAt", "actual_exit_at"))
    rows = list(
        gate_passes.find(query)
        .sort([(fields[0], direction), (fields[1], direction), ("_id", -1)])
        .skip(offset)
        .limit(limit)
    )
    items = services.shape_passes(rows)
    return {
        "items": items,
        "total": gate_passes.count_documents(query),
        "limit": limit,
        "offset": offset,
    }


def _pending_stage_query(user, level):
    statuses = [services.APPROVAL_STATUSES[level]]
    legacy_level = [
        {"approvalStage": {"$in": [level, level.lower()]}},
        {"approval_stage": {"$in": [level, level.lower()]}},
    ]
    if level == "FACULTY":
        statuses.append(services.APPROVAL_STATUSES["MENTOR"])
        legacy_level.extend([
            {"approvalStage": {"$in": ["MENTOR", "mentor"]}},
            {"approval_stage": {"$in": ["MENTOR", "mentor"]}},
        ])
    if level == "HOD":
        legacy_level.extend([
            {"approvalStage": None},
            {"approval_stage": None},
        ])
    return {"$and": [
        services._pass_scope(user),
        {"$or": [
            {"status": {"$in": statuses}},
            {"$and": [{"status": "PENDING"}, {"$or": legacy_level}]},
        ]},
    ]}


def _oldest_waiting_hours(query):
    oldest = None
    for field in ("createdAt", "created_at"):
        field_query = {"$and": [query, {field: {"$exists": True}}]}
        row = next(iter(
            gate_passes.find(field_query, {field: 1}).sort(field, 1).limit(1)
        ), None)
        value = row.get(field) if row else None
        if value is None:
            continue
        try:
            created = services._parse_datetime(value, "submission time")
        except services.GatePassError:
            continue
        if oldest is None or created < oldest:
            oldest = created
    if oldest is None:
        return None
    return round(max(0, (services._now() - oldest).total_seconds() / 3600), 1)


def pending_approvals(user, filters=None):
    require_permission(user, "view_pending")
    filters = dict(filters or {})
    filters["status"] = "PENDING"
    result = services.list_passes(user, filters)
    now = services._now()
    for item in result["items"]:
        submitted = services._parse_datetime(item["created_at"], "submission time")
        waiting_seconds = max(0, int((now - submitted).total_seconds()))
        item["waiting_minutes"] = waiting_seconds // 60
        item["delayed"] = waiting_seconds >= 24 * 60 * 60
    return result


def lookup_passes(user, query):
    require_permission(user, "lookup")
    query = str(query or "").strip()
    if len(query) < 2:
        raise services.GatePassError("Enter a pass ID, student name, or register number.")
    result = services.list_passes(user, {"q": query, "limit": 50})
    return result["items"]


def admin_dashboard(user):
    require_permission(user, "view_dashboard")
    stats = services.dashboard_stats(user)
    outside_query = _outside_query(user)
    stats["outside"] = gate_passes.count_documents(outside_query)
    checkpoint_query = _checkpoint_query(user)
    checkpoint_query["active"] = True
    stats["active_checkpoints"] = geofences.count_documents(checkpoint_query)
    approver_clauses = [
        {"$or": [
            {"role": {"$in": ["faculty_staff", "hod", "campus_admin"]}},
            {"roleName": {"$in": ["FACULTY_STAFF", "HOD", "CAMPUS_ADMIN"]}},
        ]},
        {"$or": [{"is_active": True}, {"status": "ACTIVE"}]},
    ]
    user_scope = _campus_user_scope(user)
    if user_scope:
        approver_clauses.append(user_scope)
    stats["active_approvers"] = users.count_documents({"$and": approver_clauses})
    stats["verification_attempts"] = gate_verification_attempts.count_documents(_scope(user))
    stats["verification_failures"] = gate_verification_attempts.count_documents(
        {"$and": [_scope(user), {"success": False}]}
    )
    stats["verification_success_rate"] = (
        round(100 * (stats["verification_attempts"] - stats["verification_failures"]) / stats["verification_attempts"], 1)
        if stats["verification_attempts"] else None
    )
    pending_stages = []
    for level, label in (
        ("FACULTY", "Faculty approval"),
        ("HOD", "HOD approval"),
        ("CAMPUS_ADMIN", "Campus Admin approval"),
    ):
        query = _pending_stage_query(user, level)
        pending_stages.append({
            "level": level,
            "label": label,
            "count": gate_passes.count_documents(query),
            "oldest_waiting_hours": _oldest_waiting_hours(query),
        })
    grace = int(services._settings()["graceMinutes"])
    overdue_cutoff = services._now() - timedelta(minutes=grace)
    stats["overdue"] = gate_passes.count_documents({
        "$and": [
            outside_query,
            {"$or": [
                {"expectedReturn": {"$lte": overdue_cutoff}},
                {"expected_return": {"$lte": overdue_cutoff}},
            ]},
        ]
    })
    return {
        "stats": stats,
        "analytics": services.admin_analytics(user),
        "recent_activity": services.recent_activity(limit=12, user=user),
        "overdue_passes": currently_outside(user, {"overdue": "true", "limit": 20})["items"],
        "pending_stages": pending_stages,
    }


def workflow_assignment_summary(user):
    require_permission(user, "manage_workflow")
    role_map = {
        "FACULTY": {"faculty_staff"},
        "HOD": {"hod"},
        "CAMPUS_ADMIN": {"campus_admin", "super_admin"},
    }
    active_assignments = list(gate_pass_approver_assignments.find({"active": True}, {"level": 1}))
    return {
        level: {
            "assignment_count": sum(
                1 for assignment in active_assignments
                if assignment.get("level") == level
                or (level == "FACULTY" and assignment.get("level") == "MENTOR")
            ),
            "eligible_user_count": len(services._active_role_users(roles)),
        }
        for level, roles in role_map.items()
    }


def workflow_history(user):
    require_permission(user, "manage_workflow")
    history = list(services._settings().get("workflowVersions", []))
    actor_ids = {
        services._safe_oid(str(item.get("createdBy")))
        for item in history
        if item.get("createdBy") and services._safe_oid(str(item.get("createdBy")))
    }
    people = {
        str(person["_id"]): person
        for person in users.find(
            {"_id": {"$in": list(actor_ids)}},
            {"name": 1, "email": 1},
        )
    } if actor_ids else {}
    result = []
    for item in history:
        created_by = str(item.get("createdBy") or "")
        person = people.get(created_by, {})
        result.append({
            **item,
            "created_by_id": created_by,
            "created_by_name": person.get("name") or person.get("email") or created_by or "Unknown user",
        })
    return result


def approver_directory(user):
    require_permission(user, "manage_approvers")
    role_query = {"$or": [
        {"role": {"$in": ["faculty_staff", "hod", "campus_admin", "super_admin"]}},
        {"roleName": {"$in": ["FACULTY_STAFF", "HOD", "CAMPUS_ADMIN", "SUPER_ADMIN"]}},
    ]}
    campus_id = user.get("campusId") or user.get("campus_id")
    user_scope = _campus_user_scope(user)
    if user_scope:
        role_query = {"$and": [role_query, user_scope]}
    rows = list(users.find(role_query, {"password_hash": 0, "passwordHash": 0}).sort("name", 1).limit(1000))
    department_query = (
        {"_id": {"$in": _campus_department_ids(user)}}
        if _role(user) == "campus_admin" and campus_id else {}
    )
    department_rows = list(departments.find(department_query, {"name": 1, "code": 1}))
    department_names = {str(row["_id"]): row.get("name", "") for row in department_rows}
    assignment_query = {"active": True}
    if _role(user) == "campus_admin" and campus_id:
        assignment_query["department_id"] = {"$in": [row["_id"] for row in department_rows]}
    assignments = list(gate_pass_approver_assignments.find(assignment_query))
    result = []
    for person in rows:
        active = person.get("is_active") is True or str(person.get("status", "")).upper() == "ACTIVE"
        user_id = person["_id"]
        pending_count = gate_passes.count_documents({
            "status": {"$in": PENDING_STATUSES},
            "$or": [
                {"approvalStages.approverId": user_id},
                {"approvalStages.approverId": str(user_id)},
            ],
        })
        decision_durations = []
        for document in gate_passes.find(
            {"approvals.byUserId": user_id},
            {"createdAt": 1, "created_at": 1, "approvals": 1},
        ).limit(1000):
            created = services._value(document, "createdAt", "created_at")
            if not created:
                continue
            created_at = services._parse_datetime(created, "submission time")
            for approval in document.get("approvals", []):
                if str(services._value(approval, "byUserId", "by_user_id")) == str(user_id):
                    decided = services._parse_datetime(approval.get("at"), "decision time")
                    decision_durations.append(max(0, (decided - created_at).total_seconds()))
        department_id = services._value(person, "departmentId", "department_id")
        result.append({
            "id": str(user_id),
            "name": person.get("name") or person.get("email") or "COREX user",
            "role": services._role(person),
            "department": department_names.get(str(department_id), ""),
            "active": active,
            "pending_count": pending_count,
            "average_approval_hours": (
                round(sum(decision_durations) / len(decision_durations) / 3600, 1)
                if decision_durations else None
            ),
            "assignments": [
                {
                    "department_id": str(assignment.get("department_id")),
                    "department": department_names.get(str(assignment.get("department_id")), ""),
                    "level": assignment.get("level"),
                    "category": assignment.get("category", "all"),
                }
                for assignment in assignments
                if str(assignment.get("user_id")) == str(user_id)
            ],
        })
    return result


def assign_approver(actor, data):
    require_permission(actor, "manage_approvers")
    reason = str(data.get("reason") or "").strip()[:300]
    if not reason:
        raise services.GatePassError("Provide a reason for changing approver assignments.")
    try:
        department_id = ObjectId(str(data.get("department_id", "")))
        user_id = ObjectId(str(data.get("user_id", "")))
    except (InvalidId, TypeError):
        raise services.GatePassError("Select an existing department and COREX user.")
    level = str(data.get("level") or "").upper()
    expected_roles = {
        "FACULTY": {"faculty_staff"},
        "HOD": {"hod"},
        "CAMPUS_ADMIN": {"campus_admin", "super_admin"},
    }
    if level not in expected_roles:
        raise services.GatePassError("Choose a supported approval category.")
    person = users.find_one({"_id": user_id})
    if not person or services._role(person) not in expected_roles[level]:
        raise services.GatePassError("The selected COREX user cannot serve this approval stage.")
    if not (person.get("is_active") is True or str(person.get("status", "")).upper() == "ACTIVE"):
        raise services.GatePassError("Inactive users cannot be assigned as approvers.")
    department = departments.find_one({"_id": department_id})
    if not department:
        raise services.GatePassError("The selected department does not exist.")
    actor_campus = actor.get("campusId") or actor.get("campus_id")
    department_campus = department.get("campusId") or department.get("campus_id")
    if (
        _role(actor) == "campus_admin"
        and actor_campus
        and str(actor_campus) != str(department_campus)
    ):
        raise services.GatePassError("You cannot assign approvers outside your campus.", 403, "forbidden")
    category = str(data.get("category") or "all").strip()[:60] or "all"
    if category != "all" and category not in services._settings()["reasonTypes"]:
        raise services.GatePassError("Choose a configured Gate Pass reason category.")
    now = services._now()
    gate_pass_approver_assignments.update_one(
        {"department_id": department_id, "level": level, "category": category},
        {"$set": {
            "user_id": user_id,
            "active": True,
            "updated_by": actor["_id"],
            "updated_at": now,
            "campus_id": department_campus,
        }, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    log_action(
        actor["_id"],
        "gate.approver.assign",
        "gate_pass",
        "gate_pass_approver_assignments",
        None,
        {
            "user_id": str(user_id),
            "department_id": str(department_id),
            "level": level,
            "category": category,
            "reason": reason,
        },
    )


def deactivate_approver_assignment(actor, department_id, level, category="all", reason=""):
    require_permission(actor, "manage_approvers")
    reason = str(reason or "").strip()[:300]
    if not reason:
        raise services.GatePassError("Provide a reason for deactivating an approver assignment.")
    try:
        department_oid = ObjectId(str(department_id))
    except (InvalidId, TypeError):
        raise services.GatePassError("Department ID is invalid.")
    level = str(level or "").upper()
    category = str(category or "all")
    assignment = gate_pass_approver_assignments.find_one({
        "department_id": department_oid,
        "level": level,
        "category": category,
        "active": True,
    })
    if not assignment:
        raise services.GatePassError("Approver assignment was not found.", 404, "not_found")
    pending_count = gate_passes.count_documents({
        "status": {"$in": PENDING_STATUSES},
        "$or": [
            {"approvalStages.approverId": assignment["user_id"]},
            {"approvalStages.approverId": str(assignment["user_id"])},
        ],
    })
    changed = gate_pass_approver_assignments.update_one(
        {"_id": assignment["_id"], "active": True},
        {"$set": {"active": False, "updated_by": actor["_id"], "updated_at": services._now()}},
    )
    if changed.matched_count != 1:
        raise services.GatePassError("The assignment changed before it could be deactivated.", 409, "concurrent_update")
    log_action(
        actor["_id"],
        "gate.approver.deactivate",
        "gate_pass",
        "gate_pass_approver_assignments",
        assignment["_id"],
        {"pending_count": pending_count, "user_id": str(assignment["user_id"]), "reason": reason},
    )
    return {"pending_count": pending_count}


def reassign_pending_pass(actor, pass_id, approver_id, reason):
    require_permission(actor, "manage_approvers")
    reason = str(reason or "").strip()[:300]
    if not reason:
        raise services.GatePassError("A reason is required to reassign a pending request.")
    document = services.get_document(pass_id)
    if not document or services._status(document) not in PENDING_STATUSES:
        raise services.GatePassError("Only pending requests can be reassigned.", 409, "invalid_state")
    try:
        target_id = ObjectId(str(approver_id))
    except (InvalidId, TypeError):
        raise services.GatePassError("Select a valid existing COREX approver.")
    person = users.find_one({"_id": target_id})
    if not person or not (person.get("is_active") is True or str(person.get("status", "")).upper() == "ACTIVE"):
        raise services.GatePassError("The selected approver is unavailable.")
    stage = services._assigned_stage(document)
    level = str(services._value(stage, "level", default="")).upper()
    required_role = {
        "MENTOR": {"faculty_staff"},
        "FACULTY": {"faculty_staff"},
        "HOD": {"hod"},
        "CAMPUS_ADMIN": {"campus_admin", "super_admin"},
    }.get(level, set())
    if services._role(person) not in required_role:
        raise services.GatePassError("The selected user does not match the current approval stage.")
    department_id = services._value(document, "departmentId", "department_id")
    if level in {"MENTOR", "FACULTY", "HOD"}:
        target_department = services._value(person, "departmentId", "department_id")
        category = str(services._value(document, "reasonType", "reason_type", default="all"))
        configured = gate_pass_approver_assignments.find_one({
            "department_id": services._safe_oid(department_id),
            "level": level,
            "category": {"$in": [category, "all"]},
            "user_id": target_id,
            "active": True,
        }) if services._safe_oid(department_id) else None
        if not configured and (
            target_department is None or str(target_department) != str(department_id)
        ):
            raise services.GatePassError(
                "The replacement approver must belong to this department or have an active assignment."
            )
    elif level == "CAMPUS_ADMIN":
        pass_campus = services._value(document, "campusId", "campus_id")
        target_campus = services._value(person, "campusId", "campus_id")
        actor_campus = services._value(actor, "campusId", "campus_id")
        required_campus = pass_campus or actor_campus
        if required_campus and str(target_campus) != str(required_campus):
            raise services.GatePassError("The replacement administrator is outside this campus.", 403, "forbidden")
    stages = list(services._value(document, "approvalStages", "approval_stages", default=[]) or [])
    approvals = list(services._value(document, "approvals", default=[]) or [])
    if len(approvals) >= len(stages):
        raise services.GatePassError("The pending approval stage could not be identified.", 409, "invalid_state")
    old_id = services._value(stages[len(approvals)], "approverId", "approver_id")
    stages[len(approvals)] = {**stages[len(approvals)], "approverId": target_id}
    now = services._now()
    filter_query = {"_id": document["_id"], "status": document.get("status")}
    stage_field = "approvalStages" if "approvalStages" in document else "approval_stages"
    filter_query[stage_field] = document.get(stage_field, stages)
    if "approvals" in document:
        filter_query["approvals"] = {"$size": len(approvals)}
    else:
        filter_query["approvals"] = {"$exists": False}
    changed = gate_passes.update_one(
        filter_query,
        {"$set": {"approvalStages": stages, "updatedAt": now}},
    )
    if changed.matched_count != 1:
        raise services.GatePassError("The request changed before reassignment.", 409, "concurrent_update")
    log_action(
        actor["_id"],
        "gate.approver.reassign",
        "gate_pass",
        "gate_passes",
        document["_id"],
        {
            "from_user_id": str(old_id or ""),
            "to_user_id": str(target_id),
            "level": level,
            "reason": reason,
        },
    )
    services._notify(
        "pending_approval",
        target_id,
        "Gate pass approval reassigned",
        f"Pass {services._value(document, 'passNo', 'pass_no', default='')} is assigned to you.",
        "gate_pass",
        document["_id"],
        f"/gate-pass/{document['_id']}",
    )


def audit_log_rows(user, filters=None, limit=200):
    require_permission(user, "view_audit")
    filters = filters or {}
    query = {"module": "gate_pass"}
    if _role(user) == "campus_admin" and (user.get("campusId") or user.get("campus_id")):
        scoped_pass_ids = [
            row["_id"] for row in gate_passes.find(services._pass_scope(user), {"_id": 1}).limit(10000)
        ]
        scoped_user_ids = [
            row["_id"] for row in users.find(_campus_user_scope(user), {"_id": 1}).limit(10000)
        ]
        query["$or"] = [
            {"target_collection": "gate_passes", "target_id": {"$in": scoped_pass_ids}},
            {"actor_id": {"$in": scoped_user_ids}, "target_collection": {"$ne": "gate_passes"}},
        ]
    if filters.get("actor_id"):
        try:
            query["actor_id"] = ObjectId(str(filters["actor_id"]))
        except (InvalidId, TypeError):
            raise services.GatePassError("Actor filter is invalid.")
    if filters.get("action"):
        query["action"] = {"$regex": re.escape(str(filters["action"])[:80]), "$options": "i"}
    if filters.get("from") or filters.get("to"):
        query["created_at"] = {}
        if filters.get("from"):
            query["created_at"]["$gte"] = services._parse_datetime_filter(filters["from"], "start date")
        if filters.get("to"):
            query["created_at"]["$lte"] = services._parse_datetime_filter(filters["to"], "end date", True)
    rows = list(audit_logs.find(query).sort("created_at", -1).limit(min(max(int(limit), 1), 500)))
    actor_ids = [row.get("actor_id") for row in rows if row.get("actor_id")]
    actors = {
        str(person["_id"]): person
        for person in users.find(
            {"_id": {"$in": actor_ids}},
            {"name": 1, "role": 1, "roleName": 1},
        )
    } if actor_ids else {}
    result = []
    search = str(filters.get("q") or "").strip().casefold()
    role_filter = str(filters.get("role") or "").strip().lower()
    for row in rows:
        person = actors.get(str(row.get("actor_id")), {})
        actor_role = services._role(person)
        details = row.get("details", {})
        rendered = {
            "id": str(row["_id"]),
            "actor_id": str(row.get("actor_id") or ""),
            "actor_name": person.get("name", "COREX user"),
            "actor_role": actor_role,
            "action": row.get("action", ""),
            "collection": row.get("target_collection", ""),
            "target_id": str(row.get("target_id") or ""),
            "details": serialize(details),
            "at": services._iso(row.get("created_at")),
            "at_display": services._display_time(row.get("created_at")),
        }
        if role_filter and actor_role != role_filter:
            continue
        if search and search not in " ".join([
            rendered["actor_name"], rendered["action"], rendered["collection"],
            rendered["target_id"], str(details),
        ]).casefold():
            continue
        result.append(rendered)
    return result


def verification_attempt_rows(user, filters=None, limit=200):
    require_permission(user, "view_activity")
    query = dict(_scope(user))
    filters = filters or {}
    if filters.get("success") in ("true", "false"):
        query["success"] = filters["success"] == "true"
    if filters.get("security_id"):
        security_id = services._safe_oid(filters["security_id"])
        if not security_id:
            raise services.GatePassError("Security personnel filter is invalid.")
        query["actor_id"] = security_id
    if filters.get("from") or filters.get("to"):
        query["created_at"] = {}
        if filters.get("from"):
            query["created_at"]["$gte"] = services._parse_datetime_filter(filters["from"], "start date")
        if filters.get("to"):
            query["created_at"]["$lte"] = services._parse_datetime_filter(filters["to"], "end date", True)
    rows = list(
        gate_verification_attempts.find(query)
        .sort("created_at", -1)
        .limit(min(max(int(limit), 1), 500))
    )
    actor_ids = [row.get("actor_id") for row in rows if row.get("actor_id")]
    actors = {
        str(person["_id"]): person
        for person in users.find({"_id": {"$in": actor_ids}}, {"name": 1})
    } if actor_ids else {}
    return [{
        "id": str(row["_id"]),
        "pass_no": row.get("pass_no") or "Unresolved",
        "actor": actors.get(str(row.get("actor_id")), {}).get("name", "Security"),
        "success": bool(row.get("success")),
        "reason": row.get("reason", ""),
        "method": row.get("method", ""),
        "at": services._display_time(row.get("created_at")),
    } for row in rows]


def department_directory(user):
    _require_admin(user)
    role = _role(user)
    if role in {"faculty_staff", "hod"}:
        department_id = services._value(user, "departmentId", "department_id")
        department_oid = services._safe_oid(department_id)
        query = {"_id": department_oid} if department_oid else {"_id": {"$exists": False}}
    elif role == "campus_admin" and (user.get("campusId") or user.get("campus_id")):
        query = {"_id": {"$in": _campus_department_ids(user)}}
    else:
        query = {}
    return list(departments.find(query, {"name": 1, "code": 1}).sort("name", 1))


def security_directory(user):
    require_permission(user, "manage_checkpoints")
    query = {"$or": [
        {"role": {"$in": ["security", "SECURITY"]}},
        {"roleName": {"$in": ["SECURITY"]}},
    ]}
    user_scope = _campus_user_scope(user)
    if user_scope:
        query = {"$and": [query, user_scope]}
    people = list(users.find(query, {"name": 1, "email": 1, "role": 1, "status": 1, "is_active": 1}).sort("name", 1).limit(1000))
    return [{
        "id": str(person["_id"]),
        "name": person.get("name") or person.get("email") or "Security user",
        "active": person.get("is_active") is True or str(person.get("status", "")).upper() == "ACTIVE",
    } for person in people]


def checkpoint_directory(user):
    require_permission(user, "manage_checkpoints")
    query = _checkpoint_query(user)
    rows = list(geofences.find(query).sort("name", 1).limit(500))
    security_ids = {
        str(value)
        for row in rows
        for value in (row.get("assignedSecurityIds") or [])
    }
    people = {
        str(person["_id"]): person
        for person in users.find(
            {"_id": {"$in": [services._safe_oid(value) for value in security_ids if services._safe_oid(value)]}},
            {"name": 1, "email": 1},
        )
    } if security_ids else {}
    return [{
        "id": str(row["_id"]),
        "name": row.get("name", ""),
        "location": row.get("location", ""),
        "latitude": row.get("centerLat"),
        "longitude": row.get("centerLng"),
        "radius_m": row.get("radiusMeters"),
        "active": bool(row.get("active")),
        "assigned_security": [
            {
                "id": str(person_id),
                "name": people.get(str(person_id), {}).get("name", "Unknown user"),
            }
            for person_id in row.get("assignedSecurityIds", [])
        ],
    } for row in rows]


def save_checkpoint(actor, data):
    require_permission(actor, "manage_checkpoints")
    security_ids = data.get("security_ids", [])
    if isinstance(security_ids, str):
        security_ids = [item.strip() for item in security_ids.split(",") if item.strip()]
    if not isinstance(security_ids, list) or len(security_ids) > 100:
        raise services.GatePassError("Checkpoint security assignments are invalid.")
    valid_security = {item["id"] for item in security_directory(actor) if item["active"]}
    if any(str(value) not in valid_security for value in security_ids):
        raise services.GatePassError("Select active COREX security accounts only.")
    gate_data = {
        "id": data.get("id"),
        "name": data.get("name"),
        "location": data.get("location", ""),
        "active": data.get("active", True),
        "latitude": data.get("latitude"),
        "longitude": data.get("longitude"),
        "radius_m": data.get("radius_m"),
        "security_ids": security_ids,
        "change_reason": data.get("change_reason"),
    }
    services.save_gate(actor, gate_data)


def report_data(user, filters=None):
    require_permission(user, "view_dashboard")
    filters = dict(filters or {})
    permissions = _permissions().get(_role(user), {})
    report_filter_keys = (
        "from", "to", "department_id", "status", "q", "reason_type",
        "destination", "approval_stage", "assigned_approver", "waiting_hours",
        "submitted_from", "submitted_to", "actual_exit_from", "actual_exit_to",
        "actual_return_from", "actual_return_to", "overdue", "sort_by", "sort_order",
    )
    report_filters = {key: filters.get(key, "") for key in report_filter_keys}
    report_filters.update({"limit": 200, "offset": 0})
    passes = (
        services.list_passes(user, report_filters)
        if permissions.get("view_passes") else {"items": [], "total": None}
    )
    outside_filters = dict(report_filters)
    if outside_filters.get("sort_by") not in {"actual_exit", "expected_return", "pass_no", ""}:
        outside_filters["sort_by"] = "actual_exit"
    outside = (
        currently_outside(user, outside_filters)
        if permissions.get("view_outside") else {"items": [], "total": None}
    )
    verification = (
        verification_attempt_rows(user, filters, 200)
        if permissions.get("view_activity") else []
    )
    return {
        "analytics": services.admin_analytics(user, filters),
        "passes": passes,
        "outside": outside,
        "verification": verification,
        "period": {"from": filters.get("from", ""), "to": filters.get("to", "")},
    }
