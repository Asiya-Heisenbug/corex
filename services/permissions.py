from functools import wraps
from bson import ObjectId
from bson.errors import InvalidId
from flask import abort, g, redirect, request, session, url_for
from database import users
from services.auth_security import current_token_version

SUPER_ADMIN = "super_admin"
CAMPUS_ADMIN = "campus_admin"
HOD = "hod"
FACULTY_STAFF = "faculty_staff"
STUDENT = "student"
SECURITY = "security"
MAINTENANCE = "maintenance"
EVENT_COORDINATOR = "event_coordinator"

def get_current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    try:
        oid = ObjectId(user_id)
    except (InvalidId, TypeError):
        return None
    user = users.find_one({"_id": oid, "is_active": True})
    if user is None:
        return None
    if int(session.get("token_version", -1)) != current_token_version(user):
        session.clear()
        return None
    return user

def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if user is None:
            return redirect(url_for("auth.login", next=request.path))
        g.current_user = user
        return view(*args, **kwargs)
    return wrapper

def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if g.current_user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return login_required(wrapper)
    return decorator