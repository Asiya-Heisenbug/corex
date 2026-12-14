import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from bson import ObjectId

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app


def test_student_dashboard_has_separate_navigation_and_request_form():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.list_passes", return_value={
            "items": [], "total": 0, "limit": 50, "offset": 0,
        }),
        patch("modules.gate_pass.routes.services.dashboard_stats", return_value={
            "total": 0, "pending": 0, "outside": 0, "overdue": 0, "returned": 0,
        }),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value={"reason_types": ["Medical"]}),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/")

    assert response.status_code == 200
    assert b"css/complaints.css" in response.data
    assert b"Student dashboard" in response.data
    assert b"Dashboard" in response.data
    assert b"Pending" in response.data
    assert b"Approved" in response.data
    assert b"Pass QR" in response.data
    assert b'view=pending' in response.data
    assert b'view=approved' in response.data
    assert b'view=qr' in response.data
    assert b"Open security scan" not in response.data
    assert b'name="reason"' in response.data
    assert b'name="departure_date"' in response.data
    assert b'name="departure_time"' in response.data
    assert b'name="return_date"' in response.data
    assert b'name="return_time"' in response.data
    assert b'type="datetime-local"' not in response.data
    assert b"Search Google Maps" in response.data
    assert b"google.maps.places" in response.data
    assert b'name="destination_provider" id="destination-provider" value="google_maps"' in response.data
    assert b'name="destination_lat"' in response.data
    assert b"Your gate passes" in response.data


def test_student_pending_and_approved_navigation_filters_requests():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.list_passes", return_value={
            "items": [], "total": 0, "limit": 50, "offset": 0,
        }) as list_passes,
        patch("modules.gate_pass.routes.services.dashboard_stats", return_value={
            "total": 0, "pending": 0, "outside": 0, "overdue": 0, "returned": 0,
        }),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value={"reason_types": []}),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0

        pending = client.get("/gate-pass/?view=pending")
        assert pending.status_code == 200
        assert list_passes.call_args.args[1]["status"] == "PENDING"

        approved = client.get("/gate-pass/?view=approved")
        assert approved.status_code == 200
        assert list_passes.call_args.args[1]["status"] == "ACTIVE,COMPLETED"


def test_student_pass_qr_view_displays_only_their_pass_code():
    app = create_app()
    user_id = ObjectId()
    pass_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }
    active_pass = {
        "id": str(pass_id),
        "pass_no": "GP-20261213-ABC123",
        "status": "APPROVED",
        "token_validity": "Valid",
        "destination": "Campus Clinic",
        "from_time_display": "13 Dec 2026, 02:30 PM",
        "qr_active_from_display": "13 Dec 2026, 02:15 PM",
        "to_time_display": "13 Dec 2026, 03:30 PM",
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.list_passes", return_value={
            "items": [active_pass], "total": 1, "limit": 200, "offset": 0,
        }) as list_passes,
        patch("modules.gate_pass.routes.services.get_visible_document", return_value={"_id": pass_id}),
        patch("modules.gate_pass.routes.services.qr_token", return_value="signed-student-qr-token"),
        patch("modules.gate_pass.routes.services.dashboard_stats", return_value={
            "total": 1, "pending": 0, "outside": 0, "overdue": 0, "returned": 0,
        }),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value={"reason_types": []}),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        dashboard = client.get("/gate-pass/?view=dashboard")
        response = client.get("/gate-pass/?view=qr")

    assert dashboard.status_code == 200
    assert b"Download exit QR" in dashboard.data
    assert b"It becomes scannable at 13 Dec 2026, 02:15 PM." in dashboard.data
    assert b"signed-student-qr-token" in dashboard.data
    assert response.status_code == 200
    assert b"Your active pass" in response.data
    assert b"GP-20261213-ABC123" in response.data
    assert b"signed-student-qr-token" in response.data
    assert f"/gate-pass/{pass_id}/qr.svg?kind=exit".encode() in response.data
    assert b"scan/record" not in response.data
    assert response.headers["Cache-Control"] == "no-store"
    assert list_passes.call_args.args[1]["status"] == "ACTIVE"
    assert list_passes.call_args.args[1]["sort_by"] == "departure"


