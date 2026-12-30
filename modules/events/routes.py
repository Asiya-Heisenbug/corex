import csv
import io
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import qrcode
from bson import ObjectId
from flask import Blueprint, Response, abort, current_app, flash, g, jsonify, make_response, redirect, render_template, request, send_file, url_for
from pymongo.errors import DuplicateKeyError

from config import Config
from database import (
    classrooms, departments, event_attendance, event_registrations, event_volunteers,
    event_waitlist, events, hall_bookings, users, to_oid,
)
from services.attendance_codes import CODE_LENGTH, generate_attendance_code, normalize_attendance_code
from services.audit import log_action
from services.buildings import BUILDINGS
from services.certificates import build_certificate_pdf, new_certificate_id
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, STUDENT, SUPER_ADMIN, login_required, roles_required,
)
from services.venue_bookings import create_venue_booking

events_bp = Blueprint("events", __name__, url_prefix="/events")
IST = ZoneInfo("Asia/Kolkata")
CREATORS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR)
APPROVERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, EVENT_COORDINATOR)
MANAGERS = (SUPER_ADMIN, CAMPUS_ADMIN, EVENT_COORDINATOR)
VIEWERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR)
REGISTRANTS = (STUDENT,)
STATUSES = ("pending", "approved", "rejected", "cancelled")
EVENT_CATEGORIES = ("Technical", "Cultural", "Workshop", "Seminar", "Sports", "Club Activity", "Other")
BADGES = {"approved": "status-approved", "pending": "status-pending"}
CHECKIN_EARLY = timedelta(0)
MAX_TEAM_EXTRA = 19
AUTO_REJECT_REASON = "Approval not received before event start time."
SYSTEM_NAME = "System (start time passed)"
SEARCH_LIMIT = 30
WINNER_PLACES = (1, 2, 3)
PLACE_ORDINAL = {1: "1st", 2: "2nd", 3: "3rd"}
FEEDBACK_ITEMS = (
    ("overall", "Overall rating"),
    ("organisation", "Organisation and schedule"),
    ("coordination", "Coordination by the organising team"),
    ("experience", "Your experience"),
)


def _utcnow():
    return datetime.now(timezone.utc)


def _utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _start(event):
    return _utc(event["start_at"])


def _end(event):
    return _utc(event["end_at"])


def _fmt(value):
    return _utc(value).astimezone(IST).strftime("%d-%m-%Y %I:%M %p")


def _safe(action):
    try:
        action()
    except Exception:
        current_app.logger.exception("Non-critical step failed")


def _departments():
    return list(departments.find({}).sort("name", 1))


def _names_for(ids):
    unique = list({i for i in ids if i})
    if not unique:
        return {}
    return {d["_id"]: d["name"] for d in departments.find({"_id": {"$in": unique}}, {"name": 1})}


def _load_event(event_id):
    try:
        oid = to_oid(event_id)
    except ValueError:
        abort(404)
    event = events.find_one({"_id": oid})
    if event is None:
        abort(404)
    return event


def _oid(value, message):
    if not value:
        raise ValueError(message)
    try:
        return to_oid(value)
    except ValueError:
        raise ValueError(message)


def _int_field(form, name, default):
    raw = form.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name.replace('_', ' ').capitalize()} must be a whole number.")


