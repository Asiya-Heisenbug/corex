import secrets
from datetime import datetime, timezone
from argon2 import PasswordHasher
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from pymongo.errors import DuplicateKeyError, WriteError
from database import client, departments, users, to_oid
from services.audit import log_action
from services.permissions import FACULTY_STAFF, HOD, SUPER_ADMIN, STUDENT, roles_required
from services.temp_passwords import store_temp_password, take_temp_password

users_bp = Blueprint("users", __name__, url_prefix="/users")
_argon = PasswordHasher()

ROLE_CHOICES = (
    "super_admin",
    "campus_admin",
    "hod",
    "faculty_staff",
    "student",
    "security",
    "maintenance",
    "event_coordinator",
)

ROLE_LABELS = {
    "super_admin": "Super Admin",
    "campus_admin": "Campus Administrator",
    "hod": "HOD",
    "faculty_staff": "Faculty / Staff",
    "student": "Student",
    "security": "Security Personnel",
    "maintenance": "Maintenance Staff",
    "event_coordinator": "Event Coordinator",
}

DB_RULE_MESSAGE = "The database rejected this change. Ask the team to allow an empty department on the users collection."


def _utcnow():
    return datetime.now(timezone.utc)


def _hash(password):
    return _argon.hash(password)


def _temp_password():
    return secrets.token_urlsafe(9)


def _parse_role(value):
    if value not in ROLE_CHOICES:
        raise ValueError("Invalid role.")
    return value


def _parse_department(value, role):
    if not value:
        if role == "hod":
            raise ValueError("An HOD must be assigned a department.")
        return None
    try:
        oid = to_oid(value)
    except ValueError:
        raise ValueError("Unknown department.")
    if not departments.find_one({"_id": oid}, {"_id": 1}):
        raise ValueError("Unknown department.")
    return oid


def _parse_roll(value, role, exclude_id=None):
    roll = (value or "").strip().upper()[:30]
    if role != STUDENT:
        return roll or None
    if not roll:
        raise ValueError("Students need a roll number.")
    query = {"roll_no": roll, "role": STUDENT}
    if exclude_id is not None:
        query["_id"] = {"$ne": exclude_id}
    if users.find_one(query, {"_id": 1}):
        raise ValueError(f"Roll number {roll} is already used by another student.")
    return roll


def _department_list():
    return list(departments.find({}).sort("name", 1))


@users_bp.route("/", methods=["GET"])
@roles_required(SUPER_ADMIN)
def list_users():
    department_list = _department_list()
    rows = list(users.find({}, {"password_hash": 0}).sort("name", 1))
    return render_template(
        "modules/users.html",
        users=rows,
        roles=ROLE_CHOICES,
        role_labels=ROLE_LABELS,
        departments=department_list,
        dept_names={d["_id"]: d["name"] for d in department_list},
        current_user_id=g.current_user["_id"],
    )


@users_bp.route("/", methods=["POST"])
@roles_required(SUPER_ADMIN)
def create_user():
    try:
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        role = _parse_role(request.form.get("role", ""))
        department_id = _parse_department(request.form.get("department_id", ""), role)
        roll_no = _parse_roll(request.form.get("roll_no", ""), role)
        if len(name) < 2 or not email:
            raise ValueError("Name and email are required.")
        typed = request.form.get("password", "").strip()
        password = typed or _temp_password()
        if len(password) < 6:
            raise ValueError("Password must be at least 6 characters.")
    except ValueError as error:
        flash(str(error))
        return redirect(url_for("users.list_users"))

    now = _utcnow()
    try:
        result = users.insert_one({
            "name": name,
            "email": email,
            "password_hash": _hash(password),
            "role": role,
            "department_id": department_id,
            "roll_no": roll_no,
            "is_active": True,
            "created_at": now,
            "updated_at": now,
        })
    except DuplicateKeyError:
        flash("A user with this email already exists.")
        return redirect(url_for("users.list_users"))
    except WriteError:
        flash(DB_RULE_MESSAGE)
        return redirect(url_for("users.list_users"))

    log_action(g.current_user["_id"], "create_user", "users", "users", result.inserted_id, {"role": role})

    if not typed:
        store_temp_password(
            result.inserted_id,
            email,
            password,
            g.current_user,
            target_role=role,
            target_department_id=department_id,
        )
        return redirect(url_for("users.show_temp_password"))

    flash("User created.")
    return redirect(url_for("users.list_users"))


@users_bp.route("/temp-password", methods=["GET"])
@roles_required(SUPER_ADMIN, HOD)
def show_temp_password():
    issued = take_temp_password(g.current_user)
    if issued is None:
        flash("No temporary password is waiting to be shown. Create or reset the user again.")
        return redirect(url_for("users.list_users"))
    return render_template("modules/temp_password.html", issued=issued)


