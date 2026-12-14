import sys
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from bson import ObjectId

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app
from modules.gate_pass import admin_services, services


def test_non_student_cannot_create_gate_pass():
    with pytest.raises(services.GatePassError) as error:
        services.create_pass({"_id": ObjectId(), "role": "security"}, {})

    assert error.value.status == 403
    assert error.value.code == "forbidden"


def test_faculty_can_view_its_completed_stage_without_reviewing_hod_stage():
    faculty_id = ObjectId()
    document = {
        "_id": ObjectId(),
        "studentId": ObjectId(),
        "departmentId": ObjectId(),
        "status": "PENDING_HOD",
        "approvalStages": [
            {"level": "FACULTY", "approverId": faculty_id},
            {"level": "HOD", "approverId": ObjectId()},
        ],
        "approvals": [{
            "level": "FACULTY",
            "decision": "APPROVED",
            "byUserId": faculty_id,
        }],
    }
    faculty = {"_id": faculty_id, "role": "faculty_staff"}

    with patch("modules.gate_pass.services.get_document", return_value=document):
        assert services.get_visible_document(str(document["_id"]), faculty) is document
        with pytest.raises(services.GatePassError) as error:
            services.decide_pass(str(document["_id"]), faculty, "approve")

    assert error.value.status == 403
    assert error.value.code == "forbidden"

    legacy_document = {
        "_id": ObjectId(),
        "studentId": ObjectId(),
        "departmentId": ObjectId(),
        "status": "PENDING_HOD",
        "approvals": [{
            "level": "MENTOR",
            "decision": "APPROVED",
            "byUserId": faculty_id,
        }],
    }
    with patch("modules.gate_pass.services.get_document", return_value=legacy_document):
        assert services.get_visible_document(str(legacy_document["_id"]), faculty) is legacy_document
        with pytest.raises(services.GatePassError) as legacy_error:
            services.decide_pass(str(legacy_document["_id"]), faculty, "approve")

    assert legacy_error.value.status == 403
    assert legacy_error.value.code == "forbidden"


def test_return_qr_cannot_be_used_before_exit():
    now = datetime.now(timezone.utc)
    document = {
        "status": "APPROVED",
        "outTime": now - timedelta(minutes=5),
        "expectedReturn": now + timedelta(hours=1),
        "createdAt": now - timedelta(minutes=10),
    }

    with patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS):
        result = services._evaluation(document, token_kind="return", now=now)

    assert result["ok"] is False
    assert result["code"] == "return_inactive"


def test_approved_pass_explains_when_exit_qr_becomes_valid():
    app = create_app()
    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    departure = now + timedelta(days=2)
    document = {
        "status": "APPROVED",
        "outTime": departure,
        "expectedReturn": departure + timedelta(hours=1),
    }

    with (
        app.app_context(),
        patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
    ):
        result = services._evaluation(document, token_kind="exit", now=now)
        activation_time = services._display_time(
            departure - timedelta(minutes=services.DEFAULT_SETTINGS["earlyExitMinutes"])
        )
    assert result["ok"] is False
    assert result["code"] == "too_early"
    assert "pass is approved" in result["reason"]
    assert f"valid at {activation_time}" in result["reason"]


def test_out_status_without_exit_evidence_cannot_be_returned():
    now = datetime.now(timezone.utc)
    document = {
        "status": "OUT",
        "outTime": now - timedelta(hours=1),
        "expectedReturn": now + timedelta(hours=1),
        "createdAt": now - timedelta(hours=2),
    }

    with patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS):
        result = services._evaluation(document, now=now)

    assert result["ok"] is False
    assert result["code"] == "exit_not_recorded"


def test_student_can_cancel_approved_pass_before_departure():
    pass_id = ObjectId()
    user = {"_id": ObjectId(), "role": "student"}
    now = datetime.now(timezone.utc)
    departure = now + timedelta(hours=1)
    document = {
        "_id": pass_id,
        "studentId": user["_id"],
        "passNo": "GP-20261215-ABC123",
        "status": "APPROVED",
    }

    with (
        patch("modules.gate_pass.services.get_visible_document", return_value=document),
        patch("modules.gate_pass.services._pass_times", return_value=(
            departure, departure + timedelta(hours=1),
        )),
        patch("modules.gate_pass.services._now", return_value=now),
        patch(
            "modules.gate_pass.services.gate_passes.update_one",
            return_value=SimpleNamespace(matched_count=1),
        ) as update_pass,
        patch("modules.gate_pass.services.log_action"),
        patch("modules.gate_pass.services._notify"),
        patch("modules.gate_pass.services.get_pass", return_value={"status": "CANCELLED"}),
    ):
        result = services.cancel_pass(str(pass_id), user)

    assert result["status"] == "CANCELLED"
    assert update_pass.call_args.args[1]["$set"]["status"] == "CANCELLED"


