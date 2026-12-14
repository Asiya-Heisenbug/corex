import os
import re
import secrets
import sys
from io import BytesIO
from datetime import timedelta

import pytest
import fitz
from itsdangerous import URLSafeTimedSerializer
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.auth import make_token  # noqa: E402
from app.services import now  # noqa: E402
from app.jobs import process_notifications  # noqa: E402
from app.db import get_db  # noqa: E402

COREX_SSO_SECRET = "test-shared-sso-secret-" + ("c" * 48)


@pytest.fixture()
def app(tmp_path):
    return create_app(
        {"MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name, "TESTING": True, "SERVE_DEMO": False,
         "SEED_DEMO_DATA": True, "ADMIN_EMAIL": "admin@test.edu", "ADMIN_PASSWORD": "adminpass"}
    )


@pytest.fixture()
def client(app):
    return app.test_client()


def future(days=3):
    with_tz = now()
    return (with_tz.date() + timedelta(days=days)).isoformat()


def register(client, email, name="Staff"):
    r = client.post("/api/auth/register", json={"name": name, "email": email, "password": "secret1", "department": "CSE"})
    assert r.status_code == 201, r.get_json()
    return {"Authorization": "Bearer " + r.get_json()["data"]["token"]}


def admin_headers(client):
    r = client.post("/api/auth/login", json={"email": "admin@test.edu", "password": "adminpass"})
    assert r.status_code == 200
    return {"Authorization": "Bearer " + r.get_json()["data"]["token"]}


def login_headers(client, email, password):
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.get_json()
    return {"Authorization": "Bearer " + response.get_json()["data"]["token"]}


def hod_headers(client):
    return login_headers(client, "hod.cse@college.edu", "HOD@123")


def campus_admin_headers(client):
    return login_headers(client, "campus.admin@college.edu", "Campus@123")


def super_admin_headers(client):
    return login_headers(client, "superadmin@college.edu", "Super@123")


def recommend(client, booking_id, remark="Recommended"):
    return client.post(
        f"/api/bookings/{booking_id}/hod-review",
        json={"action": "recommend", "remark": remark},
        headers=hod_headers(client),
    )


def approve_through_flow(client, booking_id, remark="Approved"):
    recommendation = recommend(client, booking_id)
    assert recommendation.status_code == 200, recommendation.get_json()
    return client.post(
        f"/api/bookings/{booking_id}/approve",
        json={"remark": remark},
        headers=campus_admin_headers(client),
    )


def book(client, h, hall_id=1, date=None, start="10:00", end="12:00", **extra):
    body = {"hall_id": hall_id, "title": "Workshop", "date": date or future(), "start_time": start, "end_time": end}
    body.update(extra)
    return client.post("/api/bookings", json=body, headers=h)


# ------------------------------------------------------------------ seed data
def test_seed_has_requested_halls(client):
    data = client.get("/api/blocks").get_json()["data"]
    garden = next(b for b in data if b["name"] == "Garden Block")
    names = [h["name"] for h in garden["halls"]]
    assert names == ["Auditorium 1", "Auditorium 2", "Seminar Hall 1", "Seminar Hall 2", "Seminar Hall 3"]
    assert len(data) >= 4  # extra invented blocks exist too


def test_demo_seed_can_be_disabled_for_existing_mongodb(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://",
        "MONGO_DB_NAME": "seed_disabled_" + tmp_path.name,
        "TESTING": True,
        "SERVE_DEMO": False,
        "SEED_DEMO_DATA": False,
    })

    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM blocks").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0


@pytest.mark.parametrize(
    "role",
    [
        "faculty",
        "student",
        "hod",
        "campus_admin",
        "super_admin",
        "security",
        "event_coordinator",
    ],
)
def test_corex_sso_provisions_user_and_rejects_replayed_handoff(tmp_path, role):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": False,
        "SERVE_DEMO": False,
        "COREX_SSO_SECRET": COREX_SSO_SECRET,
    })
    client = app.test_client()
    token = URLSafeTimedSerializer(
        COREX_SSO_SECRET,
        salt="corex-hall-booking-sso-v1",
    ).dumps({
        "iss": "corex",
        "aud": "hall-booking",
        "sub": "corex-user-123",
        "email": "faculty@example.edu",
        "name": "Faculty Member",
        "role": role,
        "department": "CS",
        "nonce": secrets.token_urlsafe(24),
    })

    response = client.post("/api/auth/sso", data={"token": token})
    profile = client.get("/api/auth/me")
    replay = client.post("/api/auth/sso", data={"token": token})

    assert response.status_code == 303
    assert any("hall_access=" in cookie for cookie in response.headers.getlist("Set-Cookie"))
    assert profile.status_code == 200
    assert profile.get_json()["data"]["email"] == "faculty@example.edu"
    assert profile.get_json()["data"]["role"] == role
    assert replay.status_code == 401
    assert replay.get_json()["error"]["code"] == "replayed_sso_token"


def test_admin_halls_redirects_to_corex_shared_login(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": True,
        "SERVE_DEMO": True,
        "COREX_LOGIN_URL": "https://corex.example.edu/auth/login",
    })

    response = app.test_client().get("/admin/halls")

    assert response.status_code == 302
    assert response.headers["Location"] == (
        "https://corex.example.edu/auth/login"
        "?module=hall_booking&next=%2Fhall-booking%2Fmanage%2F"
    )
    assert response.headers["Cache-Control"] == "no-store"


