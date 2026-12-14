import sys
from pathlib import Path
import re
from unittest.mock import patch

import bcrypt
from bson import ObjectId

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app
from services.passwords import hash_password, password_meets_policy, verify_password


def test_argon2id_hash_verifies_and_rejects_wrong_password():
    encoded = hash_password("a unique and memorable password 42!")

    assert encoded.startswith("$argon2id$")
    assert verify_password("a unique and memorable password 42!", encoded) == (True, False)
    assert verify_password("wrong password", encoded) == (False, False)


def test_legacy_bcrypt_hash_is_verified_and_marked_for_upgrade():
    encoded = bcrypt.hashpw(b"legacy password", bcrypt.gensalt()).decode("ascii")

    assert verify_password("legacy password", encoded) == (True, True)
    assert verify_password("incorrect", encoded) == (False, False)
    assert verify_password("anything", "unsupported-hash") == (False, False)


def test_password_policy_rejects_common_and_account_related_passwords():
    assert not password_meets_policy("Password123!")
    assert not password_meets_policy(
        "Asiya2026!",
        ("Asiya", "corex@example.edu"),
    )
    assert password_meets_policy("correct horse battery staple 73!")


def test_successful_bcrypt_login_upgrades_hash_to_argon2id():
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "email": "person@example.edu",
        "password_hash": bcrypt.hashpw(b"legacy password", bcrypt.gensalt()).decode("ascii"),
        "role": "student",
        "is_active": True,
        "token_version": 0,
    }
    app = create_app()
    client = app.test_client()

    with (
        patch("modules.auth.routes.users.find_one", return_value=user),
        patch("modules.auth.routes.users.update_one") as update_one,
        patch("modules.auth.routes.log_action"),
        patch("services.auth_rate_limit.api_auth_ip_limits.find_one_and_update", return_value={"attempts": 1}),
    ):
        login_page = client.get("/auth/login")
        csrf_token = re.search(
            rb'<meta name="csrf-token" content="([^"]+)"',
            login_page.data,
        ).group(1).decode()
        response = client.post(
            "/auth/login",
            data={
                "email": user["email"],
                "password": "legacy password",
                "csrf_token": csrf_token,
            },
        )

    assert response.status_code == 302
    upgraded_hash = update_one.call_args_list[0].args[1]["$set"]["password_hash"]
    assert upgraded_hash.startswith("$argon2id$")