def test_student_cannot_cancel_approved_pass_after_departure():
    pass_id = ObjectId()
    user = {"_id": ObjectId(), "role": "student"}
    now = datetime.now(timezone.utc)
    departure = now - timedelta(minutes=1)
    document = {
        "_id": pass_id,
        "studentId": user["_id"],
        "status": "APPROVED",
    }

    with (
        patch("modules.gate_pass.services.get_visible_document", return_value=document),
        patch("modules.gate_pass.services._pass_times", return_value=(
            departure, departure + timedelta(hours=1),
        )),
        patch("modules.gate_pass.services._now", return_value=now),
        patch("modules.gate_pass.services.gate_passes.update_one") as update_pass,
        pytest.raises(services.GatePassError) as error,
    ):
        services.cancel_pass(str(pass_id), user)

    assert error.value.code == "cancel_window_closed"
    update_pass.assert_not_called()


def test_concurrent_exit_scan_is_rejected_atomically():
    pass_id = ObjectId()
    user = {"_id": ObjectId(), "role": "security"}
    now = datetime.now(timezone.utc)
    document = {
        "_id": pass_id,
        "status": "APPROVED",
        "createdAt": now - timedelta(minutes=5),
        "outTime": now - timedelta(minutes=1),
        "expectedReturn": now + timedelta(hours=1),
    }
    position = {
        "lat": None,
        "lng": None,
        "accuracy": None,
        "inside": None,
        "fence": None,
        "override": False,
    }
    with (
        patch("modules.gate_pass.services._find_pass_for_scan", return_value=(document, None, "MANUAL")),
        patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
        patch("modules.gate_pass.services._evaluation", return_value={"ok": True, "action": "exit"}),
        patch("modules.gate_pass.services._check_position", return_value=position),
        patch(
            "modules.gate_pass.services.gate_passes.update_one",
            return_value=SimpleNamespace(matched_count=0),
        ),
        patch("modules.gate_pass.services.gate_scans.insert_one") as insert_scan,
    ):
        with pytest.raises(services.GatePassError) as error:
            services.record_movement(user, {"pass_no": "GP-20260101-ABC123"})

    assert error.value.status == 409
    assert error.value.code == "concurrent_scan"
    insert_scan.assert_not_called()


def test_malformed_qr_token_is_rejected_before_lookup():
    with pytest.raises(services.GatePassError) as error:
        services._find_pass_for_scan(token="🚨")

    assert error.value.code == "invalid_qr"


def test_approved_pass_renders_only_its_valid_exit_qr():
    app = create_app()
    pass_id = ObjectId()
    now = datetime.now(timezone.utc)
    document = {
        "_id": pass_id,
        "status": "APPROVED",
        "qrNonce": "single-issue-nonce",
        "exitQrExpiresAt": now + timedelta(hours=1),
    }

    with app.app_context():
        app.config["GATE_PASS_QR_SECRET"] = "gate-pass-test-secret-" * 2
        token = services._qr_token(str(pass_id), document["qrNonce"], "exit")
        document["exitQrTokenHash"] = services._qr_hash(token)
        svg = services.qr_svg(document, "exit")

    assert "<svg" in svg
    assert token not in svg


