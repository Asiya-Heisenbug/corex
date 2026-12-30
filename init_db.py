import os
import re
from datetime import datetime, timezone
from bcrypt import gensalt, hashpw
from pymongo.errors import DuplicateKeyError, OperationFailure
from database import (
    academic_calendar, attendance_assignments, attendance_corrections, attendance_records, attendance_sessions,
    audit_logs, campuses, classrooms, complaints, connect_comments, connect_posts, db,
    departments, event_attendance, event_registrations, event_volunteers, event_waitlist,
    events, gate_passes, gate_scans, hall_bookings, latecomers, leave_requests,
    login_attempts, notifications, saved_posts, temp_passwords, users,
)
from services.attendance_codes import generate_attendance_code

DEPARTMENTS = [
    ("PE", "Department of Physical Education"),
    ("CS-COG", "B.Sc Computer Science with Cognitive Systems"),
    ("BCOM-CA", "B.Com Computer Applications"),
    ("CS-AI", "B.Sc Computer Science with AI"),
    ("CS-DS", "B.Sc Computer Science with Data Science"),
    ("TAM", "Tamil"),
    ("ENG", "B.A. English (SFS)"),
    ("HIN", "Hindi"),
    ("FRE", "French"),
    ("SAN", "Sanskrit"),
    ("BBA", "Department of Business Administration"),
    ("BCA", "Department of B.C.A"),
    ("CS", "B.Sc Computer Science"),
    ("MATH", "B.Sc. Mathematics"),
    ("BCOM", "B.Com (General)"),
    ("BCOM-CS", "Department of B.Com. (Corporate Secretaryship)"),
    ("BCOM-AF", "B.Com (Accounting & Finance)"),
    ("BCOM-HON", "Department of B.Com (Honours)"),
    ("BCOM-ISM", "B.Com (Information Systems Management)"),
    ("BCOM-PA", "B.Com (Professional Accounting)"),
    ("BCOM-BIM", "B.Com (Banking & Insurance Management)"),
    ("PSY", "B.Sc Psychology"),
    ("VC", "B.Sc. Visual Communication"),
    ("CND", "B.Sc Clinical Nutrition & Dietetics"),
    ("NFSM", "B.Sc Nutrition Food Service Management & Dietetics"),
]


def _safe_index(collection, keys, **kwargs):
    try:
        collection.create_index(keys, **kwargs)
    except (OperationFailure, DuplicateKeyError) as exc:
        print(f"Index skipped on {collection.name}: {exc}")


def backfill_attendance_codes():
    filled = 0
    for reg in event_registrations.find({"attendance_code": {"$in": [None, ""]}}, {"_id": 1}):
        code = generate_attendance_code()
        while event_registrations.find_one({"attendance_code": code}, {"_id": 1}) is not None:
            code = generate_attendance_code()
        event_registrations.update_one({"_id": reg["_id"]}, {"$set": {"attendance_code": code}})
        filled += 1
    print(f"Attendance codes added: {filled}")


def create_indexes():
    _safe_index(users, "email", unique=True)
    _safe_index(departments, "code", unique=True)
    _safe_index(classrooms, "room_code", unique=True)
    _safe_index(classrooms, [("is_bookable", 1), ("availability_status", 1)])
    _safe_index(classrooms, [("building", 1), ("floor", 1)])
    _safe_index(latecomers, [("student_id", 1), ("arrival_at", -1)])
    _safe_index(latecomers, [("department_id", 1), ("arrival_at", -1)])
    _safe_index(latecomers, [("id_card.collected", 1), ("id_card.returned", 1)])
    _safe_index(hall_bookings, "venue_id")
    _safe_index(hall_bookings, [("booked_by", 1), ("start_at", -1)])
    _safe_index(events, "venue_id")
    _safe_index(event_registrations, [("event_id", 1), ("user_id", 1)], unique=True)
    _safe_index(
        event_registrations,
        "attendance_code",
        unique=True,
        partialFilterExpression={"attendance_code": {"$exists": True}},
    )
    _safe_index(event_attendance, [("event_id", 1), ("user_id", 1)], unique=True)
    _safe_index(event_volunteers, [("event_id", 1), ("user_id", 1)], unique=True)
    _safe_index(event_volunteers, "user_id")
    _safe_index(event_waitlist, [("event_id", 1), ("user_id", 1)], unique=True)
    _safe_index(event_waitlist, [("event_id", 1), ("created_at", 1)])
    _safe_index(academic_calendar, [("start_at", 1), ("category", 1)])
    _safe_index(connect_posts, [("channel", 1), ("is_pinned", -1), ("created_at", -1)])
    _safe_index(connect_comments, [("post_id", 1), ("created_at", 1)])
    _safe_index(saved_posts, [("user_id", 1), ("post_id", 1)], unique=True)
    _safe_index(leave_requests, [("applicant_id", 1), ("created_at", -1)])
    _safe_index(leave_requests, [("status", 1), ("department_id", 1)])
    _safe_index(attendance_sessions, [("date", -1), ("department_id", 1)])
    _safe_index(attendance_records, [("session_id", 1), ("user_id", 1)], unique=True)
    _safe_index(attendance_records, [("user_id", 1), ("date", -1)])
    _safe_index(attendance_corrections, [("status", 1), ("created_at", -1)])
    _safe_index(attendance_assignments, [("faculty_id", 1), ("department_id", 1), ("period", 1), ("subject_name", 1)], unique=True)
    _safe_index(complaints, [("department_id", 1), ("status", 1)])
    _safe_index(gate_passes, [("student_id", 1), ("status", 1)])
    _safe_index(gate_scans, [("gate_pass_id", 1), ("scanned_at", -1)])
    _safe_index(notifications, [("recipient_id", 1), ("is_read", 1), ("created_at", -1)])
    _safe_index(audit_logs, [("target_collection", 1), ("created_at", -1)])
    _safe_index(audit_logs, [("actor_id", 1), ("created_at", -1)])
    _safe_index(temp_passwords, "expires_at", expireAfterSeconds=0)
    _safe_index(temp_passwords, "token_hash", unique=True)
    _safe_index(login_attempts, "expires_at", expireAfterSeconds=0)