def test_corex_sso_returns_super_admin_to_hall_management(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": False,
        "SERVE_DEMO": True,
        "COREX_SSO_SECRET": COREX_SSO_SECRET,
        "AUTH_COOKIE_SECURE": False,
    })
    token = URLSafeTimedSerializer(
        COREX_SSO_SECRET,
        salt="corex-hall-booking-sso-v1",
    ).dumps({
        "iss": "corex",
        "aud": "hall-booking",
        "sub": "corex-admin-123",
        "email": "admin@example.edu",
        "name": "Hall Manager",
        "role": "super_admin",
        "department": None,
        "nonce": secrets.token_urlsafe(24),
        "next": "/admin/halls",
    })
    client = app.test_client()

    response = client.post("/api/auth/sso", data={"token": token})
    page = client.get("/admin/halls")

    assert response.status_code == 303
    assert response.headers["Location"] == "/admin/halls"
    assert page.status_code == 200
    assert b"Hall Management" in page.data


def test_corex_sso_rejects_hall_management_return_for_non_super_admin(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": True,
        "SERVE_DEMO": True,
        "COREX_SSO_SECRET": COREX_SSO_SECRET,
    })
    token = URLSafeTimedSerializer(
        COREX_SSO_SECRET,
        salt="corex-hall-booking-sso-v1",
    ).dumps({
        "iss": "corex",
        "aud": "hall-booking",
        "sub": "corex-faculty-123",
        "email": "faculty@example.edu",
        "name": "Faculty Member",
        "role": "faculty",
        "department": "CS",
        "nonce": secrets.token_urlsafe(24),
        "next": "/admin/halls",
    })

    response = app.test_client().post("/api/auth/sso", data={"token": token})

    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "forbidden"


def test_maintenance_cannot_log_in_or_read_hall_booking_data(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": True,
        "SERVE_DEMO": False,
    })
    with app.app_context():
        db = get_db()
        db.execute(
            "INSERT INTO users (name,email,password_hash,role,is_active) VALUES (?,?,?,?,1)",
            (
                "Maintenance Staff",
                "maintenance@example.edu",
                generate_password_hash("maintenance-password"),
                "maintenance",
            ),
        )
        user_id = db.execute(
            "SELECT id FROM users WHERE email=?",
            ("maintenance@example.edu",),
        ).fetchone()["id"]
        token = make_token(user_id)

    client = app.test_client()
    login = client.post(
        "/api/auth/login",
        json={"email": "maintenance@example.edu", "password": "maintenance-password"},
    )
    read = client.get("/api/blocks", headers={"Authorization": f"Bearer {token}"})

    assert login.status_code == 403
    assert login.get_json()["error"]["code"] == "forbidden"
    assert read.status_code == 403
    assert read.get_json()["error"]["code"] == "forbidden"


def test_expired_browser_handoff_returns_to_hall_booking_login(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": True,
        "SERVE_DEMO": False,
        "COREX_SSO_SECRET": COREX_SSO_SECRET,
        "COREX_LOGIN_URL": "https://corex.example.edu/auth/login",
    })

    response = app.test_client().post(
        "/api/auth/sso",
        data={"token": "expired-or-invalid"},
        headers={"Accept": "text/html"},
    )

    assert response.status_code == 303
    assert response.headers["Location"] == (
        "https://corex.example.edu/auth/login?module=hall_booking"
    )


def test_corex_sso_does_not_reactivate_disabled_hall_booking_account(tmp_path):
    app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": tmp_path.name,
        "TESTING": True,
        "SERVE_DEMO": False,
        "COREX_SSO_SECRET": COREX_SSO_SECRET,
    })
    with app.app_context():
        db = get_db()
        db.execute(
            "INSERT INTO users (name,email,password_hash,role,is_active) VALUES (?,?,?,?,0)",
            ("Disabled User", "disabled@example.edu", "unused", "faculty"),
        )
    token = URLSafeTimedSerializer(
        COREX_SSO_SECRET,
        salt="corex-hall-booking-sso-v1",
    ).dumps({
        "iss": "corex",
        "aud": "hall-booking",
        "sub": "corex-disabled-user",
        "email": "disabled@example.edu",
        "name": "Disabled User",
        "role": "faculty",
        "department": "CS",
        "nonce": secrets.token_urlsafe(24),
    })

    response = app.test_client().post("/api/auth/sso", data={"token": token})

    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "account_disabled"
    with app.app_context():
        db = get_db()
        account = db.execute(
            "SELECT is_active,corex_user_id FROM users WHERE email=?",
            ("disabled@example.edu",),
        ).fetchone()
    assert account["is_active"] == 0
    assert account["corex_user_id"] is None


def test_hall_filters(client):
    r = client.get("/api/halls?min_capacity=300").get_json()["data"]
    assert r and all(h["capacity"] >= 300 for h in r)
    r = client.get("/api/halls?type=seminar_hall&block_id=1").get_json()["data"]
    assert len(r) == 3