def test_pass_shape_exposes_approval_progress_by_configured_stage():
    student_id = ObjectId()
    faculty_id = ObjectId()
    hod_id = ObjectId()
    department_id = ObjectId()
    created_at = datetime.now(timezone.utc) - timedelta(hours=2)
    document = {
        "_id": ObjectId(),
        "studentId": student_id,
        "departmentId": department_id,
        "status": "PENDING_HOD",
        "approvalStages": [
            {"level": "FACULTY", "approverId": faculty_id},
            {"level": "HOD", "approverId": hod_id},
        ],
        "approvals": [{
            "level": "FACULTY",
            "decision": "APPROVED",
            "byUserId": faculty_id,
            "at": created_at + timedelta(minutes=30),
        }],
        "createdAt": created_at,
        "outTime": created_at + timedelta(hours=3),
        "expectedReturn": created_at + timedelta(hours=4),
    }
    people = [
        {"_id": student_id, "name": "Test Student"},
        {"_id": faculty_id, "name": "Faculty"},
        {"_id": hod_id, "name": "Department HOD"},
    ]

    with create_app().app_context():
        with (
            patch("modules.gate_pass.services.users.find", return_value=people),
            patch("modules.gate_pass.services.departments.find", return_value=[
                {"_id": department_id, "name": "Science"},
            ]),
            patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
        ):
            shaped = services.shape_passes([document])[0]

    assert [(stage["level"], stage["state"]) for stage in shaped["approval_stages"]] == [
        ("FACULTY", "complete"),
        ("HOD", "active"),
    ]
    assert shaped["approval_stages"][0]["decision_by_name"] == "Faculty"
    assert shaped["approval_stages"][1]["approver_name"] == "Department HOD"
    assert shaped["assigned_approver_name"] == "Department HOD"


def test_maintenance_cannot_verify_gate_passes():
    with pytest.raises(services.GatePassError) as error:
        services.verify_pass({"_id": ObjectId(), "role": "maintenance"}, pass_no="GP-20260101-ABC123")

    assert error.value.status == 403


@pytest.mark.parametrize("role", ["super_admin", "campus_admin"])
def test_administrators_cannot_verify_or_record_gate_scans(role):
    user = {"_id": ObjectId(), "role": role}

    with pytest.raises(services.GatePassError) as verify_error:
        services.verify_pass(user, pass_no="GP-20260101-ABC123")
    with pytest.raises(services.GatePassError) as record_error:
        services.record_movement(user, {"pass_no": "GP-20260101-ABC123"})

    assert verify_error.value.status == 403
    assert record_error.value.status == 403


def test_student_request_persists_assigned_approval_stages():
    app = create_app()
    student_id = ObjectId()
    department_id = ObjectId()
    faculty_id = ObjectId()
    pass_id = ObjectId()
    now = datetime.now(timezone.utc)
    user = {
        "_id": student_id,
        "role": "student",
        "departmentId": department_id,
        "studentProfile": {"rollNo": "S123", "year": 2},
        "name": "Student",
    }
    body = {
        "from_time": (now + timedelta(minutes=30)).isoformat(),
        "to_time": (now + timedelta(hours=2)).isoformat(),
        "reason_type": "Medical",
        "reason": "Clinic visit",
        "destination": "Campus clinic",
        "destination_lat": "12.9716",
        "destination_lng": "77.5946",
    }
    settings = dict(services.DEFAULT_SETTINGS)
    stages = [{"level": "FACULTY", "approverId": faculty_id}]

    with (
        app.app_context(),
        patch("modules.gate_pass.services._settings", return_value=settings),
        patch("modules.gate_pass.services._resolve_approvers", return_value=(department_id, stages)),
        patch("modules.gate_pass.services.gate_passes.find_one", return_value=None),
        patch(
            "modules.gate_pass.services.gate_passes.insert_one",
            return_value=SimpleNamespace(inserted_id=pass_id),
        ) as insert_pass,
        patch("modules.gate_pass.services.log_action"),
        patch("modules.gate_pass.services.create_notification"),
        patch("modules.gate_pass.services.get_pass", return_value={"id": str(pass_id)}),
    ):
        created = services.create_pass(user, body)

    saved = insert_pass.call_args.args[0]
    assert created["id"] == str(pass_id)
    assert saved["status"] == "PENDING_FACULTY"
    assert saved["activeKey"] == str(student_id)
    assert saved["approvalStages"] == stages
    assert saved["studentRegisterNo"] == "S123"
    assert saved["destinationLocation"] == {
        "lat": 12.9716,
        "lng": 77.5946,
        "provider": "openstreetmap",
    }