def seed_departments():
    now = datetime.now(timezone.utc)
    for code, name in DEPARTMENTS:
        existing = departments.find_one({"code": code}, {"_id": 1})
        if existing is None:
            departments.insert_one({"code": code, "name": name, "created_at": now, "updated_at": now})
        elif code == "CS-AI":
            departments.update_one(
                {"_id": existing["_id"]},
                {"$set": {"name": "B.Sc Computer Science with AI", "updated_at": now}},
            )
    merge_ai_departments()


def merge_ai_departments():
    canonical = departments.find_one({"code": "CS-AI"})
    if canonical is None:
        raise RuntimeError("The CS-AI department must exist before department aliases can be merged.")

    def is_ai_department(name):
        normalized = re.sub(r"[^a-z0-9]", "", (name or "").lower())
        return normalized in {
            "bsccomputersciencewithai",
            "bsccomputersciencewithartificialintelligence",
        }

    aliases = [
        row for row in departments.find({"_id": {"$ne": canonical["_id"]}})
        if is_ai_department(row.get("name"))
    ]
    for alias in aliases:
        for assignment in attendance_assignments.find({"department_id": alias["_id"]}):
            duplicate = attendance_assignments.find_one({
                "faculty_id": assignment.get("faculty_id"),
                "department_id": canonical["_id"],
                "period": assignment.get("period"),
                "subject_name": assignment.get("subject_name"),
            }, {"_id": 1})
            if duplicate:
                attendance_assignments.delete_one({"_id": assignment["_id"]})
        for collection_name in db.list_collection_names():
            if collection_name == departments.name or collection_name.startswith("system."):
                continue
            collection = db[collection_name]
            for field in ("department_id", "departmentId"):
                collection.update_many(
                    {field: alias["_id"]},
                    {"$set": {field: canonical["_id"]}},
                )
                collection.update_many(
                    {field: str(alias["_id"])},
                    {"$set": {field: str(canonical["_id"])}},
                )
        departments.delete_one({"_id": alias["_id"]})


def _admin_department_id():
    now = datetime.now(timezone.utc)
    dept = departments.find_one({"code": "ADMIN"}, {"_id": 1})
    if dept is None:
        result = departments.insert_one({
            "code": "ADMIN",
            "name": "Administration",
            "created_at": now,
            "updated_at": now,
        })
        return result.inserted_id
    return dept["_id"]


def seed_super_admin():
    email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("ADMIN_PASSWORD", "")
    if not email or not password or users.find_one({"email": email}):
        return
    now = datetime.now(timezone.utc)
    users.insert_one({
        "name": "Super Admin",
        "email": email,
        "password_hash": hashpw(password.encode(), gensalt()).decode(),
        "role": "super_admin",
        "department_id": _admin_department_id(),
        "is_active": True,
        "created_at": now,
        "updated_at": now,
    })


if __name__ == "__main__":
    backfill_attendance_codes()
    create_indexes()
    seed_departments()
    seed_super_admin()
    print("Indexes, departments and super admin ready.")