def test_student_pending_pass_qr_view_explains_token_waits_for_final_approval():
    app = create_app()
    user_id = ObjectId()
    pass_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }
    empty_page = {"items": [], "total": 0, "limit": 200, "offset": 0}
    pending_page = {
        "items": [{
            "id": str(pass_id),
            "pass_no": "GP-20261213-PENDING",
            "status": "PENDING_HOD",
            "token_validity": "Not yet active",
        }],
        "total": 1,
        "limit": 1,
        "offset": 0,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch(
            "modules.gate_pass.routes.services.list_passes",
            side_effect=[empty_page, pending_page],
        ),
        patch("modules.gate_pass.routes.services.dashboard_stats", return_value={
            "total": 1, "pending": 1, "outside": 0, "overdue": 0, "returned": 0,
        }),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value={"reason_types": []}),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/?view=qr")

    assert response.status_code == 200
    assert b"GP-20261213-PENDING is Pending Hod" in response.data
    assert b"The QR token is issued after the final approval." in response.data
    assert b"View pending request" in response.data
    assert b"Download exit QR" not in response.data


def test_duplicate_student_request_opens_the_existing_pass():
    from modules.gate_pass.services import GatePassError

    app = create_app()
    app.config["WTF_CSRF_ENABLED"] = False
    user_id = ObjectId()
    pass_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch(
            "modules.gate_pass.routes.services.create_pass",
            side_effect=GatePassError(
                "You already have an active pass.",
                409,
                "active_pass_exists",
                pass_id=pass_id,
            ),
        ),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.post("/gate-pass/")

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/gate-pass/{pass_id}")


def test_faculty_can_open_only_their_granted_scoped_admin_sections():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Faculty",
        "email": "faculty@example.edu",
        "role": "faculty_staff",
        "is_active": True,
        "token_version": 0,
    }
    permissions = {
        "faculty_staff": {
            "view_passes": True,
            "view_pending": True,
            "view_outside": False,
            "lookup": True,
        },
    }
    empty_page = {"items": [], "total": 0, "limit": 50, "offset": 0}

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.admin_services._permissions", return_value=permissions),
        patch("modules.gate_pass.routes.admin_services.department_directory", return_value=[]),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value={}),
        patch("modules.gate_pass.routes.services.list_passes", return_value=empty_page),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/admin/workspace/passes")
        denied = client.get("/gate-pass/admin/workspace/checkpoints")
        unknown = client.get("/gate-pass/admin/workspace/unknown")

    assert response.status_code == 200
    assert b"Faculty-scoped requests assigned to your account." in response.data
    assert b"Assigned Gate Passes" in response.data
    assert b'href="/gate-pass/admin/workspace/passes"' in response.data
    assert denied.status_code == 403
    assert unknown.status_code == 302
    assert unknown.headers["Location"].endswith("/gate-pass/admin/workspace/passes")


def test_non_security_roles_cannot_open_gate_scanner():
    app = create_app()
    client = app.test_client()

    for role in ("super_admin", "campus_admin", "faculty_staff", "hod", "student"):
        user_id = ObjectId()
        user = {
            "_id": user_id,
            "name": role,
            "email": f"{role}@example.edu",
            "role": role,
            "is_active": True,
            "token_version": 0,
        }
        with patch("services.permissions.users.find_one", return_value=user):
            with client.session_transaction() as browser_session:
                browser_session["user_id"] = str(user_id)
                browser_session["token_version"] = 0
            response = client.get("/gate-pass/scan")
        assert response.status_code == 403