def test_student_active_pass_lookup_includes_legacy_string_ids_and_points_to_list():
    student_id = ObjectId()
    existing = {
        "_id": ObjectId(),
        "student_id": str(student_id),
        "pass_no": "GP-20261213-OLD123",
        "status": "PENDING_FACULTY",
    }
    user = {"_id": student_id, "role": "student"}
    now = datetime.now(timezone.utc)
    body = {
        "from_time": (now + timedelta(hours=1)).isoformat(),
        "to_time": (now + timedelta(hours=2)).isoformat(),
        "reason_type": "Medical",
        "reason": "Clinic visit",
        "destination": "Campus clinic",
    }

    with (
        create_app().app_context(),
        patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
        patch("modules.gate_pass.services.gate_passes.find_one", return_value=existing) as find_pass,
    ):
        with pytest.raises(services.GatePassError) as error:
            services.create_pass(user, body)

    identity_query = find_pass.call_args.args[0]["$and"][0]["$or"]
    expected_ids = [student_id, str(student_id)]
    assert {"studentId": {"$in": expected_ids}} in identity_query
    assert {"student_id": {"$in": expected_ids}} in identity_query
    assert error.value.code == "active_pass_exists"
    assert "GP-20261213-OLD123" in error.value.message
    assert "Pending list on the Dashboard" in error.value.message


def test_student_pass_list_scope_includes_legacy_string_ids():
    student_id = ObjectId()

    query = services._pass_scope({"_id": student_id, "role": "student"})

    assert {"studentId": {"$in": [student_id, str(student_id)]}} in query["$or"]
    assert {"student_id": {"$in": [student_id, str(student_id)]}} in query["$or"]


def test_destination_pin_requires_both_valid_coordinates():
    with pytest.raises(services.GatePassError, match="complete map location"):
        services._destination_location({"destination_lat": "12.9", "destination_lng": ""})

    with pytest.raises(services.GatePassError, match="outside the allowed range"):
        services._destination_location({"destination_lat": "91", "destination_lng": "77"})


def test_google_maps_destination_provider_is_preserved():
    location = services._destination_location({
        "destination_lat": "12.9716",
        "destination_lng": "77.5946",
        "destination_provider": "google_maps",
    })

    assert location == {
        "lat": 12.9716,
        "lng": 77.5946,
        "provider": "google_maps",
    }



def test_approver_cannot_decide_a_different_workflow_role_stage():
    student_id = ObjectId()
    department_id = ObjectId()
    faculty_id = ObjectId()
    document = {
        "_id": ObjectId(),
        "studentId": student_id,
        "departmentId": department_id,
        "status": "PENDING_FACULTY",
        "approvalStages": [{"level": "FACULTY", "approverId": faculty_id}],
        "approvals": [],
    }
    hod = {"_id": ObjectId(), "role": "hod", "departmentId": department_id}

    with (
        patch("modules.gate_pass.services.get_visible_document", return_value=document),
        patch("modules.gate_pass.services.gate_passes.update_one") as update_pass,
    ):
        with pytest.raises(services.GatePassError) as error:
            services.decide_pass(str(document["_id"]), hod, "approve")

    assert error.value.status == 403
    assert error.value.code == "forbidden"
    update_pass.assert_not_called()


def test_campus_admin_cannot_bypass_an_assigned_hod_approval_stage():
    student_id = ObjectId()
    department_id = ObjectId()
    assigned_hod_id = ObjectId()
    document = {
        "_id": ObjectId(),
        "studentId": student_id,
        "departmentId": department_id,
        "status": "PENDING_HOD",
        "approvalStages": [{"level": "HOD", "approverId": assigned_hod_id}],
        "approvals": [],
    }
    campus_admin = {
        "_id": ObjectId(),
        "role": "campus_admin",
        "departmentId": department_id,
    }

    with (
        patch("modules.gate_pass.services.get_visible_document", return_value=document),
        patch("modules.gate_pass.services.gate_passes.update_one") as update_pass,
    ):
        with pytest.raises(services.GatePassError) as error:
            services.decide_pass(str(document["_id"]), campus_admin, "approve")

    assert error.value.status == 403
    assert error.value.code == "forbidden"
    update_pass.assert_not_called()


def test_optional_geolocation_accepts_empty_form_fields():
    with patch("modules.gate_pass.services._inside_geofence") as geofence:
        result = services._check_position(
            {"_id": ObjectId(), "role": "security"},
            services.DEFAULT_SETTINGS,
            {"lat": "", "lng": "", "accuracy": ""},
        )

    assert result["lat"] is None
    assert result["inside"] is None
    geofence.assert_not_called()