def test_super_admin_can_create_halls_and_new_active_halls_appear_in_booking_picker(client):
    response = client.post(
        "/api/admin/halls",
        headers=super_admin_headers(client),
        json={
            "block_id": 1,
            "name": "New Research Hall",
            "type": "conference_hall",
            "capacity": 120,
            "building": "Science Block",
            "floor": "Third Floor",
            "description": "A newly constructed research venue.",
            "facilities": ["Projector", "Wi-Fi"],
            "seating_arrangement": "theatre",
            "area_sqft": 2400,
            "special_instructions": "No food or drinks.",
        },
    )

    assert response.status_code == 201
    created = response.get_json()["data"]
    assert created["capacity"] == 120
    assert created["floor"] == "Third Floor"
    assert created["facilities"] == ["Projector", "Wi-Fi"]
    assert created["seating_arrangement"] == "theatre"
    picker_halls = client.get("/api/blocks").get_json()["data"]
    garden_block = next(block for block in picker_halls if block["id"] == 1)
    assert created["id"] in [hall["id"] for hall in garden_block["halls"]]


def test_inactive_hall_created_by_super_admin_is_not_bookable(client):
    invalid_status = client.post(
        "/api/admin/halls",
        headers=super_admin_headers(client),
        json={
            "block_id": 1,
            "name": "Invalid Status Hall",
            "capacity": 40,
            "status": "closed",
        },
    )
    assert invalid_status.status_code == 422

    response = client.post(
        "/api/admin/halls",
        headers=super_admin_headers(client),
        json={
            "block_id": 1,
            "name": "Closed Research Hall",
            "capacity": 40,
            "status": "inactive",
        },
    )

    assert response.status_code == 201
    created = response.get_json()["data"]
    assert created["status"] == "inactive"
    assert created["is_active"] is False
    all_halls = client.get("/api/halls").get_json()["data"]
    assert created["id"] not in [hall["id"] for hall in all_halls]


def test_only_super_admin_can_manage_hall_details(client):
    campus_admin = campus_admin_headers(client)
    body = {"block_id": 1, "name": "Campus Admin Hall", "capacity": 20}

    assert client.post("/api/admin/halls", headers=campus_admin, json=body).status_code == 403
    assert client.put("/api/admin/halls/1", headers=campus_admin, json={"capacity": 80}).status_code == 403
    assert client.put(
        "/api/admin/halls/1/status",
        headers=campus_admin,
        json={"status": "inactive"},
    ).status_code == 403
    assert client.post("/api/halls", headers=campus_admin, json=body).status_code == 403
    assert client.put("/api/halls/1", headers=campus_admin, json={"capacity": 80}).status_code == 403
    assert client.post("/api/admin/halls/1/photos", headers=campus_admin).status_code == 403
    assert client.delete(
        "/api/admin/halls/1/photos/hall_1_0123456789abcdef0123456789abcdef.png",
        headers=campus_admin,
    ).status_code == 403


def test_hall_pdf_and_uploaded_images_are_available_to_booking_users(client, tmp_path, monkeypatch):
    photo_dir = tmp_path / "hall_photos"
    photo_dir.mkdir()
    monkeypatch.setattr("app.routes.admin_hall_routes.PHOTO_DIR", photo_dir)
    super_admin = super_admin_headers(client)
    created = client.post(
        "/api/admin/halls",
        headers=super_admin,
        json={
            "block_id": 1,
            "name": "Gallery Research Hall",
            "capacity": 65,
            "building": "Science Block",
            "floor": "Third Floor",
            "facilities": ["Projector", "Wi-Fi"],
        },
    )
    assert created.status_code == 201
    hall_id = created.get_json()["data"]["id"]
    image_doc = fitz.open()
    image_page = image_doc.new_page(width=32, height=24)
    image_page.draw_rect(fitz.Rect(0, 0, 32, 24), color=None, fill=(0.1, 0.34, 0.65))
    image_bytes = image_page.get_pixmap().tobytes("png")
    image_doc.close()
    uploaded = client.post(
        f"/api/admin/halls/{hall_id}/photos",
        headers=super_admin,
        data={
            "photos": [
                (BytesIO(image_bytes), "hall-front.png"),
                (BytesIO(image_bytes), "hall-seating.png"),
            ],
        },
        content_type="multipart/form-data",
    )
    assert uploaded.status_code == 200

    booking_user = register(client, "hall.viewer@example.edu")
    halls = client.get("/api/halls").get_json()["data"]
    hall = next(item for item in halls if item["id"] == hall_id)
    assert len(hall["photos"]) == 2
    assert hall["photos"][0].startswith("/api/admin/hall-photos/")
    photo_response = client.get(hall["photos"][0], headers=booking_user)
    assert photo_response.status_code == 200
    assert photo_response.mimetype == "image/png"

    pdf_response = client.get(f"/api/admin/halls/{hall_id}/pdf", headers=booking_user)
    assert pdf_response.status_code == 200
    pdf = fitz.open(stream=pdf_response.data, filetype="pdf")
    text = "\n".join(page.get_text() for page in pdf)
    assert len(pdf) == 2
    assert "Page 1 of 2" in text
    assert "Photo 1 of 2" in text
    assert "Photo 2 of 2" in text
    assert "Gallery Research Hall" in text
    assert "65 persons" in text
    assert "Science Block" in text
    assert "Third Floor" in text
    assert "Projector" in text
    assert len(pdf[1].get_images()) == 2

    filenames = client.get(
        f"/api/admin/halls/{hall_id}",
        headers=super_admin,
    ).get_json()["data"]["photo_filenames"]
    removed = client.delete(
        f"/api/admin/halls/{hall_id}/photos/{filenames[0]}",
        headers=super_admin,
    )
    assert removed.status_code == 200
    assert len(removed.get_json()["data"]["photos"]) == 1