def test_approver_opens_details_before_deciding_and_sees_confirmation_dialog():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Department HOD",
        "email": "hod@example.edu",
        "role": "hod",
        "is_active": True,
        "token_version": 0,
    }
    pass_record = {
        "id": "test-pass",
        "pass_no": "GP-20261213-ABC123",
        "status": "PENDING_HOD",
        "student_name": "Test Student",
        "reg_no": "S123",
        "department": "Science",
        "reason_type": "Medical",
        "reason": "Clinic visit",
        "destination": "Campus clinic",
        "from_time_display": "13 Dec 2026, 03:00 PM",
        "to_time_display": "13 Dec 2026, 04:00 PM",
        "created_at_display": "13 Dec 2026, 02:00 PM",
        "exit_at_display": "",
        "return_at_display": "",
        "overdue": False,
        "approval_stage": "hod",
        "assigned_approver_id": str(user_id),
        "approval_stages": [{
            "level": "HOD",
            "label": "Head of Department",
            "state": "active",
            "approver_name": "Department HOD",
            "decision": None,
            "decision_by_name": None,
            "note": None,
        }],
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.get_visible_pass", return_value=pass_record),
        patch("modules.gate_pass.routes.services.pass_activity", return_value=[]),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/test-pass")

    assert response.status_code == 200
    assert b'id="gate-decision-confirm"' in response.data
    assert b"Approve request" in response.data
    assert b"Rejection reason" in response.data
    assert b"Yes, approve" in response.data
    assert b"Yes, reject" in response.data
    assert b"Approval progress" in response.data
    assert b"Head of Department \xc2\xb7 Active" in response.data


def test_faculty_can_open_details_after_its_stage_and_cannot_review_hod_stage():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Faculty",
        "email": "faculty@example.edu",
        "role": "faculty_staff",
        "is_active": True,
        "token_version": 0,
    }
    pass_record = {
        "id": "test-pass",
        "pass_no": "GP-20261213-ABC123",
        "status": "PENDING_HOD",
        "student_name": "Test Student",
        "reg_no": "S123",
        "department": "Science",
        "reason_type": "Medical",
        "reason": "Clinic visit",
        "destination": "Campus clinic",
        "from_time_display": "13 Dec 2026, 03:00 PM",
        "to_time_display": "13 Dec 2026, 04:00 PM",
        "created_at_display": "13 Dec 2026, 02:00 PM",
        "exit_at_display": "",
        "return_at_display": "",
        "overdue": False,
        "approval_stage": "hod",
        "assigned_approver_id": str(ObjectId()),
        "approval_stages": [
            {
                "level": "FACULTY",
                "label": "Faculty approval",
                "state": "complete",
                "approver_name": "Faculty",
                "decision": "APPROVED",
                "decision_by_name": "Faculty",
                "note": None,
            },
            {
                "level": "HOD",
                "label": "Head of Department",
                "state": "active",
                "approver_name": "Department HOD",
                "decision": None,
                "decision_by_name": None,
                "note": None,
            },
        ],
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.get_visible_pass", return_value=pass_record),
        patch("modules.gate_pass.routes.services.pass_activity", return_value=[]),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/test-pass")

    assert response.status_code == 200
    assert b"Faculty approval \xc2\xb7 Complete" in response.data
    assert b"Head of Department \xc2\xb7 Active" in response.data
    assert b'id="gate-approve-form"' not in response.data


def test_student_destination_search_returns_selectable_osm_coordinates():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes._search_openstreetmap", return_value=(
            [{"name": "Campus Clinic, Bengaluru", "lat": 12.9716, "lng": 77.5946}],
            200,
        )) as geocode,
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/destination/search?q=Campus%20Clinic")

    assert response.status_code == 200
    assert response.json["results"][0]["lat"] == 12.9716
    assert response.json["results"][0]["lng"] == 77.5946
    geocode.assert_called_once_with("Campus Clinic")