def test_required_geofence_rejects_location_outside_gate():
    settings = {**services.DEFAULT_SETTINGS, "requireGateGeofence": True}
    with patch("modules.gate_pass.services._inside_geofence", return_value=(True, False, None)):
        with pytest.raises(services.GatePassError) as error:
            services._check_position(
                {"_id": ObjectId(), "role": "security"},
                settings,
                {"lat": 12.9, "lng": 80.2, "accuracy": 10},
            )

    assert error.value.code == "outside_geofence"


def test_approved_unscanned_pass_expires_and_releases_student_lock():
    app = create_app()
    now = datetime.now(timezone.utc)
    document = {
        "_id": ObjectId(),
        "studentId": ObjectId(),
        "passNo": "GP-20260101-ABC123",
        "status": "APPROVED",
        "outTime": now - timedelta(hours=3),
        "expectedReturn": now - timedelta(hours=1),
    }

    with (
        app.app_context(),
        patch("modules.gate_pass.services._now", return_value=now),
        patch(
            "modules.gate_pass.services.gate_passes.update_one",
            return_value=SimpleNamespace(matched_count=1),
        ) as update_pass,
        patch("modules.gate_pass.services.log_action"),
        patch("modules.gate_pass.services.create_notification"),
    ):
        expired = services._expire_approved_pass(
            document,
            ObjectId(),
            services.DEFAULT_SETTINGS,
        )

    assert expired is True
    update = update_pass.call_args.args[1]
    assert update["$set"]["status"] == "EXPIRED"
    assert "activeKey" in update["$unset"]


def test_naive_mongo_timestamps_are_interpreted_as_utc_but_form_times_as_campus_local():
    app = create_app()
    stored_value = datetime(2026, 12, 13, 9, 43)

    with app.app_context():
        stored_utc = services._parse_datetime(stored_value, "timestamp")
        form_local = services._parse_datetime(
            "2026-12-13T15:13",
            "departure date and time",
        )

    assert stored_utc == datetime(2026, 12, 13, 9, 43, tzinfo=timezone.utc)
    assert form_local == stored_utc
    local_equivalent = datetime(2026, 12, 13, 15, 13, tzinfo=ZoneInfo("Asia/Kolkata"))
    local_equivalent = local_equivalent.astimezone(timezone.utc)
    assert local_equivalent == form_local


def test_future_naive_mongo_return_time_does_not_expire_approved_pass():
    app = create_app()
    now = datetime(2026, 12, 13, 9, 11, tzinfo=timezone.utc)
    document = {
        "_id": ObjectId(),
        "status": "APPROVED",
        "outTime": datetime(2026, 12, 13, 9, 43),
        "expectedReturn": datetime(2026, 12, 13, 10, 53),
    }

    with (
        app.app_context(),
        patch("modules.gate_pass.services._now", return_value=now),
        patch("modules.gate_pass.services.gate_passes.update_one") as update_pass,
    ):
        expired = services._expire_approved_pass(
            document,
            ObjectId(),
            services.DEFAULT_SETTINGS,
        )

    assert expired is False
    update_pass.assert_not_called()


def test_request_with_local_date_and_past_time_is_rejected():
    app = create_app()
    now = datetime.now(timezone.utc)
    local_now = now.astimezone(ZoneInfo("Asia/Kolkata"))
    departure = local_now - timedelta(hours=1)
    expected_return = local_now + timedelta(hours=1)
    body = {
        "departure_date": departure.strftime("%d/%m/%Y"),
        "departure_time": departure.strftime("%H:%M"),
        "return_date": expected_return.strftime("%d/%m/%Y"),
        "return_time": expected_return.strftime("%H:%M"),
        "reason_type": "Medical",
        "reason": "Clinic visit",
        "destination": "Campus clinic",
    }

    with (
        app.app_context(),
        patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
        patch("modules.gate_pass.services._now", return_value=now),
    ):
        with pytest.raises(services.GatePassError, match="Departure cannot be in the past"):
            services.create_pass({"_id": ObjectId(), "role": "student"}, body)


