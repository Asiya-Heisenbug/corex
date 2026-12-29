from datetime import datetime
from bson import ObjectId
from bson.errors import InvalidId
from pymongo import MongoClient
from config import Config


if not Config.MONGO_URI:
    raise RuntimeError("MONGO_URI is missing. Add it to your local .env file.")

client = MongoClient(
    Config.MONGO_URI,
    serverSelectionTimeoutMS=30000,
    connectTimeoutMS=20000,
    socketTimeoutMS=30000,
    retryWrites=True,
    retryReads=True,
)
db = client[Config.DB_NAME or "corex_db"]

users = db["users"]
departments = db["departments"]
classrooms = db["classrooms"]
latecomers = db["latecomers"]
hall_bookings = db["hall_bookings"]
gate_passes = db["gate_passes"]
gate_scans = db["gate_scans"]
events = db["events"]
event_registrations = db["event_registrations"]
event_attendance = db["event_attendance"]
event_volunteers = db["event_volunteers"]
event_waitlist = db["event_waitlist"]
notifications = db["notifications"]
audit_logs = db["audit_logs"]
login_attempts = db["login_attempts"]
temp_passwords = db["temp_passwords"]
campus_settings = db["campus_settings"]
complaints = db["complaints"]
complaint_categories = db["complaint_categories"]
complaint_updates = db["complaint_updates"]
complaint_photos = db["complaint_photos"]
gate_pass_settings = db["gate_pass_settings"]
gate_pass_approver_assignments = db["gate_pass_approver_assignments"]
geofences = db["geofences"]
gate_verification_attempts = db["gate_verification_attempts"]

# Campus Connect collections
campus_posts = db["campus_posts"]
campus_post_media = db["campus_post_media"]
campus_post_audiences = db["campus_post_audiences"]
campus_tags = db["campus_tags"]
campus_post_tags = db["campus_post_tags"]
campus_post_likes = db["campus_post_likes"]
campus_post_comments = db["campus_post_comments"]
campus_post_views = db["campus_post_views"]
campus_saved_posts = db["campus_saved_posts"]
campus_post_reports = db["campus_post_reports"]
campus_connect_settings = db["campus_connect_settings"]
campus_connect_prefs = db["campus_connect_prefs"]

# Faculty Workspace collections
faculty_profiles = db["faculty_profiles"]
faculty_attendance = db["faculty_attendance"]
class_attendance = db["class_attendance"]
faculty_leaves = db["faculty_leaves"]
academic_calendar = db["academic_calendar"]
connect_posts = db["connect_posts"]
connect_comments = db["connect_comments"]
saved_posts = db["saved_posts"]
leave_requests = db["leave_requests"]
attendance_sessions = db["attendance_sessions"]
attendance_records = db["attendance_records"]
attendance_corrections = db["attendance_corrections"]
attendance_assignments = db["attendance_assignments"]
campuses = db["campuses"]

def to_oid(value):
    if value is None or isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise ValueError(f"Invalid id: {value}")


def serialize(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: serialize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [serialize(v) for v in value]
    return value