def test_approved_student_qr_route_returns_renderable_svg():
    from datetime import datetime, timedelta, timezone

    from modules.gate_pass import services

    app = create_app()
    user_id = ObjectId()
    pass_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }
    document = {
        "_id": pass_id,
        "studentId": user_id,
        "status": "APPROVED",
        "qrNonce": "single-issue-nonce",
        "exitQrExpiresAt": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    with app.app_context():
        app.config["GATE_PASS_QR_SECRET"] = "gate-pass-test-secret-" * 2
        token = services._qr_token(str(pass_id), document["qrNonce"], "exit")
        document["exitQrTokenHash"] = services._qr_hash(token)

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.get_visible_document", return_value=document),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get(f"/gate-pass/{pass_id}/qr.svg?kind=exit")

    assert response.status_code == 200
    assert response.content_type.startswith("image/svg+xml")
    assert response.data.lstrip().startswith(b"<svg")


def test_student_details_distinguish_valid_and_expired_qr_codes():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Test Student",
        "email": "student@example.edu",
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }
    pass_record = {
        "id": "test-pass",
        "pass_no": "GP-20261215-ABC123",
        "status": "APPROVED",
        "token_validity": "Valid",
        "student_name": "Test Student",
        "reg_no": "S123",
        "department": "Science",
        "reason_type": "Medical",
        "reason": "Clinic visit",
        "destination": "Campus clinic",
        "can_cancel": True,
        "from_time_display": "15 Dec 2026, 02:25 PM",
        "qr_active_from_display": "15 Dec 2026, 02:10 PM",
        "to_time_display": "15 Dec 2026, 03:25 PM",
        "created_at_display": "13 Dec 2026, 02:25 PM",
        "exit_at_display": "",
        "return_at_display": "",
        "overdue": False,
        "approval_stages": [],
    }
    expired_pass = {
        **pass_record,
        "status": "EXPIRED",
        "token_validity": "Expired",
        "can_cancel": False,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch(
            "modules.gate_pass.routes.services.get_visible_pass",
            side_effect=[pass_record, expired_pass],
        ),
        patch("modules.gate_pass.routes.services.get_visible_document", return_value={"_id": ObjectId()}),
        patch("modules.gate_pass.routes.services.qr_token", return_value="signed-student-qr-token"),
        patch("modules.gate_pass.routes.services.pass_activity", return_value=[]),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        valid = client.get("/gate-pass/test-pass")
        expired = client.get("/gate-pass/test-pass")

    assert valid.status_code == 200
    assert b'class="gp-qr"' in valid.data
    assert b"qr.svg?kind=exit" in valid.data
    assert b"signed-student-qr-token" in valid.data
    assert b"Delete request" in valid.data
    assert valid.headers["Cache-Control"] == "no-store"
    assert expired.status_code == 200
    assert b"This pass's approved return time has passed" in expired.data
    assert b'class="gp-qr"' not in expired.data
    assert b"Delete request" not in expired.data


def test_security_scanner_requires_confirmation_before_recording():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Gate Security",
        "email": "security@example.edu",
        "role": "security",
        "is_active": True,
        "token_version": 0,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.recent_activity", return_value=[]),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/scan")

    assert response.status_code == 200
    assert b"Verify a pass" in response.data
    assert b"Confirm and record movement" in response.data
    assert b"data-scan-step=\"verify\"" in response.data
    assert b"gp-camera-stage" in response.data
    assert b"Start camera scanner" in response.data
    assert b'id="manual-entry"' in response.data
    assert b"BarcodeDetector" in response.data
    assert b"vendor/jsQR-1.4.0.js" in response.data
    assert b"window.jsQR" in response.data
    assert b"scan/verify" in response.data


def test_security_activity_json_returns_recent_transactions():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Gate Security",
        "email": "security@example.edu",
        "role": "security",
        "is_active": True,
        "token_version": 0,
    }
    activity = [{"pass_no": "GP-20261213-ABC123", "student_name": "Student", "type": "exit"}]

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.recent_activity", return_value=activity) as get_activity,
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/activity.json")

    assert response.status_code == 200
    assert response.json["activity"] == activity
    get_activity.assert_called_once()


def test_maintenance_cannot_open_gate_pass_workspace():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Maintenance",
        "email": "maintenance@example.edu",
        "role": "maintenance",
        "is_active": True,
        "token_version": 0,
    }

    with patch("services.permissions.users.find_one", return_value=user):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        response = client.get("/gate-pass/")

    assert response.status_code == 403


def test_campus_admin_settings_and_activity_pages_render():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Campus Admin",
        "email": "admin@example.edu",
        "role": "campus_admin",
        "is_active": True,
        "token_version": 0,
    }
    stats = {"total": 0, "pending": 0, "outside": 0, "overdue": 0}
    settings = {
        "approval_workflow": ["FACULTY", "HOD"],
        "max_pass_hours": 72,
        "return_qr_validity_days": 30,
        "max_gps_accuracy_m": 100,
        "early_exit_minutes": 15,
        "grace_minutes": 0,
        "min_trip_seconds": 60,
        "reason_types": ["Medical"],
        "require_gate_geofence": False,
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.services.dashboard_stats", return_value=stats),
        patch("modules.gate_pass.routes.services.admin_analytics", return_value={
            "monthly": [], "reasons": [], "departments": [],
            "average_approval_hours": None, "period_days": 180,
        }),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value=settings),
        patch("modules.gate_pass.routes.services.list_gates", return_value=[]),
        patch("modules.gate_pass.routes.services.recent_activity", return_value=[]),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        settings_response = client.get("/gate-pass/admin")
        activity_response = client.get("/gate-pass/activity")

    assert settings_response.status_code == 200
    assert b"Campus Admin Operations" in settings_response.data
    assert b"Campus operations access" in settings_response.data
    assert b'name="approval_workflow"' not in settings_response.data
    assert activity_response.status_code == 200
    assert b"Gate Activity" in activity_response.data