# ------------------------------------------------------------------ auth
def test_auth_flow(client):
    h = register(client, "a@x.com")
    assert client.get("/api/auth/me", headers=h).get_json()["data"]["email"] == "a@x.com"
    assert client.post("/api/auth/register", json={"name": "x", "email": "a@x.com", "password": "secret1"}).status_code == 409
    assert client.post("/api/auth/login", json={"email": "a@x.com", "password": "bad"}).status_code == 401
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/users", headers=h).status_code == 403


def test_admin_assigns_only_active_same_department_faculty_as_student_mentor(client):
    admin = admin_headers(client)
    users = client.get("/api/users", headers=admin).get_json()["data"]
    faculty = next(user for user in users if user["role"] == "faculty" and user["department"] == "CSE")
    hod = next(user for user in users if user["role"] == "hod" and user["department"] == "CSE")
    created = client.post(
        "/api/users",
        headers=admin,
        json={
            "name": "Gate Pass Student",
            "email": "gate.student@test.edu",
            "temporary_password": "temporary123",
            "role": "student",
            "department": "CSE",
        },
    )
    assert created.status_code == 201
    student_id = created.get_json()["data"]["id"]

    assigned = client.put(
        f"/api/users/{student_id}", headers=admin, json={"mentor_id": faculty["id"]}
    )
    assert assigned.status_code == 200
    assert assigned.get_json()["data"]["mentor_id"] == faculty["id"]
    assert client.put(
        f"/api/users/{student_id}", headers=admin, json={"mentor_id": hod["id"]}
    ).status_code == 422


# ------------------------------------------------------------------ booking lifecycle
def test_full_lifecycle(client):
    user, hod, admin = register(client, "u@x.com"), hod_headers(client), campus_admin_headers(client)
    r = book(client, user)
    assert r.status_code == 201
    b = r.get_json()["data"]
    assert b["status"] == "PENDING_HOD" and b["hall"]["name"] == "Auditorium 1"

    # Pending requests are soft holds until actioned or expired.
    chk = client.post("/api/availability/check", json={"hall_id": 1, "date": future(), "start_time": "10:00", "end_time": "11:00"})
    assert chk.get_json()["data"]["available"] is False
    assert chk.get_json()["data"]["reason"]

    # HOD and requester are notified at submission.
    assert client.get("/api/notifications?unread=1", headers=hod).get_json()["meta"]["unread_count"] >= 1
    assert any(n["type"] == "booking_submitted" for n in client.get("/api/notifications", headers=user).get_json()["data"])

    # HOD recommendation -> Campus Admin approval -> slot is blocked.
    recommendation = client.post(
        f"/api/bookings/{b['id']}/hod-review", json={"action": "recommend"}, headers=hod
    )
    assert recommendation.status_code == 200
    assert recommendation.get_json()["data"]["status"] == "PENDING_ADMIN"
    assert client.get(
        "/api/notifications?unread=1", headers=admin
    ).get_json()["meta"]["unread_count"] >= 1
    ap = client.post(f"/api/bookings/{b['id']}/approve", json={"remark": "Enjoy"}, headers=admin)
    assert ap.status_code == 200 and ap.get_json()["data"]["status"] == "APPROVED"
    chk = client.post("/api/availability/check", json={"hall_id": 1, "date": future(), "start_time": "11:00", "end_time": "13:00"})
    assert chk.get_json()["data"]["available"] is False
    assert any(n["type"] == "booking_approved" for n in client.get("/api/notifications", headers=user).get_json()["data"])

    # Approved bookings block overlaps; back-to-back requests remain allowed.
    other = register(client, "o@x.com")
    assert book(client, other, start="11:00", end="13:00").status_code == 409
    assert book(client, other, start="10:00", end="12:00").status_code == 409
    assert book(client, other, start="12:00", end="13:00").status_code == 201
    assert book(client, other, start="08:00", end="10:00").status_code == 201

    # cancel frees the slot
    c = client.post(f"/api/bookings/{b['id']}/cancel", json={"reason": "Plans changed"}, headers=user)
    assert c.status_code == 200 and c.get_json()["data"]["status"] == "CANCELLED"
    assert book(client, other, start="10:00", end="12:00").status_code == 201
    assert client.post(f"/api/bookings/{b['id']}/cancel", headers=user).status_code == 409


def test_pending_booking_soft_holds_slot(client):
    admin = campus_admin_headers(client)
    u1, u2 = register(client, "1@x.com"), register(client, "2@x.com")
    b1 = book(client, u1, start="09:00", end="11:00").get_json()["data"]
    response = book(client, u2, start="10:00", end="12:00")
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "slot_unavailable"
    assert approve_through_flow(client, b1["id"]).status_code == 200