def test_legacy_time_only_passes_remain_visible_with_a_hod_stage():
    app = create_app()
    now = datetime.now(timezone.utc)
    document = {
        "_id": ObjectId(),
        "status": "PENDING",
        "out_time": "23:00",
        "expected_return": "01:00",
        "created_at": now.replace(hour=20, minute=0),
    }

    with (
        app.app_context(),
        patch("modules.gate_pass.services.users.find", return_value=[]),
        patch("modules.gate_pass.services.departments.find", return_value=[]),
        patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
    ):
        shaped = services.shape_passes([document])[0]

    assert shaped["approval_stage"] == "hod"
    assert shaped["to_time_display"]


def test_admin_capabilities_are_role_and_permission_enforced():
    campus_admin = {"_id": ObjectId(), "role": "campus_admin"}
    super_admin = {"_id": ObjectId(), "role": "super_admin"}

    with patch("modules.gate_pass.admin_services.services._settings", return_value=services.DEFAULT_SETTINGS):
        admin_services.require_permission(campus_admin, "view_dashboard")
        with pytest.raises(services.GatePassError) as error:
            admin_services.require_permission(campus_admin, "manage_workflow")
        assert error.value.status == 403
        admin_services.require_permission(super_admin, "manage_workflow")


def test_approver_resolution_prefers_request_category_then_general_assignment():
    department_id = ObjectId()
    approver_id = ObjectId()
    user = {
        "_id": ObjectId(),
        "role": "student",
        "department_id": department_id,
        "student_profile": {},
    }
    approver = {"_id": approver_id, "role": "faculty_staff"}
    with (
        patch(
            "modules.gate_pass.services.gate_pass_approver_assignments.find_one",
            side_effect=[None, {"user_id": approver_id}],
        ) as find_assignment,
        patch("modules.gate_pass.services._user_by_id", return_value=approver),
    ):
        resolved_department, stages = services._resolve_approvers(
            user,
            {"approvalWorkflow": ["FACULTY"]},
            "Medical",
        )

    assert resolved_department == department_id
    assert stages == [{"level": "FACULTY", "approverId": approver_id}]
    assert [call.args[0]["category"] for call in find_assignment.call_args_list] == ["Medical", "all"]


def test_campus_admin_pass_scope_includes_only_its_campus_and_departments():
    department_id = ObjectId()
    student_id = ObjectId()
    with (
        patch("modules.gate_pass.services.departments.find", return_value=[{"_id": department_id}]),
        patch("modules.gate_pass.services.users.find", return_value=[{"_id": student_id}]),
    ):
        scope = services._pass_scope({
            "_id": ObjectId(),
            "role": "campus_admin",
            "campusId": "campus-a",
        })

    clauses = scope["$or"]
    assert {"campusId": "campus-a"} in clauses
    assert {"departmentId": {"$in": [department_id]}} in clauses
    assert {"studentId": {"$in": [student_id]}} in clauses


def test_workflow_publish_requires_reason_and_keeps_version_history():
    actor = {"_id": ObjectId(), "role": "super_admin"}
    settings = {**services.DEFAULT_SETTINGS}
    with (
        patch("modules.gate_pass.services._settings", return_value=settings),
        patch("modules.gate_pass.services.gate_pass_settings.update_one") as update_settings,
        patch("modules.gate_pass.services.log_action"),
    ):
        with pytest.raises(services.GatePassError, match="Provide a reason"):
            services.save_settings(actor, {"approval_workflow": ["HOD"]})
        update_settings.assert_not_called()
        result = services.save_settings(actor, {
            "approval_workflow": ["HOD"],
            "change_reason": "Simplify the approved routing",
        })

    assert result["workflowVersion"] == 2
    assert [item["version"] for item in result["workflowVersions"]] == [1, 2]
    assert result["workflowVersions"][-1]["steps"] == ["HOD"]


def test_workflow_validation_rejects_empty_unsupported_and_duplicate_stages():
    assert services.validate_approval_workflow([]) == {
        "valid": False,
        "errors": ["Add at least one supported approval stage."],
    }
    unsupported = services.validate_approval_workflow(["HOD", "UNSUPPORTED"])
    assert unsupported["valid"] is False
    assert any("unsupported" in message.lower() for message in unsupported["errors"])
    duplicate = services.validate_approval_workflow(["FACULTY", "FACULTY"])
    assert duplicate["valid"] is False
    assert any("only appear once" in message for message in duplicate["errors"])
    assert services.validate_approval_workflow(["MENTOR", "HOD"])["valid"] is False
    assert services.validate_approval_workflow(["FACULTY", "HOD"]) == {
        "valid": True,
        "errors": [],
    }