def test_admin_console_renders_and_super_admin_workflow_api_is_role_protected():
    app = create_app()
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Campus Admin",
        "email": "admin@example.edu",
        "role": "campus_admin",
        "is_active": True,
        "token_version": 0,
    }
    dashboard = {
        "stats": {
            "total": 0, "pending": 0, "approved_today": 0,
            "outside": 0, "returns_today": 0, "overdue": 0,
        },
        "analytics": {
            "monthly": [], "reasons": [], "departments": [],
            "average_approval_hours": None,
        },
        "recent_activity": [],
        "overdue_passes": [],
    }
    permissions = {
        "campus_admin": {"view_dashboard": True},
        "super_admin": {"manage_workflow": True},
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.admin_services._permissions", return_value=permissions),
        patch("modules.gate_pass.routes.admin_services.admin_dashboard", return_value=dashboard),
        patch("modules.gate_pass.routes.services.settings_for_ui", return_value={"reason_types": []}),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        console_response = client.get("/gate-pass/admin/workspace/overview")
        workflow_response = client.get("/gate-pass/admin/api/workflows")

    assert console_response.status_code == 200
    assert b"Campus-scoped operations" in console_response.data
    assert workflow_response.status_code == 403


def test_each_super_admin_workspace_section_renders():
    from modules.gate_pass.admin_services import CAPABILITIES
    from modules.gate_pass import services

    app = create_app()
    app.config["WTF_CSRF_ENABLED"] = False
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Super Admin",
        "email": "super@example.edu",
        "role": "super_admin",
        "is_active": True,
        "token_version": 0,
    }
    ui_settings = {
        "approval_workflow": ["FACULTY", "HOD"],
        "reason_types": ["Medical"],
        "notification_events": {"new_request": True},
        "module_enabled": True,
        "applications_enabled": True,
        "max_advance_days": 365,
        "max_pass_hours": 72,
        "return_qr_validity_days": 30,
        "max_gps_accuracy_m": 100,
        "early_exit_minutes": 15,
        "grace_minutes": 0,
        "require_gate_geofence": False,
        "workflow_version": 1,
        "policy_version": 1,
    }
    raw_settings = {
        **services.DEFAULT_SETTINGS,
        "workflowVersions": [],
        "policyVersions": [],
    }
    dashboard = {
        "stats": {"total": 0, "pending": 0, "approved_today": 0, "outside": 0, "returns_today": 0, "overdue": 0},
        "analytics": {"monthly": [], "reasons": [], "departments": [], "average_approval_hours": None},
        "recent_activity": [],
        "overdue_passes": [],
    }
    empty_page = {"items": [], "total": 0, "limit": 50, "offset": 0}
    report = {
        "passes": empty_page,
        "outside": empty_page,
        "verification": [],
        "analytics": {"departments": [], "average_approval_hours": None},
    }
    permissions = {
        "super_admin": {capability: True for capability in CAPABILITIES},
        "campus_admin": {"manage_operational_settings": False},
        "faculty_staff": {
            "view_passes": True, "view_pending": True, "view_outside": True, "lookup": True,
        },
        "hod": {
            "view_passes": True, "view_pending": True, "view_outside": True, "lookup": True,
        },
    }
    sections = [
        "overview", "passes", "workflows", "permissions", "security",
        "checkpoints", "policies", "reports", "audit", "notifications",
        "system-settings",
    ]

    with ExitStack() as stack:
        stack.enter_context(patch("services.permissions.users.find_one", return_value=user))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services._permissions", return_value=permissions))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.admin_dashboard", return_value=dashboard))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.permission_matrix", return_value=permissions))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.workflow_history", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.workflow_assignment_summary", return_value={
            level: {"assignment_count": 0, "eligible_user_count": 1}
            for level in ("FACULTY", "HOD", "CAMPUS_ADMIN")
        }))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.pending_approvals", return_value=empty_page))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.currently_outside", return_value=empty_page))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.lookup_passes", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.approver_directory", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.department_directory", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.checkpoint_directory", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.security_directory", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.verification_attempt_rows", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.audit_log_rows", return_value=[]))
        stack.enter_context(patch("modules.gate_pass.routes.admin_services.report_data", return_value=report))
        stack.enter_context(patch("modules.gate_pass.routes.services.settings_for_ui", return_value=ui_settings))
        stack.enter_context(patch("modules.gate_pass.routes.services._settings", return_value=raw_settings))
        stack.enter_context(patch("modules.gate_pass.routes.services.list_passes", return_value=empty_page))
        stack.enter_context(patch("modules.gate_pass.routes.services.recent_activity", return_value=[]))
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        responses = [
            client.get(f"/gate-pass/admin/workspace/{section}")
            for section in sections
        ]

    assert [response.status_code for response in responses] == [200] * len(sections)
    workflow_page = responses[sections.index("workflows")]
    assert b"Approval workflow designer" in workflow_page.data
    assert b"gate-workflow-editor.js" in workflow_page.data
    assert b"Current sequence" in workflow_page.data
    security_page = responses[sections.index("security")]
    assert b'name="security_id"' in security_page.data
    assert b"Filter verification attempts" in security_page.data
    assert b'class="gp-admin-checkbox"' in security_page.data
    assert b"Require active geofence" in security_page.data
    permissions_page = responses[sections.index("permissions")]
    assert b"Faculty permissions" in permissions_page.data
    assert b"HOD permissions" in permissions_page.data


