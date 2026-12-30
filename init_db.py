import os
import re
import secrets
from datetime import datetime, timezone
from bson import ObjectId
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
from services.notifications import create_notification

AI_DEPARTMENT_NAME = "BSc Computer Science with AI"

DEPARTMENTS = [
    ("PE", "Department of Physical Education"),
    ("CS-COG", "B.Sc Computer Science with Cognitive Systems"),
    ("BCOM-CA", "B.Com Computer Applications"),
    ("CS-AI", AI_DEPARTMENT_NAME),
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


def backfill_participant_scan_tokens():
    filled = 0
    reserved = set(
        reg["participant_scan_token"]
        for reg in event_registrations.find(
            {"participant_scan_token": {"$exists": True, "$nin": [None, ""]}},
            {"participant_scan_token": 1},
        )
        if isinstance(reg.get("participant_scan_token"), str)
    )
    for reg in event_registrations.find({"participant_scan_token": {"$in": [None, ""]}}, {"_id": 1}):
        while True:
            token = secrets.token_hex(16).upper()
            if token not in reserved:
                reserved.add(token)
                break
        event_registrations.update_one(
            {"_id": reg["_id"]},
            {"$set": {"participant_scan_token": token}},
        )
        filled += 1
    print(f"Participant scan tokens added: {filled}")


def backfill_event_attendance_student_ids():
    filled = 0
    for attendance in event_attendance.find({
        "$or": [
            {"student_id": {"$exists": False}},
            {"student_id": None},
            {"student_id": ""},
        ],
        "user_id": {"$exists": True},
    }, {"_id": 1, "user_id": 1}):
        event_attendance.update_one(
            {"_id": attendance["_id"]},
            {"$set": {"student_id": attendance["user_id"]}},
        )
        filled += 1
    print(f"Event attendance student IDs added: {filled}")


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
    _safe_index(
        event_registrations,
        "participant_scan_token",
        unique=True,
        partialFilterExpression={"participant_scan_token": {"$exists": True}},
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
                {"$set": {"name": AI_DEPARTMENT_NAME, "updated_at": now}},
            )
    merge_ai_departments()


def merge_ai_departments():
    canonical = departments.find_one({"code": "CS-AI"})
    if canonical is None:
        raise RuntimeError("The CS-AI department must exist before department aliases can be merged.")

    def is_ai_department(name):
        words = re.findall(r"[a-z0-9]+", (name or "").lower())
        if words[:3] not in (["bsc", "computer", "science"], ["b", "sc", "computer"]):
            return False
        return "ai" in words or ("artificial" in words and "intelligence" in words)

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

    for registration in event_registrations.find({"team_members.department": {"$exists": True}}):
        members = registration.get("team_members") or []
        changed = False
        for member in members:
            if isinstance(member, dict) and is_ai_department(member.get("department")):
                member["department"] = AI_DEPARTMENT_NAME
                changed = True
        if changed:
            event_registrations.update_one(
                {"_id": registration["_id"]},
                {"$set": {"team_members": members}},
            )


def _new_registration_code(reserved):
    while True:
        code = generate_attendance_code()
        if code in reserved:
            continue
        if event_registrations.find_one({"attendance_code": code}, {"_id": 1}) is None:
            reserved.add(code)
            return code


def backfill_registration_identity_aliases():
    updated = 0
    for registration in event_registrations.find({}, {"event_id": 1, "user_id": 1, "student_id": 1, "studentId": 1, "eventId": 1}):
        if (
            registration.get("student_id") == registration["user_id"]
            and registration.get("studentId") == registration["user_id"]
            and registration.get("eventId") == registration["event_id"]
        ):
            continue
        event_registrations.update_one(
            {"_id": registration["_id"]},
            {"$set": {
                "student_id": registration["user_id"],
                "studentId": registration["user_id"],
                "eventId": registration["event_id"],
            }},
        )
        updated += 1
    return updated


def backfill_legacy_team_registrations():
    migrated = 0
    for registration in event_registrations.find({
        "team_members": {"$type": "array", "$ne": []},
        "team_id": {"$exists": False},
    }):
        event = events.find_one({"_id": registration["event_id"]}, {"title": 1})
        if event is None:
            continue

        leader_id = registration["user_id"]
        leader_name = registration.get("user_name") or registration.get("user_email") or "The team leader"
        team_id = None
        people = [{
            "user_id": leader_id,
            "name": registration.get("user_name", ""),
            "email": registration.get("user_email", ""),
            "roll_no": "",
            "department_id": None,
        }]
        used_ids = {leader_id}
        unlinked_members = []
        for member in registration.get("team_members", []):
            if not isinstance(member, dict):
                continue
            roll_no = str(member.get("roll_no") or "").strip().upper()
            account = users.find_one({
                "role": "student",
                "is_active": True,
                "roll_no": roll_no,
            }, {"name": 1, "email": 1, "roll_no": 1, "department_id": 1}) if roll_no else None
            if account is None:
                unlinked_members.append({
                    "name": member.get("name", ""),
                    "roll_no": member.get("roll_no", ""),
                    "department": member.get("department", "-"),
                })
                continue
            if account["_id"] in used_ids:
                continue
            existing = event_registrations.find_one({
                "event_id": registration["event_id"],
                "user_id": account["_id"],
            })
            if existing and existing.get("team_leader_id") != leader_id:
                continue
            if existing and existing.get("team_id"):
                team_id = team_id or existing["team_id"]
            used_ids.add(account["_id"])
            people.append({
                "user_id": account["_id"],
                "name": account.get("name") or account.get("email", ""),
                "email": account.get("email", ""),
                "roll_no": account.get("roll_no", roll_no),
                "department_id": account.get("department_id"),
            })

        team_id = team_id or ObjectId()
        dept_ids = [person.get("department_id") for person in people if person.get("department_id")]
        dept_names = {
            row["_id"]: row["name"]
            for row in departments.find({"_id": {"$in": dept_ids}}, {"name": 1})
        } if dept_ids else {}
        roster = [
            {
                "user_id": person["user_id"],
                "name": person.get("name") or person.get("email", ""),
                "email": person.get("email", ""),
                "roll_no": person.get("roll_no", ""),
                "department": dept_names.get(person.get("department_id"), "-"),
            }
            for person in people
        ] + unlinked_members
        codes = set()
        for person in people[1:]:
            participant_id = person["user_id"]
            existing = event_registrations.find_one({
                "event_id": registration["event_id"],
                "user_id": participant_id,
            })
            other_members = [
                member for member in roster
                if not isinstance(member, dict) or member.get("user_id") != participant_id
            ]
            if existing is None:
                event_registrations.insert_one({
                    "event_id": registration["event_id"],
                    "eventId": registration["event_id"],
                    "user_id": participant_id,
                    "student_id": participant_id,
                    "studentId": participant_id,
                    "user_name": person.get("name") or person.get("email", ""),
                    "user_email": person.get("email", ""),
                    "team_id": team_id,
                    "team_leader_id": leader_id,
                    "team_leader_name": leader_name,
                    "team_name": registration.get("team_name", ""),
                    "team_members": other_members,
                    "seats": 1,
                    "attendance_code": _new_registration_code(codes),
                    "feedback": None,
                    "created_at": registration.get("created_at", datetime.now(timezone.utc)),
                    "legacy_team_backfill": True,
                    "team_member_notification_sent": False,
                })
                existing = event_registrations.find_one({
                    "event_id": registration["event_id"],
                    "user_id": participant_id,
                })
            else:
                event_registrations.update_one(
                    {"_id": existing["_id"]},
                    {"$set": {
                        "student_id": participant_id,
                        "studentId": participant_id,
                        "eventId": registration["event_id"],
                        "team_id": team_id,
                        "team_leader_id": leader_id,
                        "team_leader_name": leader_name,
                        "team_name": registration.get("team_name", ""),
                        "team_members": other_members,
                        "seats": 1,
                        "legacy_team_backfill": True,
                    }},
                )
                existing["team_id"] = team_id
                existing["legacy_team_backfill"] = True
            if not existing.get("team_member_notification_sent"):
                create_notification(
                    participant_id,
                    "Team registration confirmed",
                    f"{leader_name} registered you as a member of team "
                    f"{registration.get('team_name') or 'the team'} for {event['title']}. "
                    "Your event registration is confirmed.",
                    "events",
                    registration["event_id"],
                    f"/events/{registration['event_id']}",
                )
                event_registrations.update_one(
                    {"_id": existing["_id"]},
                    {"$set": {"team_member_notification_sent": True}},
                )

        leader_roster = [member for member in roster if not isinstance(member, dict) or member.get("user_id") != leader_id]
        event_registrations.update_one(
            {"_id": registration["_id"]},
            {"$set": {
                "student_id": leader_id,
                "studentId": leader_id,
                "eventId": registration["event_id"],
                "team_id": team_id,
                "team_leader_id": leader_id,
                "team_leader_name": leader_name,
                "team_members": leader_roster,
                "seats": len(people) + len(unlinked_members) - 1,
            }},
        )
        migrated += len(people) - 1
    return migrated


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
    backfill_participant_scan_tokens()
    backfill_event_attendance_student_ids()
    create_indexes()
    seed_departments()
    backfill_registration_identity_aliases()
    backfill_legacy_team_registrations()
    seed_super_admin()
    print("Indexes, departments and super admin ready.")