def _parse_slot(form):
    day = form.get("date", "").strip()
    start = form.get("start_time", "").strip()
    end = form.get("end_time", "").strip()
    if not (day and start and end):
        raise ValueError("Pick a date, start time and end time.")
    try:
        try:
            start_local = datetime.strptime(f"{day} {start}", "%d-%m-%Y %H:%M").replace(tzinfo=IST)
            end_local = datetime.strptime(f"{day} {end}", "%d-%m-%Y %H:%M").replace(tzinfo=IST)
        except ValueError:
            start_local = datetime.strptime(f"{day} {start}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
            end_local = datetime.strptime(f"{day} {end}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
    except ValueError:
        raise ValueError("Use DD-MM-YYYY for the date and a valid time.")
    if end_local <= start_local:
        raise ValueError("End time must be after start time.")
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _venue_busy(venue_id, start, end):
    return hall_bookings.find_one({
        "venue_id": venue_id,
        "status": {"$ne": "cancelled"},
        "start_at": {"$lt": end},
        "end_at": {"$gt": start},
    }, {"_id": 1}) is not None


def _seats_used(event_id):
    rows = list(event_registrations.aggregate([
        {"$match": {"event_id": event_id}},
        {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$seats", 1]}}}},
    ]))
    return rows[0]["total"] if rows else 0


def _can_manage(user, event):
    if user["role"] in MANAGERS or event.get("organizer_id") == user["_id"]:
        return True
    return user["role"] == HOD and user.get("department_id") == event.get("department_id")


def _can_approve(user, event):
    if event.get("organizer_id") == user["_id"]:
        return False
    if user["role"] in (SUPER_ADMIN, CAMPUS_ADMIN, EVENT_COORDINATOR):
        return True
    return user["role"] == HOD and user.get("department_id") == event.get("department_id")


def _can_assign_volunteers(user, event):
    if user["role"] == FACULTY_STAFF:
        return event.get("organizer_id") == user["_id"]
    return _can_manage(user, event)


def _is_registered(event, user_id):
    return event_registrations.find_one({"event_id": event["_id"], "user_id": user_id}, {"_id": 1}) is not None


def _volunteer_doc(event, user_id):
    return event_volunteers.find_one({"event_id": event["_id"], "user_id": user_id})


def _holds_volunteer_role(event, user_id):
    return event_volunteers.find_one(
        {"event_id": event["_id"], "user_id": user_id, "status": {"$in": ["pending", "accepted"]}}, {"_id": 1}
    ) is not None


def _new_scan_token():
    return secrets.token_urlsafe(32)


def _public_url(path):
    base = Config.PUBLIC_BASE_URL or request.host_url.rstrip("/")
    return base + path


def _scanner_url(token):
    return _public_url(url_for("events.private_scanner", token=token))


def _student_tags(user_id):
    tags = {}
    for r in event_registrations.find({"user_id": user_id}, {"event_id": 1}):
        tags[r["event_id"]] = "Registered"
    for v in event_volunteers.find({"user_id": user_id}, {"event_id": 1, "status": 1}):
        status = v.get("status")
        if status == "accepted":
            tags[v["event_id"]] = "You are a volunteer in this event"
        elif status == "pending" and v["event_id"] not in tags:
            tags[v["event_id"]] = "Volunteer invitation waiting"
    return tags


def _visible_query(user):
    role = user["role"]
    if role in MANAGERS:
        return {}
    if role == HOD:
        clauses = [{"status": "approved"}, {"organizer_id": user["_id"]}]
        if user.get("department_id"):
            clauses.append({"department_id": user["department_id"]})
        return {"$or": clauses}
    if role == FACULTY_STAFF:
        return {"$or": [{"status": "approved"}, {"organizer_id": user["_id"]}]}
    if role == STUDENT:
        tagged = list(_student_tags(user["_id"]).keys())
        return {"$or": [{"status": "approved"}, {"_id": {"$in": tagged}}]}
    return {"status": "approved"}


def _members_text(members):
    parts = []
    for m in members or []:
        if isinstance(m, dict):
            parts.append(f"{m.get('name', '')} ({m.get('roll_no', '-')}, {m.get('department', '-')})")
        else:
            parts.append(str(m))
    return ", ".join(parts)


def _view(event, dept_names):
    status = event["status"]
    decided_by = ""
    decision = ""
    if status == "approved":
        decided_by = event.get("approved_by_name") or "-"
        if event.get("approved_at"):
            decision = f"Approved by {decided_by} on {_fmt(event['approved_at'])}"
    elif status == "rejected":
        decided_by = event.get("rejected_by_name") or "-"
        if event.get("rejected_at"):
            decision = f"Rejected by {decided_by} on {_fmt(event['rejected_at'])}"
    return {
        "id": str(event["_id"]),
        "title": event["title"],
        "category": event.get("category") or "Other",
        "description": event.get("description", ""),
        "department": dept_names.get(event.get("department_id"), "-"),
        "venue": event.get("venue_code", "-"),
        "start": _fmt(event["start_at"]),
        "end": _fmt(event["end_at"]),
        "registration_deadline": _fmt(event["registration_deadline"]) if event.get("registration_deadline") else _fmt(event["start_at"]),
        "capacity": event["capacity"],
        "participation": event.get("participation", "team" if event.get("team_max", 1) > 1 else "individual"),
        "team_min": event.get("team_min", 1),
        "team_max": event.get("team_max", 1),
        "status": status,
        "badge": BADGES.get(status, "status-rejected"),
        "organizer": event.get("organizer_name", "-"),
        "decided_by": decided_by or "-",
        "decision": decision,
        "rejection_reason": event.get("rejection_reason", ""),
        "certificates_enabled": bool(event.get("certificates_enabled", False)),
        "winners": [{"place": w["place"], "name": w["name"]} for w in event.get("winners", [])],
        "tag": "",
    }


def _reg_view(reg, attended):
    mark = attended.get(reg["user_id"])
    team_members = reg.get("team_members") or []
    team_leader_id = reg.get("team_leader_id", reg["user_id"])
    is_team_leader = team_leader_id == reg["user_id"]
    other_members = [
        member for member in team_members
        if not isinstance(member, dict) or member.get("user_id") != team_leader_id
    ] if not is_team_leader else team_members
    return {
        "user_id": str(reg["user_id"]),
        "name": reg.get("user_name", ""),
        "email": reg.get("user_email", ""),
        "team": reg.get("team_name") or "-",
        "members": _members_text(other_members) or "-",
        "team_leader": reg.get("team_leader_name") or reg.get("user_name", ""),
        "is_team_leader": is_team_leader,
        "participant_role": "Team leader" if is_team_leader else "Team member",
        "team_size": len(team_members) + 1,
        "seats": reg.get("seats", 1),
        "code": reg.get("attendance_code", ""),
        "attended": mark is not None,
        "method": mark["method"] if mark else "",
    }


def _notify(recipient_id, title, message, event, module="events"):
    create_notification(
        recipient_id,
        title,
        message,
        module,
        event["_id"],
        url_for("events.event_detail", event_id=str(event["_id"])),
    )


def _approvers_for(department_id):
    return list(users.find({
        "is_active": True,
        "$or": [
            {"role": {"$in": [SUPER_ADMIN, CAMPUS_ADMIN, EVENT_COORDINATOR]}},
            {"role": HOD, "department_id": department_id},
        ],
    }, {"_id": 1}))


def _back(event):
    return redirect(url_for("events.event_detail", event_id=str(event["_id"])))


def _deny_back(event, message):
    flash(message)
    return _back(event)


def _checkin_page(event, state, message):
    return render_template(
        "checkin_result.html",
        title=event["title"],
        when=_fmt(event["start_at"]),
        state=state,
        message=message,
        back_url=url_for("events.event_detail", event_id=str(event["_id"])),
    )


def _members_from_form(form, team_max):
    members = []
    seen = set()
    for i in range(min(max(team_max - 1, 0), MAX_TEAM_EXTRA)):
        roll = form.get(f"member_roll_{i}", "").strip().upper()[:30]
        if not roll:
            continue
        if roll in seen:
            raise ValueError(f"Roll number {roll} is entered more than once.")
        seen.add(roll)
        account = users.find_one({
            "role": STUDENT,
            "is_active": True,
            "roll_no": roll,
        }, {"name": 1, "email": 1, "roll_no": 1, "department_id": 1})
        if account is None:
            raise ValueError(f"Member {i + 1}: no active student account was found for roll number {roll}.")
        members.append({
            "user_id": account["_id"],
            "name": account.get("name") or account.get("email", ""),
            "email": account.get("email", ""),
            "roll_no": account.get("roll_no", roll),
            "department_id": account.get("department_id"),
        })
    return members


def _mark(event, reg, method, marked_by):
    if event_attendance.find_one({"event_id": event["_id"], "user_id": reg["user_id"]}, {"_id": 1}):
        return False
    try:
        event_attendance.insert_one({
            "event_id": event["_id"],
            "user_id": reg["user_id"],
            "student_id": reg["user_id"],
            "registration_id": reg["_id"],
            "team_id": reg.get("team_id"),
            "team_name": reg.get("team_name", ""),
            "user_name": reg.get("user_name", ""),
            "method": method,
            "marked_by": marked_by["_id"],
            "marked_by_name": marked_by.get("name", ""),
            "marked_at": _utcnow(),
        })
    except DuplicateKeyError:
        already_marked = event_attendance.find_one(
            {"event_id": event["_id"], "user_id": reg["user_id"]},
            {"_id": 1},
        )
        if already_marked is not None:
            return False
        raise
    return True


def _checkin_open(event, now):
    return event["status"] == "approved" and _start(event) - CHECKIN_EARLY <= now <= _end(event)


def _unique_attendance_code():
    while True:
        code = generate_attendance_code()
        if event_registrations.find_one({"attendance_code": code}, {"_id": 1}) is None:
            return code


def _unique_participant_scan_token():
    while True:
        token = secrets.token_hex(16).upper()
        if event_registrations.find_one({"participant_scan_token": token}, {"_id": 1}) is None:
            return token


def _ensure_participant_scan_tokens(event):
    repaired = 0
    for reg in event_registrations.find({"event_id": event["_id"]}):
        token = reg.get("participant_scan_token")
        if not token:
            token = _unique_participant_scan_token()
            event_registrations.update_one(
                {"_id": reg["_id"]},
                {"$set": {"participant_scan_token": token}},
            )
            repaired += 1
        elif not isinstance(token, str) or len(token.strip()) != 32:
            token = _unique_participant_scan_token()
            event_registrations.update_one(
                {"_id": reg["_id"]},
                {"$set": {"participant_scan_token": token}},
            )
            repaired += 1
    return repaired


def _ensure_team_member_registrations(event):
    """Split legacy team rows into one registration and QR code per person."""
    event_id = event["_id"]
    repaired = False
    for leader in event_registrations.find({
        "event_id": event_id,
        "team_members": {"$type": "array", "$ne": []},
    }):
        team_id = leader.get("team_id") or ObjectId()
        team_name = leader.get("team_name", "")
        leader_id = leader.get("team_leader_id", leader["user_id"])
        leader_row = event_registrations.find_one({
            "event_id": event_id,
            "user_id": leader_id,
        })
        if leader_row is None:
            continue

        people = [{
            "user_id": leader_row["user_id"],
            "name": leader_row.get("user_name") or leader_row.get("user_email", ""),
            "email": leader_row.get("user_email", ""),
            "roll_no": "",
            "department": "-",
        }]
        used_ids = {leader_row["user_id"]}
        for member in leader_row.get("team_members") or []:
            if not isinstance(member, dict):
                continue
            member_id = member.get("user_id")
            if not member_id and member.get("roll_no"):
                account = users.find_one({
                    "role": STUDENT,
                    "is_active": True,
                    "roll_no": str(member["roll_no"]).strip().upper(),
                }, {"name": 1, "email": 1, "roll_no": 1})
                if account:
                    member_id = account["_id"]
            if not member_id or member_id in used_ids:
                continue
            account = users.find_one(
                {"_id": member_id},
                {"name": 1, "email": 1, "roll_no": 1},
            )
            name = account.get("name") or member.get("name") or account.get("email", "") if account else member.get("name", "")
            email = account.get("email") or member.get("email", "") if account else member.get("email", "")
            roll_no = account.get("roll_no") or member.get("roll_no", "") if account else member.get("roll_no", "")
            people.append({
                "user_id": member_id,
                "name": name,
                "email": email,
                "roll_no": roll_no,
                "department": member.get("department", "-"),
            })
            used_ids.add(member_id)

        if len(people) == 1:
            continue

        for person in people:
            person_id = person["user_id"]
            existing = event_registrations.find_one({
                "event_id": event_id,
                "user_id": person_id,
            })
            other_members = [
                {
                    "user_id": p["user_id"],
                    "name": p["name"],
                    "email": p["email"],
                    "roll_no": p["roll_no"],
                    "department": p["department"],
                }
                for p in people
                if p["user_id"] != person_id
            ]
            fields = {
                "eventId": event_id,
                "student_id": person_id,
                "studentId": person_id,
                "team_id": team_id,
                "team_leader_id": leader_id,
                "team_leader_name": leader_row.get("team_leader_name") or leader_row.get("user_name", ""),
                "team_name": team_name,
                "team_members": other_members,
                "seats": 1,
                "legacy_team_backfill": True,
                "participant_scan_token": (
                    existing.get("participant_scan_token")
                    or _unique_participant_scan_token()
                ) if existing else _unique_participant_scan_token(),
            }
            if existing is None:
                event_registrations.insert_one({
                    "event_id": event_id,
                    "user_id": person_id,
                    "user_name": person["name"],
                    "user_email": person["email"],
                    "attendance_code": _unique_attendance_code(),
                    "feedback": None,
                    "created_at": leader_row.get("created_at", _utcnow()),
                    **fields,
                })
                repaired = True
            else:
                if not existing.get("attendance_code"):
                    fields["attendance_code"] = _unique_attendance_code()
                if not existing.get("participant_scan_token"):
                    fields["participant_scan_token"] = _unique_participant_scan_token()
                event_registrations.update_one(
                    {"_id": existing["_id"]},
                    {"$set": fields},
                )
    _ensure_participant_scan_tokens(event)
    return repaired


def _record_scan(event, volunteer_id, volunteer_name, raw_code):
    code = normalize_attendance_code(raw_code)
    if len(code) != CODE_LENGTH:
        if len(code) == 32:
            reg = event_registrations.find_one({
                "event_id": event["_id"],
                "participant_scan_token": code,
            })
        else:
            return "error", "Enter the full attendance code or scan the personal QR again."
    else:
        reg = event_registrations.find_one({
            "event_id": event["_id"],
            "attendance_code": code,
        })
        if reg is None:
            reg = event_registrations.find_one({
                "event_id": event["_id"],
                "participant_scan_token": code,
            })
    if reg is None:
        return "error", "This attendance code is not valid."
    if reg["event_id"] != event["_id"]:
        return "error", "This code belongs to a different event."
    if reg["user_id"] == volunteer_id:
        return "error", "You cannot mark your own attendance."
    name = reg.get("user_name") or "Participant"
    if _mark(event, reg, "volunteer_scan", {"_id": volunteer_id, "name": volunteer_name}):
        _safe(lambda: log_action(volunteer_id, "scan_attendance", "events", "events", event["_id"], {"user": str(reg["user_id"])}))
        return "ok", f"{name} marked present."
    return "already", f"{name} is already marked present."


def _volunteer_candidates(event, query_text):
    registered = [r["user_id"] for r in event_registrations.find({"event_id": event["_id"]}, {"user_id": 1})]
    held = [
        v["user_id"]
        for v in event_volunteers.find({"event_id": event["_id"], "status": {"$in": ["pending", "accepted"]}}, {"user_id": 1})
    ]
    declined = {
        v["user_id"]
        for v in event_volunteers.find({"event_id": event["_id"], "status": "declined"}, {"user_id": 1})
    }
    pattern = re.escape(query_text)
    found = users.find({
        "role": STUDENT,
        "is_active": True,
        "_id": {"$nin": registered + held},
        "$or": [
            {"name": {"$regex": pattern, "$options": "i"}},
            {"roll_no": {"$regex": pattern, "$options": "i"}},
            {"email": {"$regex": pattern, "$options": "i"}},
        ],
    }, {"name": 1, "roll_no": 1, "email": 1}).sort("name", 1).limit(SEARCH_LIMIT)
    return [
        {
            "user_id": str(u["_id"]),
            "name": u.get("name", "-"),
            "roll": u.get("roll_no", "-"),
            "email": u.get("email", "-"),
            "note": "Declined earlier" if u["_id"] in declined else "",
        }
        for u in found
    ]


def _event_from_form(form, user):
    title = form.get("title", "").strip()
    if len(title) < 3:
        raise ValueError("Event title must be at least 3 characters.")

    if user["role"] == HOD:
        department_id = user.get("department_id")
        if department_id is None:
            raise ValueError("Your account has no department assigned.")
    else:
        department_id = _oid(form.get("department_id", ""), "Choose a department.")
    if not departments.find_one({"_id": department_id}, {"_id": 1}):
        raise ValueError("Unknown department.")

    certificates = form.get("certificates_enabled", "")
    if certificates not in ("yes", "no"):
        raise ValueError("Choose Yes or No for certificates.")

    participation = form.get("participation", "")
    if participation not in ("individual", "team"):
        raise ValueError("Choose Individual or Team participation.")

    start_at, end_at = _parse_slot(form)
    if start_at <= _utcnow():
        raise ValueError("The event must start in the future.")

    capacity = _int_field(form, "capacity", 0)
    if capacity < 1:
        raise ValueError("Capacity must be at least 1.")

    if participation == "individual":
        team_min = 1
        team_max = 1
    else:
        team_min = _int_field(form, "team_min", 0)
        team_max = _int_field(form, "team_max", 0)
        if team_min < 2 or team_max < team_min or team_max > capacity or team_max > MAX_TEAM_EXTRA + 1:
            raise ValueError(
                f"Team size must be between 2 and {MAX_TEAM_EXTRA + 1} people, "
                "with min not above max and max not above capacity."
            )

    venue_id = _oid(form.get("venue_id", ""), "Choose a free room.")
    room = classrooms.find_one({"_id": venue_id, "is_bookable": True, "availability_status": "available"})
    if room is None:
        raise ValueError("This room is not available for booking.")
    if room.get("capacity", 0) < capacity:
        raise ValueError(f"{room['room_code']} seats only {room.get('capacity', 0)} people.")
    if _venue_busy(venue_id, start_at, end_at):
        raise ValueError("This room is already booked for that time.")

    category = form.get("category", "Other").strip()
    if category not in EVENT_CATEGORIES:
        category = "Other"

    reg_deadline = start_at
    raw_deadline = form.get("registration_deadline", "").strip()
    if raw_deadline:
        try:
            reg_deadline = datetime.strptime(raw_deadline, "%Y-%m-%dT%H:%M").replace(tzinfo=IST).astimezone(timezone.utc)
        except ValueError:
            raise ValueError("Registration deadline must be a valid date and time.")
        if reg_deadline > start_at:
            raise ValueError("Registration deadline cannot be after the event start time.")

    data = {
        "title": title,
        "category": category,
        "description": form.get("description", "").strip()[:1000],
        "department_id": department_id,
        "participation": participation,
        "start_at": start_at,
        "end_at": end_at,
        "registration_deadline": reg_deadline,
        "capacity": capacity,
        "team_min": team_min,
        "team_max": team_max,
        "certificates_enabled": certificates == "yes",
    }
    return data, room


def _expire_pending_events():
    now = _utcnow()
    count = 0
    for event in events.find({"status": "pending", "start_at": {"$lte": now}}):
        result = events.update_one(
            {"_id": event["_id"], "status": "pending"},
            {"$set": {
                "status": "rejected",
                "rejection_reason": AUTO_REJECT_REASON,
                "rejected_by_name": SYSTEM_NAME,
                "rejected_at": now,
                "updated_at": now,
            }},
        )
        if result.modified_count == 0:
            continue
        if event.get("booking_id"):
            hall_bookings.update_one(
                {"_id": event["booking_id"]},
                {"$set": {"status": "cancelled", "cancelled_at": now}},
            )
        _safe(lambda e=event: _notify(
            e["organizer_id"],
            "Event rejected",
            f"{e['title']} was rejected. Reason: {AUTO_REJECT_REASON}",
            e,
        ))
        count += 1
    certificates_issued = _issue_completed_event_certificates()
    return count, certificates_issued


def _issue_certificate_id(attendance, event):
    existing = attendance.get("certificate_id")
    if existing:
        return existing, False
    year = _end(event).astimezone(IST).year
    candidate = new_certificate_id(year)
    result = event_attendance.update_one(
        {
            "_id": attendance["_id"],
            "$or": [
                {"certificate_id": {"$exists": False}},
                {"certificate_id": None},
                {"certificate_id": ""},
            ],
        },
        {"$set": {"certificate_id": candidate, "certificate_issued_at": _utcnow()}},
    )
    if result.modified_count == 1:
        return candidate, True
    refreshed = event_attendance.find_one({"_id": attendance["_id"]}, {"certificate_id": 1})
    certificate_id = refreshed.get("certificate_id") if refreshed else None
    if not certificate_id:
        raise RuntimeError("Unable to persist the event certificate ID.")
    return certificate_id, False


def _issue_completed_event_certificates(event_id=None, user_id=None):
    now = _utcnow()
    issued = 0
    pending_event_ids = event_attendance.distinct("event_id", {
        "$or": [
            {"certificate_id": {"$exists": False}},
            {"certificate_id": None},
            {"certificate_id": ""},
        ],
    })
    if not pending_event_ids:
        return 0
    query = {
        "status": "approved",
        "certificates_enabled": True,
        "end_at": {"$lte": now},
        "_id": {"$in": pending_event_ids},
    }
    if event_id is not None:
        if event_id not in pending_event_ids:
            return 0
        query["_id"] = event_id
    attendance_query = {}
    if user_id is not None:
        event_ids = event_attendance.distinct("event_id", {"user_id": user_id})
        if not event_ids:
            return 0
        query["_id"] = {"$in": [oid for oid in event_ids if oid in pending_event_ids]}
        if not query["_id"]["$in"]:
            return 0
        attendance_query["user_id"] = user_id
    for event in events.find(query):
        attendance_query["event_id"] = event["_id"]
        for attendance in event_attendance.find(attendance_query):
            certificate_id, created = _issue_certificate_id(attendance, event)
            if created:
                issued += 1
                _safe(lambda a=attendance, cid=certificate_id, e=event: _notify(
                    a["user_id"],
                    "Event certificate ready",
                    f"Your individual certificate for {e['title']} has been generated. Certificate ID: {cid}.",
                    e,
                ))
    return issued


def _fb_score(fb, key):
    if not fb:
        return None
    value = fb.get(key)
    if value is None and key == "overall":
        value = fb.get("rating")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= 5 else None


def _parse_feedback(form):
    values = {}
    for key, label in FEEDBACK_ITEMS:
        raw = form.get(key, "").strip()
        if not raw.isdigit() or not 1 <= int(raw) <= 5:
            raise ValueError(f"Rate '{label}' from 1 to 5.")
        values[key] = int(raw)
    recommend = form.get("recommend", "")
    if recommend not in ("yes", "no"):
        raise ValueError("Tell us whether you would recommend this event.")
    values["recommend"] = recommend == "yes"
    values["comment"] = form.get("comment", "").strip()[:500]
    return values


def _feedback_summary(event_id):
    docs = event_registrations.find(
        {"event_id": event_id, "feedback": {"$ne": None}},
        {"user_name": 1, "feedback": 1},
    )
    responses = []
    totals = {key: [] for key, _ in FEEDBACK_ITEMS}
    recommends = []
    for r in docs:
        fb = r.get("feedback")
        if not fb:
            continue
        row = {
            "name": r.get("user_name", ""),
            "comment": fb.get("comment", ""),
            "submitted": _fmt(fb["submitted_at"]) if fb.get("submitted_at") else "-",
        }
        for key, _ in FEEDBACK_ITEMS:
            score = _fb_score(fb, key)
            row[key] = score if score is not None else "-"
            if score is not None:
                totals[key].append(score)
        if isinstance(fb.get("recommend"), bool):
            recommends.append(fb["recommend"])
        responses.append(row)

    def average(values):
        return round(sum(values) / len(values), 1) if values else None

    return {
        "count": len(responses),
        "averages": [{"label": label, "value": average(totals[key])} for key, label in FEEDBACK_ITEMS],
        "recommend_pct": round(100 * sum(recommends) / len(recommends)) if recommends else None,
        "responses": responses,
    }


def _winners_from_form(form):
    winners = []
    for place in WINNER_PLACES:
        name = form.get(f"name_{place}", "").strip()[:80]
        email = form.get(f"email_{place}", "").strip().lower()[:120]
        if not name and not email:
            continue
        if not name:
            raise ValueError(f"Enter the name for the {PLACE_ORDINAL[place]} place.")
        if email and ("@" not in email or "." not in email.split("@")[-1]):
            raise ValueError(f"Enter a valid email for the {PLACE_ORDINAL[place]} place, or leave it empty.")
        winners.append({"place": place, "name": name, "email": email})
    return winners


@events_bp.route("/tasks/expire-pending", methods=["GET"])
def expire_pending_task():
    expected = os.getenv("CRON_KEY", "")
    supplied = request.args.get("key", "")
    if not expected or not secrets.compare_digest(supplied, expected):
        abort(404)
    expired, certificates_issued = _expire_pending_events()
    return {"ok": True, "expired": expired, "certificates_issued": certificates_issued}


@events_bp.route("/", methods=["GET"])
@login_required
def list_events():
    _expire_pending_events()
    user = g.current_user
    conditions = [_visible_query(user)]
    status = request.args.get("status", "")
    is_student = user["role"] == STUDENT
    now = _utcnow()
    student_statuses = ("approved", "registered", "volunteered")
    if is_student:
        if status not in student_statuses:
            status = ""
        conditions.append({"status": "approved"})
        if status == "registered":
            registered_ids = event_registrations.distinct("event_id", {"user_id": user["_id"]})
            conditions.append({"_id": {"$in": registered_ids}})
        elif status == "volunteered":
            volunteered_ids = event_volunteers.distinct(
                "event_id", {"user_id": user["_id"], "status": "accepted"}
            )
            conditions.append({"_id": {"$in": volunteered_ids}})
        else:
            conditions.append({"end_at": {"$gt": now}})
    elif status == "mine" and not is_student:
        conditions.append({"organizer_id": user["_id"]})
    elif status == "past" and not is_student:
        conditions.append({"end_at": {"$lte": now}})
    elif status in STATUSES:
        conditions.append({"status": status})
    elif status not in student_statuses:
        status = ""
    category = request.args.get("category", "").strip()
    if category in EVENT_CATEGORIES:
        conditions.append({"category": category})
    query = {"$and": conditions} if len(conditions) > 1 else conditions[0]
    sort_direction = -1 if not is_student or status in ("registered", "volunteered") else 1
    rows = list(events.find(query).sort("start_at", sort_direction))
    names = _names_for([e.get("department_id") for e in rows])
    tags = _student_tags(user["_id"]) if is_student else {}
    attended_ids = set()
    if is_student and rows:
        attended_ids = {
            record["event_id"]
            for record in event_attendance.find(
                {"user_id": user["_id"], "event_id": {"$in": [event["_id"] for event in rows]}},
                {"event_id": 1},
            )
        }
    views = []
    for e in rows:
        view = _view(e, names)
        view["tag"] = tags.get(e["_id"], "")
        tag = view["tag"]
        if tag == "You are a volunteer in this event":
            view["student_status"] = "Volunteered"
            status_key = "volunteered"
        elif tag == "Registered":
            if e["_id"] in attended_ids:
                view["student_status"] = "Registered · Attended"
            elif _end(e) <= now:
                view["student_status"] = "Registered · Not scanned"
            else:
                view["student_status"] = "Registered"
            status_key = "registered"
        else:
            view["student_status"] = "Approved"
            status_key = "approved"
        if is_student and status and status != status_key:
            continue
        views.append(view)
    can_create = user["role"] in CREATORS
    return render_template(
        "modules/events.html",
        events=views,
        departments=_departments() if can_create else [],
        buildings=BUILDINGS,
        statuses=student_statuses if is_student else STATUSES + ("mine", "past"),
        categories=EVENT_CATEGORIES,
        status_filter=status,
        category_filter=category,
        can_create=can_create,
        is_hod=user["role"] == HOD,
        is_event_coordinator=user["role"] == EVENT_COORDINATOR,
        is_student=is_student,
    )


@events_bp.route("/", methods=["POST"])
@roles_required(*CREATORS)
def create_event():
    user = g.current_user
    try:
        data, room = _event_from_form(request.form, user)
    except ValueError as exc:
        flash(str(exc))
        return redirect(url_for("events.list_events"))

    now = _utcnow()
    event_id = ObjectId()
    booking_id = ObjectId()
    coordinator_created = user["role"] == EVENT_COORDINATOR
    event_document = {
        "_id": event_id,
        **data,
        "organizer_id": user["_id"],
        "organizer_name": user.get("name", ""),
        "organizer_role": user.get("role", ""),
        "status": "approved" if coordinator_created else "pending",
        "venue_id": room["_id"],
        "venue_code": room["room_code"],
        "qr_token": secrets.token_urlsafe(16),
        "approved_by": user["_id"] if coordinator_created else None,
        "approved_by_name": user.get("name", "") if coordinator_created else "",
        "approved_at": now if coordinator_created else None,
        "rejected_by": None,
        "rejected_by_name": "",
        "rejected_at": None,
        "rejection_reason": "",
        "feedback_resubmission": False,
        "winners": [],
        "offline_notice": False,
        "booking_id": booking_id,
        "created_at": now,
        "updated_at": now,
    }
    booking_document = {
        "_id": booking_id,
        "module": "events",
        "event_id": event_id,
        "venue_id": room["_id"],
        "venue_code": room["room_code"],
        "start_at": data["start_at"],
        "end_at": data["end_at"],
        "booked_by": user["_id"],
        "booked_by_name": user.get("name", ""),
        "department_id": data["department_id"],
        "purpose": f"Event: {data['title']}",
        "status": "approved" if coordinator_created else "pending",
        "created_at": now,
    }
    if not create_venue_booking(
        room["_id"],
        data["start_at"],
        data["end_at"],
        booking_document,
        extra_documents=((events, event_document),),
    ):
        flash("This room was just booked or is no longer available.")
        return redirect(url_for("events.list_events"))

    event = events.find_one({"_id": event_id})
    if not coordinator_created:
        role_label = user.get("role", "").replace("_", " ").title()
        for approver in _approvers_for(data["department_id"]):
            if approver["_id"] == user["_id"]:
                continue
            _safe(lambda a=approver: _notify(
                a["_id"],
                "Event awaiting approval",
                f"{data['title']} by {user.get('name', '')} ({role_label}). "
                f"Event date: {_fmt(data['start_at'])}. Submitted: {_fmt(now)}. Action required: approve or reject.",
                event,
            ))
    _safe(lambda: log_action(user["_id"], "create_event", "events", "events", event_id))
    flash("Event created and published." if coordinator_created else "Event submitted for approval.")
    return _back(event)


@events_bp.route("/my-certificates", methods=["GET"])
@roles_required(STUDENT)
def my_certificates():
    user = g.current_user
    _issue_completed_event_certificates(user_id=user["_id"])
    attended_ids = [a["event_id"] for a in event_attendance.find({"user_id": user["_id"]}, {"event_id": 1})]
    rows = []
    if attended_ids:
        rows = list(
            events.find({
                "_id": {"$in": attended_ids},
                "certificates_enabled": True,
                "status": "approved",
                "end_at": {"$lt": _utcnow()},
            }).sort("end_at", -1)
        )
    items = [{"id": str(e["_id"]), "title": e["title"], "end": _fmt(e["end_at"])} for e in rows]
    return render_template("modules/my_certificates.html", items=items)


@events_bp.route("/winners/", methods=["GET"])
@roles_required(*VIEWERS)
def winners_index():
    user = g.current_user
    clauses = [{"organizer_id": user["_id"]}]
    if user["role"] in MANAGERS:
        query = {"status": "approved"}
    else:
        if user["role"] == HOD and user.get("department_id"):
            clauses.append({"department_id": user["department_id"]})
        query = {"status": "approved", "$or": clauses}
    rows = []
    for e in events.find(query).sort("start_at", -1).limit(200):
        rows.append({
            "id": str(e["_id"]),
            "title": e["title"],
            "start": _fmt(e["start_at"]),
            "winners": len(e.get("winners", [])),
            "offline": bool(e.get("offline_notice")),
        })
    return render_template("modules/event_winners.html", mode="index", rows=rows)


@events_bp.route("/<event_id>/winners", methods=["GET", "POST"])
@login_required
def event_winners(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        return _deny_back(event, "Only the organiser, the department HOD, or a coordinator or admin can record results.")
    if event["status"] != "approved":
        return _deny_back(event, "Results can be recorded only for approved events.")

    if request.method == "POST":
        try:
            winners = _winners_from_form(request.form)
        except ValueError as exc:
            return _deny_back(event, str(exc))
        now = _utcnow()
        events.update_one({"_id": event["_id"]}, {"$set": {"winners": winners, "updated_at": now}})
        for w in winners:
            if not w["email"]:
                continue
            account = users.find_one({"email": w["email"], "role": STUDENT, "is_active": True}, {"_id": 1})
            if account:
                _safe(lambda a=account, p=w["place"]: _notify(
                    a["_id"],
                    "Result announced",
                    f"You are placed {PLACE_ORDINAL[p]} in {event['title']}.",
                    event,
                ))
        if request.form.get("offline_notice") == "yes" and not event.get("offline_notice"):
            for reg in event_registrations.find({"event_id": event["_id"]}, {"user_id": 1}):
                _safe(lambda r=reg: _notify(
                    r["user_id"],
                    "Offline certificate",
                    f"{event['title']}: an offline certificate will be provided. Please collect it from the event coordinator.",
                    event,
                ))
            events.update_one({"_id": event["_id"]}, {"$set": {"offline_notice": True, "offline_notice_at": now}})
        _safe(lambda: log_action(user["_id"], "set_winners", "events", "events", event["_id"], {"count": len(winners)}))
        flash("Results saved.")
        return redirect(url_for("events.event_winners", event_id=str(event["_id"])))

    existing = {w["place"]: w for w in event.get("winners", [])}
    slots = [
        {
            "place": p,
            "label": f"{PLACE_ORDINAL[p]} place",
            "name": existing.get(p, {}).get("name", ""),
            "email": existing.get(p, {}).get("email", ""),
        }
        for p in WINNER_PLACES
    ]
    return render_template(
        "modules/event_winners.html",
        mode="event",
        ev=_view(event, _names_for([event.get("department_id")])),
        slots=slots,
        offline_notice=bool(event.get("offline_notice")),
        registrants=event_registrations.count_documents({"event_id": event["_id"]}),
    )


@events_bp.route("/<event_id>", methods=["GET"])
@login_required
def event_detail(event_id):
    _expire_pending_events()
    user = g.current_user
    event = _load_event(event_id)
    manage = _can_manage(user, event)
    if manage:
        _ensure_team_member_registrations(event)
    can_approve_here = _can_approve(user, event) and event["status"] == "pending"
    if event["status"] != "approved" and not (manage or can_approve_here):
        flash("This event is not available to you.")
        return redirect(url_for("events.list_events"))

    now = _utcnow()
    oid = event["_id"]
    attended = {a["user_id"]: a for a in event_attendance.find({"event_id": oid})}
    mine_raw = event_registrations.find_one({"event_id": oid, "user_id": user["_id"]})
    volunteer_doc = _volunteer_doc(event, user["_id"]) if user["role"] == STUDENT else None
    volunteer_status = volunteer_doc["status"] if volunteer_doc else ""
    seats_used = _seats_used(oid)
    ended = now >= _end(event)
    attended_me = user["_id"] in attended
    approved = event["status"] == "approved"
    started = now >= _start(event)
    reg_deadline = _utc(event["registration_deadline"]) if event.get("registration_deadline") else _start(event)
    reg_closed = now >= reg_deadline
    waitlisted = event_waitlist.find_one({"event_id": oid, "user_id": user["_id"]}, {"_id": 1}) is not None
    waitlist_count = event_waitlist.count_documents({"event_id": oid})
    team_max = event.get("team_max", 1)
    team_min = event.get("team_min", 1)
    certificates_enabled = bool(event.get("certificates_enabled", False))
    holds_volunteer = volunteer_status in ("pending", "accepted")
    minimal = user["role"] == STUDENT and mine_raw is None and volunteer_doc is None
    registering = (
        approved and not reg_closed and mine_raw is None and not holds_volunteer
        and user["role"] in REGISTRANTS and seats_used < event["capacity"]
    )
    can_waitlist = (
        approved and not reg_closed and mine_raw is None and not holds_volunteer
        and user["role"] in REGISTRANTS and seats_used >= event["capacity"]
    )
    analytics = None
    if manage:
        reg_count = event_registrations.count_documents({"event_id": oid})
        att_count = len(attended)
        fill_pct = round((seats_used / event["capacity"]) * 100) if event.get("capacity") else 0
        att_pct = round((att_count / reg_count) * 100) if reg_count else 0
        analytics = {
            "registrations": reg_count,
            "seats_used": seats_used,
            "fill_pct": fill_pct,
            "attended": att_count,
            "attendance_pct": att_pct,
            "waitlist": waitlist_count,
        }
    regs = list(event_registrations.find({"event_id": oid}).sort("created_at", 1)) if manage else []
    mine_code = mine_raw.get("attendance_code", "") if mine_raw else ""
    can_assign = _can_assign_volunteers(user, event) and approved

    my_fb = mine_raw.get("feedback") if mine_raw else None
    fb_resubmission = bool(event.get("feedback_resubmission", False))
    can_feedback = bool(mine_raw) and attended_me and ended and approved and (not my_fb or fb_resubmission)
    my_scores = {key: _fb_score(my_fb, key) for key, _ in FEEDBACK_ITEMS} if my_fb else None
    my_fb_submitted = _fmt(my_fb["submitted_at"]) if my_fb and my_fb.get("submitted_at") else ""

    scanner_link = ""
    if volunteer_status == "accepted" and volunteer_doc.get("scan_token") and approved and not ended:
        scanner_link = _scanner_url(volunteer_doc["scan_token"])

    student_tag = ""
    if volunteer_status == "accepted":
        student_tag = "You are a volunteer in this event"
    elif volunteer_status == "pending":
        student_tag = "Volunteer invitation waiting for your response"
    elif mine_raw is not None:
        student_tag = "You are registered for this event"

    return render_template(
        "modules/event_detail.html",
        ev=_view(event, _names_for([event.get("department_id")])),
        student_tag=student_tag,
        minimal=minimal,
        ended=ended,
        can_approve=can_approve_here,
        can_cancel=manage and event["status"] in ("pending", "approved"),
        can_export=manage,
        can_view_regs=manage,
        can_register=registering,
        can_waitlist=can_waitlist,
        waitlisted=waitlisted,
        waitlist_count=waitlist_count,
        reg_closed=reg_closed,
        analytics=analytics,
        departments=_departments() if registering else [],
        member_slots=list(range(min(max(team_max - 1, 0), MAX_TEAM_EXTRA))),
        team_min=team_min,
        team_max=team_max,
        team_mode=team_max > 1,
        mine=_reg_view(mine_raw, attended) if mine_raw else None,
        mine_code=mine_code,
        can_withdraw=(
            mine_raw is not None
            and mine_raw.get("team_leader_id", user["_id"]) == user["_id"]
            and not started
            and not attended_me
        ),
        checkin_open=_checkin_open(event, now),
        attended_me=attended_me,
        certificates_enabled=certificates_enabled,
        certificate_ready=attended_me and ended and approved and certificates_enabled,
        can_toggle_certificates=manage and event["status"] != "cancelled" and not ended,
        volunteer_pending=volunteer_status == "pending" and approved and not ended,
        scanner_link=scanner_link,
        current_user_id=user["_id"],
        can_assign_volunteers=can_assign,
        accepted_volunteers=event_volunteers.count_documents({"event_id": oid, "status": "accepted"}),
        pending_volunteers=event_volunteers.count_documents({"event_id": oid, "status": "pending"}),
        regs=[_reg_view(r, attended) for r in regs],
        seats_used=seats_used,
        seats_left=max(event["capacity"] - seats_used, 0),
        can_feedback=can_feedback,
        my_scores=my_scores,
        my_feedback_submitted=my_fb_submitted,
        feedback_items=[{"key": k, "label": label} for k, label in FEEDBACK_ITEMS],
        feedback_resubmission=fb_resubmission,
        feedback_summary=_feedback_summary(oid) if manage else None,
        can_manage_feedback=manage,
        can_winners=manage and approved,
        offline_notice=bool(event.get("offline_notice")),
    )


@events_bp.route("/<event_id>/attendance-status", methods=["GET"])
@login_required
def attendance_status(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        abort(403)
    _ensure_team_member_registrations(event)
    registrations = list(event_registrations.find({"event_id": event["_id"]}).sort("created_at", 1))
    attended = {
        row["user_id"]: row
        for row in event_attendance.find({"event_id": event["_id"]})
    }
    participants = [_reg_view(registration, attended) for registration in registrations]
    present = sum(1 for participant in participants if participant["attended"])
    response = jsonify({
        "participants": [
            {
                "user_id": participant["user_id"],
                "attended": participant["attended"],
                "method": participant["method"],
            }
            for participant in participants
        ],
        "registrations": len(participants),
        "attended": present,
        "pending": len(participants) - present,
        "attendance_pct": round((present / len(participants)) * 100) if participants else 0,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@events_bp.route("/<event_id>/feedback", methods=["POST"])
@login_required
def submit_feedback(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if event["status"] != "approved":
        return _deny_back(event, "Feedback is not open for this event.")
    if _utcnow() < _end(event):
        return _deny_back(event, "Feedback opens after the event ends.")

    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    attended = event_attendance.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1})
    if reg is None or attended is None:
        return _deny_back(event, "Only attendees can leave feedback.")

    existing = reg.get("feedback")
    if existing and not event.get("feedback_resubmission", False):
        return _deny_back(event, "You have already sent feedback for this event.")

    try:
        values = _parse_feedback(request.form)
    except ValueError as exc:
        return _deny_back(event, str(exc))

    now = _utcnow()
    values["submitted_at"] = now
    if existing:
        values["times_submitted"] = int(existing.get("times_submitted", 1)) + 1
        values["first_submitted_at"] = existing.get("first_submitted_at") or existing.get("submitted_at")
    else:
        values["times_submitted"] = 1
        values["first_submitted_at"] = now

    event_registrations.update_one({"_id": reg["_id"]}, {"$set": {"feedback": values}})
    _safe(lambda: log_action(user["_id"], "submit_feedback", "events", "events", event["_id"]))
    flash("Thank you for your feedback." if not existing else "Your feedback has been updated.")
    return _back(event)


@events_bp.route("/<event_id>/feedback-settings", methods=["POST"])
@login_required
def feedback_settings(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        return _deny_back(event, "You do not have permission to change feedback settings.")
    allow = request.form.get("resubmission") == "yes"
    events.update_one(
        {"_id": event["_id"]},
        {"$set": {"feedback_resubmission": allow, "updated_at": _utcnow()}},
    )
    _safe(lambda: log_action(user["_id"], "feedback_resubmission", "events", "events", event["_id"], {"allowed": allow}))
    flash("Students can now resubmit feedback." if allow else "Resubmission is turned off.")
    return _back(event)


@events_bp.route("/<event_id>/volunteers", methods=["GET"])
@login_required
def volunteers_page(event_id):
    _expire_pending_events()
    user = g.current_user
    event = _load_event(event_id)
    if not _can_assign_volunteers(user, event):
        return _deny_back(event, "Only the organiser, the department HOD, or a coordinator or admin can manage volunteers for this event.")
    query_text = request.args.get("q", "").strip()[:60]
    candidates = _volunteer_candidates(event, query_text) if query_text else []
    assigned = list(event_volunteers.find({"event_id": event["_id"]}).sort("assigned_at", 1))
    people = {
        u["_id"]: u
        for u in users.find({"_id": {"$in": [a["user_id"] for a in assigned]}}, {"name": 1, "roll_no": 1, "email": 1})
    }
    rows = []
    for a in assigned:
        person = people.get(a["user_id"], {})
        link = ""
        if a["status"] == "accepted" and a.get("scan_token"):
            link = _scanner_url(a["scan_token"])
        rows.append({
            "user_id": str(a["user_id"]),
            "name": person.get("name", "-"),
            "roll": person.get("roll_no", "-"),
            "status": a["status"],
            "status_label": {
                "pending": "Awaiting response",
                "accepted": "Accepted",
                "declined": "Declined",
            }.get(a["status"], a["status"]),
            "link": link,
        })
    return render_template(
        "modules/event_volunteers.html",
        ev=_view(event, _names_for([event.get("department_id")])),
        q=query_text,
        candidates=candidates,
        rows=rows,
        can_assign=event["status"] == "approved",
    )


@events_bp.route("/<event_id>/volunteers", methods=["POST"])
@login_required
def add_volunteer(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_assign_volunteers(user, event):
        return _deny_back(event, "Only the organiser, the department HOD, or a coordinator or admin can invite volunteers.")
    if event["status"] != "approved":
        return _deny_back(event, "Volunteers can be invited once the event is approved.")
    try:
        target = to_oid(request.form.get("user_id", ""))
    except ValueError:
        return _deny_back(event, "Choose a student.")
    if _is_registered(event, target):
        return _deny_back(event, "This student is registered as a participant, so they cannot be a volunteer.")
    student = users.find_one({"_id": target, "role": STUDENT, "is_active": True}, {"name": 1})
    if student is None:
        return _deny_back(event, "Only active student accounts can be volunteers.")

    existing = _volunteer_doc(event, target)
    if existing and existing.get("status") in ("pending", "accepted"):
        return _deny_back(event, "This student already holds a volunteer role for this event.")

    now = _utcnow()
    if existing:
        event_volunteers.update_one(
            {"_id": existing["_id"]},
            {"$set": {
                "status": "pending",
                "assigned_by": user["_id"],
                "assigned_at": now,
                "responded_at": None,
                "scan_token": None,
            }},
        )
    else:
        try:
            event_volunteers.insert_one({
                "event_id": event["_id"],
                "user_id": target,
                "status": "pending",
                "scan_token": None,
                "assigned_by": user["_id"],
                "assigned_at": now,
                "responded_at": None,
            })
        except DuplicateKeyError:
            return _deny_back(event, "This student already has a volunteer record for this event.")

    _safe(lambda: _notify(
        target,
        "Volunteer request",
        f"You are invited to volunteer for {event['title']} on {_fmt(event['start_at'])} "
        f"at {event.get('venue_code', '-')}. Open the event to accept or decline.",
        event,
        "volunteer",
    ))
    _safe(lambda: log_action(user["_id"], "assign_volunteer", "events", "events", event["_id"], {"user": str(target)}))
    flash(f"{student.get('name', 'Student')} invited. They get scanner access only after they accept.")
    return redirect(url_for("events.volunteers_page", event_id=str(event["_id"])))


@events_bp.route("/<event_id>/volunteers/<user_id>/remove", methods=["POST"])
@login_required
def remove_volunteer(event_id, user_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_assign_volunteers(user, event):
        return _deny_back(event, "Only the organiser, the department HOD, or a coordinator or admin can remove volunteers.")
    try:
        target = to_oid(user_id)
    except ValueError:
        return _deny_back(event, "This volunteer could not be found.")
    doc = _volunteer_doc(event, target)
    if doc is None:
        return _deny_back(event, "This student is not a volunteer for this event.")
    event_volunteers.delete_one({"_id": doc["_id"]})
    _safe(lambda: _notify(
        target,
        "Volunteer role removed",
        f"You are no longer a volunteer for {event['title']}. Your scanner link has stopped working.",
        event,
        "volunteer",
    ))
    _safe(lambda: log_action(user["_id"], "remove_volunteer", "events", "events", event["_id"], {"user": str(target)}))
    flash("Volunteer removed. Their scanner link has stopped working.")
    return redirect(url_for("events.volunteers_page", event_id=str(event["_id"])))


@events_bp.route("/<event_id>/volunteers/<user_id>/regenerate", methods=["POST"])
@login_required
def regenerate_scanner_link(event_id, user_id):
    user = g.current_user
    event = _load_event(event_id)
    try:
        target = to_oid(user_id)
    except ValueError:
        return _deny_back(event, "This volunteer could not be found.")
    is_self = user["_id"] == target
    if not (is_self or _can_assign_volunteers(user, event)):
        return _deny_back(event, "You can only regenerate your own scanner link.")
    doc = _volunteer_doc(event, target)
    if doc is None or doc.get("status") != "accepted":
        return _deny_back(event, "This volunteer does not have active scanner access.")
    if event["status"] != "approved" or _utcnow() > _end(event):
        return _deny_back(event, "Scanner links cannot be changed for this event now.")
    event_volunteers.update_one(
        {"_id": doc["_id"]},
        {"$set": {"scan_token": _new_scan_token(), "token_regenerated_at": _utcnow()}},
    )
    _safe(lambda: log_action(user["_id"], "regenerate_scanner_link", "events", "events", event["_id"], {"user": str(target)}))
    flash("New scanner link created. The old link no longer works.")
    if is_self:
        return _back(event)
    return redirect(url_for("events.volunteers_page", event_id=str(event["_id"])))


@events_bp.route("/<event_id>/volunteer-response", methods=["POST"])
@roles_required(*REGISTRANTS)
def volunteer_response(event_id):
    user = g.current_user
    event = _load_event(event_id)
    doc = _volunteer_doc(event, user["_id"])
    if doc is None or doc.get("status") != "pending":
        return _deny_back(event, "You have no pending volunteer request for this event.")
    if event["status"] != "approved" or _utcnow() > _end(event):
        return _deny_back(event, "This event is no longer open for volunteer responses.")
    action = request.form.get("action", "")
    if action not in ("accept", "decline"):
        return _deny_back(event, "Choose Accept or Decline.")

    if action == "accept":
        update = {"status": "accepted", "scan_token": _new_scan_token(), "responded_at": _utcnow()}
    else:
        update = {"status": "declined", "scan_token": None, "responded_at": _utcnow()}
    result = event_volunteers.update_one(
        {"_id": doc["_id"], "status": "pending"},
        {"$set": update},
    )
    if result.modified_count == 0:
        return _deny_back(event, "This request was already answered.")

    verb = "accepted" if action == "accept" else "declined"
    if doc.get("assigned_by"):
        _safe(lambda: _notify(
            doc["assigned_by"],
            "Volunteer response",
            f"{user.get('name', 'A student')} {verb} the volunteer role for {event['title']}.",
            event,
            "volunteer",
        ))
    _safe(lambda: log_action(user["_id"], f"volunteer_{verb}", "events", "events", event["_id"]))
    if action == "accept":
        flash("You accepted. Your private scanner link is now shown below.")
    else:
        flash("You declined the volunteer role. No scanner access was given.")
    return _back(event)


def _private_scanner_context(token):
    if not token or len(token) < 20:
        return None
    doc = event_volunteers.find_one({"scan_token": token, "status": "accepted"})
    if doc is None:
        return None
    event = events.find_one({"_id": doc["event_id"]})
    volunteer = users.find_one({"_id": doc["user_id"], "is_active": True}, {"name": 1})
    if event is None or volunteer is None:
        return None
    return doc, event, volunteer


def _scanner_roster(event):
    registrations = list(event_registrations.find(
        {"event_id": event["_id"]},
        {"user_id": 1, "user_name": 1, "team_name": 1, "team_leader_id": 1},
    ).sort("created_at", 1))
    user_ids = [registration["user_id"] for registration in registrations]
    attended = {
        row["user_id"]: row
        for row in event_attendance.find(
            {"event_id": event["_id"], "user_id": {"$in": user_ids}},
            {"user_id": 1, "method": 1},
        )
    } if user_ids else {}

    present = []
    pending = []
    for registration in registrations:
        team_name = registration.get("team_name") or ""
        is_team_leader = registration.get("team_leader_id", registration["user_id"]) == registration["user_id"]
        person = {
            "name": registration.get("user_name", "Participant"),
            "team": team_name or "Individual",
            "role": "Team leader" if team_name and is_team_leader else "Team member" if team_name else "Individual",
        }
        (present if registration["user_id"] in attended else pending).append(person)
    return {
        "present": present,
        "pending": pending,
        "total": len(registrations),
        "present_count": len(present),
        "pending_count": len(pending),
    }


@events_bp.route("/scan/<token>/roster", methods=["GET"])
def private_scanner_roster(token):
    context = _private_scanner_context(token)
    if context is None:
        return jsonify({"error": "This scanner link is not valid or has been revoked."}), 404
    _, event, _ = context
    _ensure_team_member_registrations(event)
    response = jsonify(_scanner_roster(event))
    response.headers["Cache-Control"] = "no-store"
    return response


@events_bp.route("/scan/<token>", methods=["GET", "POST"])
def private_scanner(token):
    invalid_message = "This scanner link is not valid or has been revoked. Ask the organiser for a new link."
    context = _private_scanner_context(token)
    if context is None:
        if request.method == "POST" and request.accept_mimetypes.best == "application/json":
            return jsonify({"state": "error", "message": invalid_message}), 404
        response = make_response(render_template("modules/scanner.html", invalid=True, message=invalid_message))
        response.headers["Cache-Control"] = "no-store"
        return response

    doc, event, volunteer = context
    _ensure_team_member_registrations(event)
    now = _utcnow()
    closed_reason = ""
    if event["status"] != "approved":
        closed_reason = "This event is not active."
    elif now > _end(event):
        closed_reason = "This event has ended."
    elif now < _start(event):
        closed_reason = f"Scanning opens when the event starts at {_fmt(event['start_at'])}."

    state = ""
    message = ""
    code = ""
    if request.method == "POST":
        if closed_reason:
            state, message = "error", closed_reason
        else:
            code = normalize_attendance_code(request.form.get("code", ""))
            state, message = _record_scan(event, doc["user_id"], volunteer.get("name", ""), code)
        if request.accept_mimetypes.best == "application/json":
            response = jsonify({"state": state, "message": message, **_scanner_roster(event)})
            response.headers["Cache-Control"] = "no-store"
            return response

    response = make_response(render_template(
        "modules/scanner.html",
        invalid=False,
        ev=_view(event, _names_for([event.get("department_id")])),
        can_scan=not closed_reason,
        closed_message=closed_reason,
        action_url=url_for("events.private_scanner", token=token),
        roster_url=url_for("events.private_scanner_roster", token=token),
        roster=_scanner_roster(event),
        code=code,
        state=state,
        message=message,
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


@events_bp.route("/<event_id>/approve", methods=["POST"])
@roles_required(*APPROVERS)
def approve_event(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_approve(user, event):
        return _deny_back(event, "Only the HOD of this event's department, a Campus Admin, Super Admin or Event Coordinator can approve it. You cannot approve your own event.")
    if event["status"] == "pending" and _utcnow() >= _start(event):
        _expire_pending_events()
        return _deny_back(event, "The start time has passed, so this event was rejected automatically.")
    if event["status"] != "pending":
        return _deny_back(event, "This event has already been processed.")

    now = _utcnow()
    result = events.update_one(
        {"_id": event["_id"], "status": "pending"},
        {"$set": {
            "status": "approved",
            "approved_by": user["_id"],
            "approved_by_name": user.get("name", ""),
            "approved_at": now,
            "updated_at": now,
        }},
    )
    if result.modified_count == 0:
        return _deny_back(event, "This event has already been processed.")
    if event.get("booking_id"):
        hall_bookings.update_one({"_id": event["booking_id"]}, {"$set": {"status": "confirmed"}})
    _safe(lambda: _notify(
        event["organizer_id"],
        "Event approved",
        f"{event['title']} has been approved by {user.get('name', '')}.",
        event,
    ))
    _safe(lambda: log_action(user["_id"], "approve_event", "events", "events", event["_id"]))
    flash("Event approved.")
    return _back(event)


@events_bp.route("/<event_id>/reject", methods=["POST"])
@roles_required(*APPROVERS)
def reject_event(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_approve(user, event):
        return _deny_back(event, "Only the HOD of this event's department, a Campus Admin, Super Admin or Event Coordinator can reject it. You cannot reject your own event.")
    if event["status"] == "pending" and _utcnow() >= _start(event):
        _expire_pending_events()
        return _deny_back(event, "The start time has passed, so this event was rejected automatically.")
    if event["status"] != "pending":
        return _deny_back(event, "This event has already been processed.")

    reason = request.form.get("reason", "").strip()[:300]
    now = _utcnow()
    result = events.update_one(
        {"_id": event["_id"], "status": "pending"},
        {"$set": {
            "status": "rejected",
            "rejected_by": user["_id"],
            "rejected_by_name": user.get("name", ""),
            "rejected_at": now,
            "rejection_reason": reason,
            "updated_at": now,
        }},
    )
    if result.modified_count == 0:
        return _deny_back(event, "This event has already been processed.")
    if event.get("booking_id"):
        hall_bookings.update_one(
            {"_id": event["booking_id"]},
            {"$set": {"status": "cancelled", "cancelled_at": now, "cancelled_by": user["_id"]}},
        )
    message = f"{event['title']} was not approved by {user.get('name', '')}."
    if reason:
        message += f" Reason: {reason}"
    _safe(lambda: _notify(event["organizer_id"], "Event rejected", message, event))
    _safe(lambda: log_action(user["_id"], "reject_event", "events", "events", event["_id"], {"reason": reason}))
    flash("Event rejected.")
    return _back(event)


@events_bp.route("/<event_id>/cancel", methods=["POST"])
@login_required
def cancel_event(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        return _deny_back(event, "You do not have permission to cancel this event.")
    if event["status"] not in ("pending", "approved"):
        return _deny_back(event, "This event cannot be cancelled.")

    now = _utcnow()
    events.update_one({"_id": event["_id"]}, {"$set": {"status": "cancelled", "updated_at": now}})
    if event.get("booking_id"):
        hall_bookings.update_one(
            {"_id": event["booking_id"]},
            {"$set": {"status": "cancelled", "cancelled_at": now, "cancelled_by": user["_id"]}},
        )
    for reg in event_registrations.find({"event_id": event["_id"]}, {"user_id": 1}):
        _safe(lambda r=reg: _notify(r["user_id"], "Event cancelled", f"{event['title']} has been cancelled.", event))
    _safe(lambda: log_action(user["_id"], "cancel_event", "events", "events", event["_id"]))
    flash("Event cancelled.")
    return redirect(url_for("events.list_events"))


@events_bp.route("/<event_id>/certificates", methods=["POST"])
@login_required
def set_certificates(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        return _deny_back(event, "You do not have permission to change certificate settings.")
    if event["status"] == "cancelled" or _utcnow() >= _end(event):
        return _deny_back(event, "Certificate settings cannot change for this event now.")
    enabled = request.form.get("certificates_enabled") == "yes"
    events.update_one({"_id": event["_id"]}, {"$set": {"certificates_enabled": enabled, "updated_at": _utcnow()}})
    _safe(lambda: log_action(user["_id"], "set_certificates", "events", "events", event["_id"], {"enabled": enabled}))
    flash("Certificates enabled." if enabled else "Certificates disabled.")
    return _back(event)


@events_bp.route("/<event_id>/register", methods=["POST"])
@roles_required(*REGISTRANTS)
def register(event_id):
    user = g.current_user
    event = _load_event(event_id)
    team_max = event.get("team_max", 1)
    team_min = event.get("team_min", 1)
    try:
        if event["status"] != "approved":
            raise ValueError("Registration is not open for this event.")
        reg_deadline = _utc(event["registration_deadline"]) if event.get("registration_deadline") else _start(event)
        if _utcnow() >= reg_deadline:
            raise ValueError("Registration deadline has passed for this event.")
        if event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1}):
            raise ValueError("You are already registered for this event.")
        if _holds_volunteer_role(event, user["_id"]):
            raise ValueError("You are a volunteer for this event, so you cannot register as a participant.")

        team_name = ""
        members = []
        if team_max > 1:
            team_name = request.form.get("team_name", "").strip()[:80]
            members = _members_from_form(request.form, team_max)
        if any(member["user_id"] == user["_id"] for member in members):
            raise ValueError("You cannot add yourself as a team member.")
        for member in members:
            if event_registrations.find_one({"event_id": event["_id"], "user_id": member["user_id"]}, {"_id": 1}):
                raise ValueError(f"{member['name']} is already registered for this event.")
            if _holds_volunteer_role(event, member["user_id"]):
                raise ValueError(f"{member['name']} is a volunteer for this event and cannot also register.")
        seats = 1 + len(members)
        if seats < team_min or seats > team_max:
            raise ValueError(
                f"Your team must have between {team_min} and {team_max} people, including you. "
                f"You have entered {seats}."
            )
        if seats > 1 and not team_name:
            raise ValueError("Enter a team name.")
        if _seats_used(event["_id"]) + seats > event["capacity"]:
            raise ValueError("Not enough seats left for this registration.")
    except ValueError as exc:
        flash(str(exc))
        return _back(event)

    team_id = ObjectId()
    registered_people = [{"user_id": user["_id"], **user}] + members
    department_names = _names_for([person.get("department_id") for person in registered_people])
    roster = [
        {
            "user_id": person["user_id"],
            "name": person.get("name") or person.get("email", ""),
            "email": person.get("email", ""),
            "roll_no": person.get("roll_no", ""),
            "department": department_names.get(person.get("department_id"), "-"),
        }
        for person in registered_people
    ]
    registration_time = _utcnow()
    registration_docs = []
    attendance_codes = set()
    for person in registered_people:
        participant_id = person["user_id"]
        attendance_code = _unique_attendance_code()
        while attendance_code in attendance_codes:
            attendance_code = _unique_attendance_code()
        attendance_codes.add(attendance_code)
        participant_scan_token = _unique_participant_scan_token()
        registration_docs.append({
            "event_id": event["_id"],
            "eventId": event["_id"],
            "user_id": participant_id,
            "student_id": participant_id,
            "studentId": participant_id,
            "user_name": person.get("name") or person.get("email", ""),
            "user_email": person.get("email", ""),
            "team_id": team_id,
            "team_leader_id": user["_id"],
            "team_leader_name": user.get("name") or user.get("email", ""),
            "team_name": team_name,
            "team_members": [member for member in roster if member["user_id"] != participant_id],
            "seats": 1,
            "attendance_code": attendance_code,
            "participant_scan_token": participant_scan_token,
            "feedback": None,
            "created_at": registration_time,
        })
    try:
        for registration in registration_docs:
            event_registrations.insert_one(registration)
    except DuplicateKeyError:
        event_registrations.delete_many({"event_id": event["_id"], "team_id": team_id})
        flash("You are already registered for this event.")
        return _back(event)

    leader_name = user.get("name") or user.get("email") or "The team leader"
    for member in members:
        _safe(lambda m=member: _notify(
            m["user_id"],
            "Team registration confirmed",
            f"{leader_name} registered you as a member of team {team_name} for {event['title']}. "
            "Your event registration is confirmed. Show your own QR code to a volunteer at check-in; "
            "a teammate's scan does not mark your attendance.",
            event,
        ))
    _safe(lambda: log_action(user["_id"], "register_event", "events", "events", event["_id"], {"seats": seats}))
    flash("You are registered. Your personal attendance QR and code are below. Each team member must show their own QR to a volunteer.")
    return _back(event)


@events_bp.route("/<event_id>/unregister", methods=["POST"])
@roles_required(*REGISTRANTS)
def unregister(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if _utcnow() >= _start(event):
        return _deny_back(event, "You cannot withdraw after the event has started.")
    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    if reg is None:
        return _deny_back(event, "You are not registered for this event.")
    if reg.get("team_leader_id", user["_id"]) != user["_id"]:
        return _deny_back(event, "Ask your team leader to withdraw the team registration.")
    team_query = {"event_id": event["_id"], "team_id": reg.get("team_id")} if reg.get("team_id") else {
        "event_id": event["_id"], "user_id": user["_id"],
    }
    participant_ids = [r["user_id"] for r in event_registrations.find(team_query, {"user_id": 1})]
    if event_attendance.find_one({"event_id": event["_id"], "user_id": {"$in": participant_ids}}, {"_id": 1}):
        return _deny_back(event, "Attendance is already marked for a team member, so the team cannot withdraw.")
    event_registrations.delete_many(team_query)
    for participant_id in participant_ids:
        if participant_id != user["_id"]:
            _safe(lambda pid=participant_id: _notify(
                pid,
                "Team registration withdrawn",
                f"The team registration for {event['title']} was withdrawn by its leader.",
                event,
            ))
    _safe(lambda: log_action(user["_id"], "unregister_event", "events", "events", event["_id"]))
    # Auto-notify next person on waitlist if a seat opened up
    next_waiter = event_waitlist.find_one({"event_id": event["_id"]}, sort=[("created_at", 1)])
    if next_waiter and _seats_used(event["_id"]) < event["capacity"]:
        _safe(lambda w=next_waiter: _notify(
            w["user_id"],
            "Seat available",
            f"A seat opened up for {event['title']}. Register now before it fills.",
            event,
        ))
    flash("Registration withdrawn.")
    return _back(event)


@events_bp.route("/<event_id>/waitlist/join", methods=["POST"])
@roles_required(*REGISTRANTS)
def join_waitlist(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if event["status"] != "approved" or _utcnow() >= _start(event):
        return _deny_back(event, "Waitlist is closed for this event.")
    if event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1}):
        return _deny_back(event, "You are already registered.")
    try:
        event_waitlist.insert_one({
            "event_id": event["_id"],
            "user_id": user["_id"],
            "user_name": user.get("name", ""),
            "created_at": _utcnow(),
        })
    except DuplicateKeyError:
        pass
    organizer_id = event.get("organizer_id")
    if organizer_id and organizer_id != user["_id"]:
        _safe(lambda: _notify(
            organizer_id,
            "New event waitlist request",
            f"{user.get('name') or user.get('email') or 'A student'} joined the waitlist for {event['title']}.",
            event,
        ))
    flash("Added to the waitlist. We'll notify you if a seat opens.")
    return _back(event)


@events_bp.route("/<event_id>/waitlist/leave", methods=["POST"])
@roles_required(*REGISTRANTS)
def leave_waitlist(event_id):
    user = g.current_user
    event = _load_event(event_id)
    event_waitlist.delete_one({"event_id": event["_id"], "user_id": user["_id"]})
    flash("Removed from waitlist.")
    return _back(event)


@events_bp.route("/<event_id>/attendance", methods=["POST"])
@login_required
def mark_attendance(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        return _deny_back(event, "You do not have permission to mark attendance for this event.")
    if event["status"] != "approved":
        return _deny_back(event, "Attendance can only be marked for approved events.")
    _ensure_team_member_registrations(event)
    try:
        target = to_oid(request.form.get("user_id", ""))
    except ValueError:
        return _deny_back(event, "Invalid participant selected.")

    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": target})
    if reg is None:
        return _deny_back(event, "That person is not registered for this event.")
    name = reg.get("user_name") or "Participant"
    if _mark(event, reg, "manual", {"_id": user["_id"], "name": user.get("name", "")}):
        _safe(lambda: log_action(
            user["_id"], "mark_attendance", "events", "events", event["_id"],
            {"user": str(reg["user_id"]), "method": "manual"},
        ))
        flash(f"{name} marked present.")
    else:
        flash(f"{name} is already marked present.")
    return redirect(url_for("events.event_detail", event_id=str(event["_id"])))


@events_bp.route("/<event_id>/my-code.png", methods=["GET"])
@login_required
def my_code_qr(event_id):
    user = g.current_user
    event = _load_event(event_id)
    _ensure_team_member_registrations(event)
    reg = event_registrations.find_one(
        {"event_id": event["_id"], "user_id": user["_id"]},
        {"attendance_code": 1, "participant_scan_token": 1},
    )
    if reg is None:
        abort(404)
    scan_value = reg.get("participant_scan_token") or reg.get("attendance_code")
    if not scan_value:
        abort(404)
    buffer = io.BytesIO()
    qrcode.make(scan_value).save(buffer, format="PNG")
    buffer.seek(0)
    return send_file(buffer, mimetype="image/png")


@events_bp.route("/<event_id>/qr.png", methods=["GET"])
@login_required
def qr_image(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event) or event["status"] != "approved":
        abort(403)
    path = url_for("events.qr_checkin", event_id=str(event["_id"]), token=event["qr_token"])
    buffer = io.BytesIO()
    qrcode.make(_public_url(path)).save(buffer, format="PNG")
    buffer.seek(0)
    return send_file(buffer, mimetype="image/png")


@events_bp.route("/<event_id>/checkin/<token>", methods=["GET"])
@login_required
def qr_checkin(event_id, token):
    user = g.current_user
    event = _load_event(event_id)
    if not secrets.compare_digest(token, event.get("qr_token", "")):
        return _checkin_page(event, "error", "This check-in code is not valid.")
    if event["status"] != "approved":
        return _checkin_page(event, "error", "This event is not open for check-in.")
    if not _checkin_open(event, _utcnow()):
        return _checkin_page(event, "error", "Check-in opens when the event starts and closes when it ends.")

    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    if reg is None:
        return _checkin_page(event, "error", "Register for this event before checking in.")
    return _checkin_page(
        event,
        "error",
        "Attendance is recorded by a volunteer scanning your personal participant QR code.",
    )


@events_bp.route("/<event_id>/certificate", methods=["GET"])
@login_required
def certificate(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not event.get("certificates_enabled", False):
        return _deny_back(event, "This event does not provide certificates.")
    if event["status"] != "approved" or _utcnow() < _end(event):
        return _deny_back(event, "The certificate is available after the event ends.")

    attendance = event_attendance.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    if attendance is None:
        return _deny_back(event, "Certificates are issued only to students whose attendance was verified.")

    registration = event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    team_name = ""
    verified_team_participants = []
    if registration and registration.get("team_id"):
        team_registrations = list(event_registrations.find({
            "event_id": event["_id"],
            "team_id": registration["team_id"],
        }, {"user_id": 1, "user_name": 1}).sort("created_at", 1))
        team_user_ids = [team_reg["user_id"] for team_reg in team_registrations]
        verified_ids = {
            row["user_id"]
            for row in event_attendance.find(
                {"event_id": event["_id"], "user_id": {"$in": team_user_ids}},
                {"user_id": 1},
            )
        }
        team_name = registration.get("team_name", "")
        verified_team_participants = [
            team_reg.get("user_name", "")
            for team_reg in team_registrations
            if team_reg["user_id"] in verified_ids and team_reg.get("user_name")
        ]

    certificate_id, created = _issue_certificate_id(attendance, event)
    if created:
        _safe(lambda: _notify(
            user["_id"],
            "Event certificate ready",
            f"Your individual certificate for {event['title']} has been generated. Certificate ID: {certificate_id}.",
            event,
        ))
    student = users.find_one({"_id": user["_id"]}, {"name": 1, "roll_no": 1}) or {}
    department_name = _names_for([event.get("department_id")]).get(event.get("department_id"), "-")
    verify_url = _public_url(url_for("events.verify_certificate", cert_id=certificate_id))

    pdf = build_certificate_pdf(
        student_name=student.get("name") or user.get("name", "Participant"),
        roll_no=student.get("roll_no", ""),
        event_title=event["title"],
        department=department_name,
        organiser=event.get("organizer_name", "-"),
        venue=event.get("venue_code", "-"),
        event_date=_utc(event["start_at"]).astimezone(IST).strftime("%d-%m-%Y"),
        certificate_id=certificate_id,
        verify_url=verify_url,
        signatory_name=os.getenv("SIGNATORY_NAME", ""),
        signatory_designation=os.getenv("SIGNATORY_DESIGNATION", ""),
        team_name=team_name,
        verified_team_participants=verified_team_participants,
    )
    _safe(lambda: log_action(user["_id"], "download_certificate", "events", "events", event["_id"], {"certificate_id": certificate_id}))
    return send_file(
        pdf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"certificate_{certificate_id}.pdf",
    )


@events_bp.route("/verify/<cert_id>", methods=["GET"])
def verify_certificate(cert_id):
    cid = (cert_id or "").strip().upper()[:40]
    attendance = event_attendance.find_one({"certificate_id": cid}) if cid else None
    valid = False
    details = {}
    if attendance is not None:
        event = events.find_one({"_id": attendance["event_id"]})
        if event is not None and event.get("certificates_enabled") and event.get("status") == "approved":
            valid = True
            details = {
                "name": attendance.get("user_name", ""),
                "event": event["title"],
                "date": _utc(event["start_at"]).astimezone(IST).strftime("%d-%m-%Y"),
            }
    return render_template("modules/verify_certificate.html", valid=valid, cert_id=cid, details=details)


@events_bp.route("/<event_id>/export", methods=["GET"])
@login_required
def export_participants(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        return _deny_back(event, "You do not have permission to export this event.")
    attended = {a["user_id"]: a for a in event_attendance.find({"event_id": event["_id"]})}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Participant", "Email", "Team", "Other members (name, roll no, department)",
        "Seats", "Personal attendance code", "Individual attendance", "Scan method",
    ])
    for reg in event_registrations.find({"event_id": event["_id"]}).sort("created_at", 1):
        mark = attended.get(reg["user_id"])
        writer.writerow([
            reg.get("user_name", ""),
            reg.get("user_email", ""),
            reg.get("team_name", ""),
            _members_text(reg.get("team_members")),
            reg.get("seats", 1),
            reg.get("attendance_code", ""),
            "Yes" if mark else "No",
            mark["method"] if mark else "",
        ])
    response = Response(buffer.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = f"attachment; filename=event_{event['_id']}_participants.csv"
    return response