def test_super_admin_workflow_validation_reports_missing_approvers_and_bad_stages():
    app = create_app()
    app.config["WTF_CSRF_ENABLED"] = False
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "name": "Super Admin",
        "email": "super@example.edu",
        "role": "super_admin",
        "is_active": True,
        "token_version": 0,
    }
    summary = {
        "FACULTY": {"assignment_count": 0, "eligible_user_count": 2},
        "HOD": {"assignment_count": 0, "eligible_user_count": 0},
        "CAMPUS_ADMIN": {"assignment_count": 1, "eligible_user_count": 1},
    }

    with (
        patch("services.permissions.users.find_one", return_value=user),
        patch("modules.gate_pass.routes.admin_services._permissions", return_value={
            "super_admin": {"manage_workflow": True},
        }),
        patch("modules.gate_pass.routes.admin_services.workflow_assignment_summary", return_value=summary),
    ):
        client = app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["user_id"] = str(user_id)
            browser_session["token_version"] = 0
        valid = client.post("/gate-pass/admin/api/workflows", json={
            "approval_workflow": ["FACULTY", "HOD"],
        })
        invalid = client.post("/gate-pass/admin/api/workflows", json={
            "approval_workflow": ["FACULTY", "FACULTY", "UNSUPPORTED"],
        })

    assert valid.status_code == 200
    assert valid.json["data"]["valid"] is False
    assert "No active COREX approver account is available for Hod." in valid.json["data"]["errors"]
    assert invalid.status_code == 200
    assert invalid.json["data"]["valid"] is False
    assert any("unsupported" in message.lower() for message in invalid.json["data"]["errors"])
    assert any("only appear once" in message for message in invalid.json["data"]["errors"])


def test_campus_admin_cannot_change_global_gate_pass_policies():
    from modules.gate_pass import services

    with patch("modules.gate_pass.services.gate_pass_settings.update_one") as update_settings:
        try:
            services.save_settings(
                {"_id": ObjectId(), "role": "campus_admin"},
                {"approval_workflow": ["FACULTY", "HOD"]},
            )
        except services.GatePassError as error:
            assert error.status == 403
            assert error.code == "forbidden"
        else:
            raise AssertionError("Campus Admin must not change global policies.")

    update_settings.assert_not_called()