def test_legacy_mentor_workflow_is_normalized_to_faculty():
    with patch(
        "modules.gate_pass.services.gate_pass_settings.find_one",
        return_value={"approvalWorkflow": ["MENTOR", "FACULTY", "HOD"]},
    ):
        settings = services._settings()

    assert settings["approvalWorkflow"] == ["FACULTY", "HOD"]


def test_faculty_and_hod_permissions_are_delegated_with_scoped_capabilities():
    from modules.gate_pass import admin_services

    actor = {"_id": ObjectId(), "role": "super_admin"}
    settings = {**services.DEFAULT_SETTINGS}
    matrix = {
        "faculty_staff": {"view_passes": False, "view_pending": True},
        "hod": {"lookup": False, "view_outside": True},
        "change_reason": "Grant department-scoped Gate Pass access",
    }

    with (
        patch("modules.gate_pass.admin_services.services._settings", return_value=settings),
        patch("modules.gate_pass.admin_services.services.gate_pass_settings.update_one") as update,
        patch("modules.gate_pass.admin_services.log_action"),
    ):
        admin_services.save_permission_matrix(actor, matrix)

    saved = update.call_args.args[1]["$set"]
    assert saved["adminPermissions.faculty_staff"]["view_passes"] is False
    assert saved["adminPermissions.faculty_staff"]["view_pending"] is True
    assert saved["adminPermissions.hod"]["lookup"] is False
    assert saved["adminPermissions.hod"]["view_outside"] is True


def test_faculty_cannot_be_delegated_unscoped_admin_capabilities():
    from modules.gate_pass import admin_services

    actor = {"_id": ObjectId(), "role": "super_admin"}
    with pytest.raises(services.GatePassError, match="unsupported capabilities"):
        admin_services.save_permission_matrix(actor, {
            "faculty_staff": {"manage_checkpoints": True},
            "change_reason": "Attempt to grant unscoped management",
        })


def test_campus_admin_department_list_falls_back_when_legacy_departments_have_no_campus_field():
    from modules.gate_pass import admin_services

    department_id = ObjectId()
    user = {"role": "campus_admin", "campusId": "campus-a"}
    with (
        patch("modules.gate_pass.admin_services.departments.find", side_effect=[[], [{"_id": department_id}]]),
        patch("modules.gate_pass.admin_services.departments.find_one", return_value=None),
    ):
        assert admin_services._campus_department_ids(user) == [department_id]


def test_new_approver_assignments_reject_mentor_stage_name():
    from modules.gate_pass import admin_services

    actor = {"_id": ObjectId(), "role": "super_admin"}
    with patch("modules.gate_pass.admin_services.require_permission"):
        with pytest.raises(services.GatePassError, match="supported approval category"):
            admin_services.assign_approver(actor, {
                "department_id": str(ObjectId()),
                "user_id": str(ObjectId()),
                "level": "MENTOR",
                "reason": "Use Faculty naming for new assignments",
            })


def test_workflow_publish_detects_stale_version_without_writing():
    actor = {"_id": ObjectId(), "role": "super_admin"}
    settings = {**services.DEFAULT_SETTINGS, "workflowVersion": 4}
    with (
        patch("modules.gate_pass.services._settings", return_value=settings),
        patch("modules.gate_pass.services.gate_pass_settings.update_one") as update_settings,
        patch("modules.gate_pass.services.log_action") as log_action,
    ):
        with pytest.raises(services.GatePassError) as error:
            services.save_settings(actor, {
                "approval_workflow": ["FACULTY", "HOD"],
                "change_reason": "Update approval routing",
                "expected_workflow_version": 3,
            })

    assert error.value.status == 409
    assert error.value.code == "concurrent_update"
    update_settings.assert_not_called()
    log_action.assert_not_called()


