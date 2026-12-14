from modules.auth.routes import _module_allowed


def test_gate_pass_login_permissions_cover_all_corex_roles():
    access = {
        role: _module_allowed({"role": role}, "gate_pass")
        for role in (
            "super_admin",
            "campus_admin",
            "hod",
            "faculty_staff",
            "student",
            "security",
            "maintenance",
            "event_coordinator",
        )
    }

    assert access == {
        "super_admin": True,
        "campus_admin": True,
        "hod": True,
        "faculty_staff": True,
        "student": True,
        "security": True,
        "maintenance": False,
        "event_coordinator": False,
    }