def test_hod_reject_needs_reason_and_notifies(client):
    hod, u = hod_headers(client), register(client, "r@x.com")
    b = book(client, u).get_json()["data"]
    assert client.post(
        f"/api/bookings/{b['id']}/hod-review", json={"action": "reject"}, headers=hod
    ).status_code == 422
    r = client.post(
        f"/api/bookings/{b['id']}/hod-review",
        json={"action": "reject", "remark": "Exam week"},
        headers=hod,
    )
    assert r.get_json()["data"]["status"] == "REJECTED_BY_HOD"
    notes = client.get("/api/notifications", headers=u).get_json()["data"]
    assert any("Exam week" in n["message"] for n in notes)


def test_admin_booking_auto_approved(client):
    admin = admin_headers(client)
    r = book(client, admin, hall_id=2)
    assert r.get_json()["data"]["status"] == "APPROVED"


# ------------------------------------------------------------------ validation
@pytest.mark.parametrize(
    "kwargs,code",
    [
        ({"date": (now().date() - timedelta(days=1)).isoformat()}, "past_date"),
        ({"start": "07:00", "end": "09:00"}, "outside_hours"),
        ({"start": "19:00", "end": "21:00"}, "outside_hours"),
        ({"start": "12:00", "end": "11:00"}, "validation_error"),
        ({"start": "10:10", "end": "11:00"}, "validation_error"),
        ({"date": future(500)}, "too_far_ahead"),
        ({"attendees": 9999}, "capacity_exceeded"),
    ],
)
def test_validation_rules(client, kwargs, code):
    u = register(client, "v@x.com")
    r = book(client, u, **kwargs)
    assert r.status_code == 422, r.get_json()
    assert r.get_json()["error"]["code"] == code


def test_bad_inputs(client):
    u = register(client, "b@x.com")
    assert client.post("/api/bookings", json={}, headers=u).status_code == 422
    assert book(client, u, hall_id=9999).status_code == 404
    assert book(client, u, date="12-31-2030").status_code == 422
    assert book(client, u, start="25:00").status_code == 422
    assert book(client, u, title="   ").status_code == 422
    assert client.post("/api/auth/register", json={"name": "   ", "email": "blank@x.com", "password": "secret1"}).status_code == 422
    assert client.post("/api/halls", json={"block_id": 1, "name": "   ", "capacity": 20}, headers=super_admin_headers(client)).status_code == 422
    assert client.post("/api/bookings", json={"hall_id": 1}).status_code == 401


# ------------------------------------------------------------------ permissions / lists
def test_users_only_see_own_bookings(client):
    a, b = register(client, "a1@x.com"), register(client, "b1@x.com")
    bk = book(client, a).get_json()["data"]
    assert client.get(f"/api/bookings/{bk['id']}", headers=b).status_code == 403
    assert client.post(f"/api/bookings/{bk['id']}/cancel", headers=b).status_code == 403
    assert client.post(f"/api/bookings/{bk['id']}/approve", headers=b).status_code == 403
    assert client.get("/api/bookings", headers=b).get_json()["meta"]["total"] == 0
    assert client.get("/api/bookings", headers=a).get_json()["meta"]["total"] == 1
    assert client.get("/api/bookings", headers=admin_headers(client)).get_json()["meta"]["total"] == 1


def test_filters_and_edit(client):
    u = register(client, "e@x.com")
    b = book(client, u).get_json()["data"]
    r = client.put(f"/api/bookings/{b['id']}", json={"start_time": "14:00", "end_time": "15:00", "title": "New"}, headers=u)
    assert r.status_code == 200 and r.get_json()["data"]["start_time"] == "14:00"
    lst = client.get(f"/api/bookings?status=pending&hall_id=1&date={future()}", headers=u).get_json()
    assert lst["meta"]["total"] == 1
    assert approve_through_flow(client, b["id"]).status_code == 200
    assert client.put(f"/api/bookings/{b['id']}", json={"title": "x"}, headers=u).status_code == 409


def test_availability_and_search(client):
    admin = admin_headers(client)
    book(client, admin, start="09:00", end="10:30")
    d = client.get(f"/api/halls/1/availability?date={future()}").get_json()["data"]
    assert d["free_ranges"][0] == {"start_time": "08:00", "end_time": "09:00"}
    assert d["free_ranges"][1]["start_time"] == "10:30"
    states = {s["start_time"]: s["status"] for s in d["slots"]}
    assert states["09:00"] == "booked" and states["10:00"] == "booked" and states["10:30"] == "free"
    assert "title" not in d["bookings"][0]  # anonymous callers get no details

    free = client.get(f"/api/availability/search?date={future()}&start_time=09:00&end_time=10:00&min_capacity=300").get_json()["data"]
    assert 1 not in [h["id"] for h in free] and 2 in [h["id"] for h in free]


def test_calendar_feed(client):
    admin = admin_headers(client)
    book(client, admin)
    ev = client.get(f"/api/bookings/calendar?date_from={future()}&date_to={future()}").get_json()["data"]
    assert len(ev) == 1 and "title" not in ev[0]
    ev = client.get(f"/api/bookings/calendar?date_from={future()}&date_to={future()}", headers=admin).get_json()["data"]
    assert ev[0]["title"] == "Workshop"