def test_admin_pass_filters_are_applied_before_server_pagination_and_sorting():
    class EmptyCursor:
        def limit(self, _limit):
            return self

        def __iter__(self):
            return iter([])

    department_id = ObjectId()
    approver_id = ObjectId()
    filters = {
        "status": "PENDING",
        "department_id": str(department_id),
        "q": "clinic",
        "reason_type": "Medical",
        "destination": "Campus Clinic",
        "approval_stage": "HOD",
        "assigned_approver": str(approver_id),
        "waiting_hours": "24",
        "submitted_from": "2026-01-01",
        "actual_exit_to": "2026-01-31",
        "sort_by": "submitted",
        "sort_order": "asc",
        "limit": "10",
        "offset": "5",
    }
    app = create_app()
    with app.app_context():
        with (
            patch("modules.gate_pass.services.users.find", return_value=EmptyCursor()),
            patch("modules.gate_pass.services.gate_passes.aggregate", return_value=[]) as aggregate,
            patch("modules.gate_pass.services.gate_passes.count_documents", return_value=0),
        ):
            result = services.list_passes(
                {"_id": ObjectId(), "role": "super_admin"},
                filters,
            )

    match_query = aggregate.call_args.args[0][0]["$match"]
    query_clauses = match_query["$and"]
    query_text = repr(match_query)
    assert {"$or": [{"reasonType": "Medical"}, {"reason_type": "Medical"}]} in query_clauses
    assert {"destination": {"$regex": re.escape("Campus Clinic"), "$options": "i"}} in query_clauses
    assert "PENDING_HOD" in query_text
    assert "waiting_hours" not in query_text
    assert result["total"] == 0
    assert aggregate.call_args.args[0][-3] == {"$sort": {"_gate_sort_value": 1, "_id": -1}}
    assert aggregate.call_args.args[0][-2] == {"$skip": 5}
    assert aggregate.call_args.args[0][-1] == {"$limit": 10}


def test_admin_dashboard_daily_counts_use_all_scoped_records_not_a_recent_page():
    app = create_app()
    scope = {"campus_id": "campus-a"}
    aggregate_results = [
        [{"total": 9}],
        [{"total": 2}],
        [{"total": 5}],
        [{"total": 4}],
    ]
    with app.app_context():
        with (
            patch("modules.gate_pass.services._pass_scope", return_value=scope),
            patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
            patch(
                "modules.gate_pass.services.gate_passes.count_documents",
                side_effect=[100, 12, 8, 3, 5, 6, 2],
            ),
            patch(
                "modules.gate_pass.services.gate_passes.aggregate",
                side_effect=aggregate_results,
            ) as aggregate,
            patch("modules.gate_pass.services.list_passes", side_effect=AssertionError("paged data must not supply totals")),
        ):
            stats = services.dashboard_stats({
                "_id": ObjectId(),
                "role": "campus_admin",
                "campusId": "campus-a",
            })

    assert stats["total"] == 100
    assert stats["approved_today"] == 9
    assert stats["rejected_today"] == 2
    assert stats["exits_today"] == 5
    assert stats["returns_today"] == 4
    assert aggregate.call_count == 4
    assert all(call.args[0][0] == {"$match": scope} for call in aggregate.call_args_list)


def test_checkpoint_scan_rejects_security_not_assigned_to_selected_gate():
    user = {"_id": ObjectId(), "role": "security"}
    document = {
        "_id": ObjectId(),
        "status": "APPROVED",
        "passNo": "GP-20261213-ABC123",
    }
    position = {
        "lat": None, "lng": None, "accuracy": None,
        "inside": None, "fence": None, "override": False,
    }
    with (
        patch("modules.gate_pass.services._find_pass_for_scan", return_value=(document, None, "MANUAL")),
        patch("modules.gate_pass.services._settings", return_value=services.DEFAULT_SETTINGS),
        patch("modules.gate_pass.services._expire_approved_pass", return_value=False),
        patch("modules.gate_pass.services._evaluation", return_value={"ok": True, "action": "exit"}),
        patch("modules.gate_pass.services._check_position", return_value=position),
        patch("modules.gate_pass.services.geofences.find", return_value=[{
            "_id": ObjectId(),
            "name": "North Gate",
            "active": True,
            "assignedSecurityIds": [ObjectId()],
        }]),
        patch("modules.gate_pass.services.record_verification_attempt") as record_attempt,
        patch("modules.gate_pass.services.gate_passes.update_one") as update_pass,
    ):
        with pytest.raises(services.GatePassError) as error:
            services.record_movement(user, {
                "pass_no": document["passNo"],
                "gate": "North Gate",
            })

    assert error.value.code == "unassigned_security"
    record_attempt.assert_called_once()
    update_pass.assert_not_called()