@users_bp.route("/<user_id>/update", methods=["POST"])
@roles_required(SUPER_ADMIN)
def update_user(user_id):
    try:
        oid = to_oid(user_id)
    except ValueError:
        abort(404)
    target = users.find_one({"_id": oid})
    if not target:
        abort(404)

    is_self = oid == g.current_user["_id"]
    try:
        name = request.form.get("name", "").strip()
        role = _parse_role(request.form.get("role", ""))
        department_id = _parse_department(request.form.get("department_id", ""), role)
        roll_no = _parse_roll(request.form.get("roll_no", ""), role, exclude_id=oid)
        is_active = request.form.get("is_active") == "on"
        if len(name) < 2:
            raise ValueError("Name must be at least 2 characters.")
        if is_self and (role != SUPER_ADMIN or not is_active):
            raise ValueError("You cannot remove your own admin role or deactivate yourself.")
    except ValueError as error:
        flash(str(error))
        return redirect(url_for("users.list_users"))

    try:
        users.update_one({"_id": oid}, {"$set": {
            "name": name,
            "role": role,
            "department_id": department_id,
            "roll_no": roll_no,
            "is_active": is_active,
            "updated_at": _utcnow(),
        }})
    except WriteError:
        flash(DB_RULE_MESSAGE)
        return redirect(url_for("users.list_users"))

    log_action(
        g.current_user["_id"], "update_user", "users", "users", oid,
        {"role": role, "is_active": is_active},
    )
    flash("User updated.")
    return redirect(url_for("users.list_users"))


@users_bp.route("/<user_id>/reset-password", methods=["POST"])
@roles_required(SUPER_ADMIN)
def reset_password(user_id):
    try:
        oid = to_oid(user_id)
    except ValueError:
        abort(404)
    target = users.find_one({"_id": oid}, {"email": 1})
    if not target:
        abort(404)

    password = _temp_password()
    issuer = g.current_user
    with client.start_session() as mongo_session:
        def reset_in_transaction(session):
            result = users.update_one(
                {"_id": oid},
                {"$set": {
                    "password_hash": _hash(password),
                    "password_changed_at": _utcnow(),
                    "updated_at": _utcnow(),
                }},
                session=session,
            )
            if result.matched_count != 1:
                return False
            store_temp_password(
                oid,
                target["email"],
                password,
                issuer,
                target_role=target.get("role"),
                target_department_id=target.get("department_id"),
                mongo_session=session,
            )
            return True

        if not mongo_session.with_transaction(reset_in_transaction):
            abort(404)
    log_action(g.current_user["_id"], "reset_password", "users", "users", oid)
    return redirect(url_for("users.show_temp_password"))


@users_bp.route("/faculty-password-reset", methods=["GET"])
@roles_required(HOD)
def faculty_password_reset():
    department_id = g.current_user.get("department_id")
    if not department_id:
        abort(403)
    faculty = list(users.find(
        {
            "role": FACULTY_STAFF,
            "department_id": department_id,
            "is_active": True,
        },
        {"name": 1, "email": 1},
    ).sort("name", 1))
    return render_template("modules/faculty_password_reset.html", faculty=faculty)


@users_bp.route("/faculty-password-reset/<faculty_id>", methods=["POST"])
@roles_required(HOD)
def reset_faculty_password(faculty_id):
    department_id = g.current_user.get("department_id")
    if not department_id:
        abort(403)
    try:
        faculty_oid = to_oid(faculty_id)
    except ValueError:
        abort(404)
    target_query = {
        "_id": faculty_oid,
        "role": FACULTY_STAFF,
        "department_id": department_id,
        "is_active": True,
    }
    target = users.find_one(target_query, {"email": 1})
    if not target:
        abort(404)

    issuer = g.current_user
    password = _temp_password()
    now = _utcnow()
    with client.start_session() as mongo_session:
        def reset_in_transaction(session):
            result = users.update_one(
                target_query,
                {"$set": {
                    "password_hash": _hash(password),
                    "password_changed_at": now,
                    "updated_at": now,
                }},
                session=session,
            )
            if result.matched_count != 1:
                return False
            store_temp_password(
                faculty_oid,
                target["email"],
                password,
                issuer,
                target_role=FACULTY_STAFF,
                target_department_id=department_id,
                mongo_session=session,
            )
            return True

        if not mongo_session.with_transaction(reset_in_transaction):
            abort(404)
    log_action(issuer["_id"], "reset_faculty_password", "users", "users", faculty_oid)
    return redirect(url_for("users.show_temp_password"))