def test_admin_hall_management_and_inactive_hall(client):
    admin, super_admin, u = admin_headers(client), super_admin_headers(client), register(client, "m@x.com")
    r = client.post("/api/halls", json={"block_id": 1, "name": "Seminar Hall 9", "capacity": 40, "facilities": ["Projector"]}, headers=super_admin)
    assert r.status_code == 201
    hid = r.get_json()["data"]["id"]
    assert client.post("/api/halls", json={"block_id": 1, "name": "Seminar Hall 9", "capacity": 40}, headers=super_admin).status_code == 409
    assert client.post("/api/halls", json={"block_id": 1, "name": "X", "capacity": 4}, headers=u).status_code == 403
    client.put(f"/api/halls/{hid}", json={"is_active": False}, headers=super_admin)
    inactive_hall = client.get(f"/api/admin/halls/{hid}", headers=super_admin).get_json()["data"]
    assert inactive_hall["is_active"] is False
    assert inactive_hall["status"] == "inactive"
    assert book(client, u, hall_id=hid).status_code == 409
    assert client.post("/api/blocks", json={"name": "Maple Block"}, headers=admin).status_code == 201


def test_stats_and_cors(client):
    admin = admin_headers(client)
    book(client, admin)
    s = client.get("/api/bookings/stats/summary", headers=admin).get_json()["data"]
    assert s["by_status"]["APPROVED"] == 1
    r = client.options("/api/bookings", headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 204 and r.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
    assert client.get("/api/nope").get_json()["success"] is False


def test_hod_review_advances_to_campus_approval(client):
    admin = admin_headers(client)
    faculty = register(client, "faculty@test.edu")
    users = client.get("/api/users", headers=admin).get_json()["data"]
    faculty_id = next(u["id"] for u in users if u["email"] == "faculty@test.edu")
    client.put(f"/api/users/{faculty_id}", json={"role": "faculty", "department": "CSE"}, headers=admin)
    booking = book(client, faculty).get_json()["data"]
    assert booking["status"] == "PENDING_HOD"
    reviewed = client.post(
        f"/api/bookings/{booking['id']}/hod-review",
        json={"action": "recommend", "remark": "Recommended by HOD"},
        headers=hod_headers(client),
    )
    assert reviewed.status_code == 200
    assert reviewed.get_json()["data"]["status"] == "PENDING_ADMIN"
    approved = client.post(
        f"/api/bookings/{booking['id']}/approve", headers=campus_admin_headers(client)
    )
    assert approved.get_json()["data"]["status"] == "APPROVED"


def test_hod_queue_is_department_scoped_and_hod_only(client):
    admin = admin_headers(client)
    cse_user = register(client, "request-cse@test.edu")
    other_user = register(client, "request-other@test.edu")
    users = client.get("/api/users", headers=admin).get_json()["data"]
    other_id = next(item["id"] for item in users if item["email"] == "request-other@test.edu")
    client.put(
        f"/api/users/{other_id}",
        json={"role": "faculty", "department": "ARTS"},
        headers=admin,
    )
    own_department = book(client, cse_user).get_json()["data"]
    other_department = book(client, other_user, start="14:00", end="16:00").get_json()["data"]

    pending = client.get("/api/bookings/hod/pending", headers=hod_headers(client))
    assert pending.status_code == 200
    assert [row["id"] for row in pending.get_json()["data"]] == [own_department["id"]]
    cross_department = client.post(
        f"/api/bookings/{other_department['id']}/hod-review",
        json={"action": "recommend"},
        headers=hod_headers(client),
    )
    assert cross_department.status_code == 403
    assert client.get("/api/bookings/hod/pending", headers=admin).status_code == 403


def test_only_campus_admin_can_approve_after_hod_recommendation(client):
    user = register(client, "approval-order@test.edu")
    booking = book(client, user).get_json()["data"]
    booking_id = booking["id"]
    admin = admin_headers(client)
    campus_admin = campus_admin_headers(client)

    assert client.post(f"/api/bookings/{booking_id}/approve", headers=campus_admin).status_code == 409
    assert client.post(f"/api/bookings/{booking_id}/approve", headers=admin).status_code == 403
    recommendation = recommend(client, booking_id)
    assert recommendation.status_code == 200
    assert client.post(f"/api/bookings/{booking_id}/approve", headers=admin).status_code == 403
    approved = client.post(f"/api/bookings/{booking_id}/approve", headers=campus_admin)
    assert approved.status_code == 200
    assert approved.get_json()["data"]["status"] == "APPROVED"


def test_campus_admin_rejection_requires_reason_and_notifies_hod(client):
    user = register(client, "admin-reject@test.edu")
    booking = book(client, user).get_json()["data"]
    assert recommend(client, booking["id"]).status_code == 200
    path = f"/api/bookings/{booking['id']}/reject"
    campus_admin = campus_admin_headers(client)
    assert client.post(path, json={}, headers=campus_admin).status_code == 422
    rejected = client.post(path, json={"reason": "Venue reserved for exams"}, headers=campus_admin)
    assert rejected.status_code == 200
    assert rejected.get_json()["data"]["status"] == "REJECTED_BY_ADMIN"
    assert any(
        "Venue reserved for exams" in note["message"]
        for note in client.get("/api/notifications", headers=hod_headers(client)).get_json()["data"]
    )


def test_approval_rechecks_conflicts_before_commit(app, client):
    user = register(client, "conflict-request@test.edu")
    date = future()
    booking = book(client, user, date=date).get_json()["data"]
    assert recommend(client, booking["id"]).status_code == 200

    with app.app_context():
        get_db().execute("UPDATE bookings SET status='CANCELLED' WHERE id=?", (booking["id"],))
    assert book(client, admin_headers(client), date=date).status_code == 201
    with app.app_context():
        get_db().execute("UPDATE bookings SET status='PENDING_ADMIN' WHERE id=?", (booking["id"],))

    response = client.post(
        f"/api/bookings/{booking['id']}/approve", headers=campus_admin_headers(client)
    )
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "slot_unavailable"


def test_notification_failure_does_not_abort_booking(app, client, monkeypatch):
    import app.notifications as notification_module

    app.config["SMTP_HOST"] = "smtp.example.test"

    def fail_queue_email(*_args, **_kwargs):
        raise RuntimeError("mail queue down")

    monkeypatch.setattr(notification_module, "queue_email", fail_queue_email)
    user = register(client, "notification-failure@test.edu")
    response = book(client, user)
    assert response.status_code == 201
    assert response.get_json()["data"]["status"] == "PENDING_HOD"


def test_notification_read_endpoints(client):
    user = register(client, "notification-read@test.edu")
    booking = book(client, user).get_json()["data"]
    assert recommend(client, booking["id"]).status_code == 200
    inbox = client.get("/api/notifications", headers=user).get_json()["data"]
    notification_id = inbox[0]["id"]
    assert client.post(f"/api/notifications/{notification_id}/read", headers=user).status_code == 200
    assert client.post("/api/notifications/read-all", headers=user).status_code == 200
    assert client.get("/api/notifications?unread=1", headers=user).get_json()["meta"]["unread_count"] == 0


def test_blocked_slot_and_waitlist(client):
    admin = admin_headers(client)
    blocked = client.post(
        "/api/halls/1/blocked-slots",
        json={"start_at": future() + "T10:00:00", "end_at": future() + "T12:00:00", "reason": "Maintenance"},
        headers=admin,
    )
    assert blocked.status_code == 201
    check = client.post("/api/availability/check", json={
        "hall_id": 1, "date": future(), "start_time": "10:30", "end_time": "11:30",
    })
    assert check.get_json()["data"]["available"] is False

    user = register(client, "wait@test.edu")
    joined = client.post("/api/bookings/waitlist", json={
        "hall_id": 1, "date": future(), "start_time": "10:30", "end_time": "11:30",
    }, headers=user)
    assert joined.status_code == 201


def test_weekly_recurring_bookings_skip_only_conflicting_dates(client):
    admin = admin_headers(client)
    user = register(client, "weekly@test.edu")
    date = future(5)
    assert book(client, admin, date=date, start="10:00", end="11:00").status_code == 201
    response = client.post("/api/bookings", json={
        "hall_id": 1, "title": "Weekly class", "date": date,
        "start_time": "10:00", "end_time": "11:00",
        "recurrence": {"frequency": "weekly", "weeks": 3, "skip_conflicts": True},
    }, headers=user)
    assert response.status_code == 201
    body = response.get_json()
    assert len(body["meta"]["occurrences"]) == 2
    assert body["meta"]["skipped_dates"] == [date]
    assert body["meta"]["series_id"]


def test_recurring_conflict_rolls_back_without_skip_option(client):
    admin = admin_headers(client)
    user = register(client, "weekly-atomic@test.edu")
    date = future(5)
    book(client, admin, date=date, start="10:00", end="11:00")
    response = client.post("/api/bookings", json={
        "hall_id": 1, "title": "Weekly class", "date": date,
        "start_time": "10:00", "end_time": "11:00",
        "recurrence": {"frequency": "weekly", "weeks": 3},
    }, headers=user)
    assert response.status_code == 409
    assert client.get("/api/bookings", headers=user).get_json()["meta"]["total"] == 0


def test_hall_buffer_prevents_back_to_back_booking(client):
    admin = admin_headers(client)
    super_admin = super_admin_headers(client)
    user = register(client, "buffer@test.edu")
    date = future()
    assert client.put("/api/halls/1", json={"buffer_minutes": 30}, headers=super_admin).status_code == 200
    assert book(client, admin, date=date, start="10:00", end="11:00").status_code == 201
    assert book(client, user, date=date, start="11:00", end="12:00").status_code == 409
    assert book(client, user, date=date, start="11:30", end="12:30").status_code == 201


def test_expired_pending_requests_are_rejected_by_worker(app, client):
    user = register(client, "expires@test.edu")
    booking = book(client, user).get_json()["data"]
    with app.app_context():
        get_db().execute(
            "UPDATE bookings SET expires_at=datetime('now','-1 minute') WHERE id=?",
            (booking["id"],),
        )
    result = process_notifications(app)
    assert result["expired_requests"] == 1
    assert client.get(f"/api/bookings/{booking['id']}", headers=user).get_json()["data"]["status"] == "REJECTED_BY_ADMIN"


def test_password_reset_is_generic_and_one_time(app, client):
    register(client, "reset@test.edu")
    response = client.post("/api/auth/forgot-password", json={"email": "reset@test.edu"})
    assert "If that account exists" in response.get_json()["data"]["message"]
    with app.app_context():
        body = get_db().execute("SELECT body FROM email_outbox ORDER BY id DESC LIMIT 1").fetchone()["body"]
    token = re.search(r"reset_token=([^\s]+)", body).group(1)
    reset = client.post("/api/auth/reset-password", json={
        "token": token, "new_password": "updated-password-123",
    })
    assert reset.status_code == 200
    assert client.post("/api/auth/reset-password", json={
        "token": token, "new_password": "another-password-123",
    }).status_code == 400
    assert client.post("/api/auth/login", json={
        "email": "reset@test.edu", "password": "updated-password-123",
    }).status_code == 200


def test_cookie_auth_requires_csrf_and_refreshes(app, tmp_path):
    cookie_app = create_app({
        "MONGO_URI": "mongomock://", "MONGO_DB_NAME": "cookie_" + tmp_path.name, "SERVE_DEMO": False,
        "SEED_DEMO_DATA": True,
        "ADMIN_EMAIL": "cookie@test.edu", "ADMIN_PASSWORD": "cookie-password",
        "AUTH_COOKIE_SECURE": True,
    })
    cookie_client = cookie_app.test_client()
    cookie_client.set_cookie("hall_csrf", "stale-csrf-token", path="/api")
    response = cookie_client.post("/api/auth/login", json={
        "email": "cookie@test.edu", "password": "cookie-password",
    })
    assert response.status_code == 200
    cookie_headers = response.headers.getlist("Set-Cookie")
    assert any("hall_access=" in item and "HttpOnly" in item and "Secure" in item for item in cookie_headers)
    assert any("hall_csrf=" in item and "Max-Age=0" in item and "Path=/api" in item for item in cookie_headers)
    assert cookie_client.get_cookie("hall_csrf", path="/api") is None
    csrf = cookie_client.get_cookie("hall_csrf", path="/").value
    refreshed = cookie_client.post("/api/auth/refresh", headers={"X-CSRF-Token": csrf})
    assert refreshed.status_code == 200
    csrf = cookie_client.get_cookie("hall_csrf", path="/").value
    assert cookie_client.post("/api/auth/change-password", json={
        "current_password": "cookie-password", "new_password": "new-cookie-password",
    }).status_code == 403
    csrf = cookie_client.get_cookie("hall_csrf", path="/").value
    changed = cookie_client.post("/api/auth/change-password", json={
        "current_password": "cookie-password", "new_password": "new-cookie-password",
    }, headers={"X-CSRF-Token": csrf})
    assert changed.status_code == 200


def test_seat_layout_is_database_sized_and_reservations_are_unique(client):
    users = register(client, "seat-one@test.edu"), register(client, "seat-two@test.edu")
    blocks = client.get("/api/blocks").get_json()["data"]
    evening = next(block for block in blocks if block["name"] == "Evening Block")
    hall = next(item for item in evening["halls"] if item["name"] == "Seminar Hall 1")
    assert hall["capacity"] == 70 and hall["floor"] == "Second Floor"
    date = future()

    layout = client.get(
        f"/api/halls/{hall['id']}/seat-layout?date={date}&session=evening",
        headers=users[0],
    ).get_json()["data"]
    assert len(layout["seats"]) == layout["hall"]["capacity"] == 70
    assert layout["seats"][0]["row"] == "A"
    assert layout["seats"][-1]["number"] == 70

    reserved = client.post("/api/seat-reservations", json={
        "hall_id": hall["id"], "date": date, "session": "evening", "seats": [1, 2],
    }, headers=users[0])
    assert reserved.status_code == 201
    assert book(
        client, register(client, "whole-hall@test.edu"), hall_id=hall["id"],
        date=date, start="16:00", end="18:00",
    ).status_code == 409
    check = client.post("/api/availability/check", json={
        "hall_id": hall["id"], "date": date, "start_time": "16:00", "end_time": "17:00",
    })
    assert check.get_json()["data"]["available"] is False
    owner_layout = client.get(
        f"/api/halls/{hall['id']}/seat-layout?date={date}&session=evening",
        headers=users[0],
    ).get_json()["data"]
    assert owner_layout["seats"][0]["status"] == "mine"
    other_layout = client.get(
        f"/api/halls/{hall['id']}/seat-layout?date={date}&session=evening",
        headers=users[1],
    ).get_json()["data"]
    assert other_layout["seats"][0]["status"] == "booked"
    duplicate = client.post("/api/seat-reservations", json={
        "hall_id": hall["id"], "date": date, "session": "evening", "seats": [2, 3],
    }, headers=users[1])
    assert duplicate.status_code == 409
    assert duplicate.get_json()["error"]["code"] == "seat_unavailable"
    assert client.post("/api/seat-reservations", json={
        "hall_id": hall["id"], "date": date, "session": "evening", "seats": [71],
    }, headers=users[1]).status_code == 422
