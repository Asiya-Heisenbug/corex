import csv
import io
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import qrcode
from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, send_file, url_for
from pymongo.errors import DuplicateKeyError
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas as pdf_canvas

from config import Config
from database import classrooms, departments, event_attendance, event_registrations, events, hall_bookings, users, to_oid
from services.audit import log_action
from services.buildings import BUILDINGS
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, STUDENT, SUPER_ADMIN, login_required, roles_required,
)

events_bp = Blueprint("events", __name__, url_prefix="/events")
IST = ZoneInfo("Asia/Kolkata")
CREATORS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR)
APPROVERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD)
MANAGERS = (SUPER_ADMIN, CAMPUS_ADMIN, EVENT_COORDINATOR)
VIEWERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR)
REGISTRANTS = (STUDENT,)
STATUSES = ("pending", "approved", "rejected", "cancelled")
BADGES = {"approved": "status-approved", "pending": "status-pending"}
CHECKIN_EARLY = timedelta(minutes=30)
MAX_TEAM_EXTRA = 19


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
    return _utc(value).astimezone(IST).strftime("%d/%m/%Y %I:%M %p")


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
        start_local = datetime.strptime(f"{day} {start}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
        end_local = datetime.strptime(f"{day} {end}", "%d/%m/%Y %H:%M").replace(tzinfo=IST)
    except ValueError:
        raise ValueError("Use DD/MM/YYYY for the date and a valid time.")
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
    if user["role"] in (SUPER_ADMIN, CAMPUS_ADMIN):
        return True
    return user["role"] == HOD and user.get("department_id") == event.get("department_id")


def _visible_query(user):
    if user["role"] in MANAGERS:
        return {}
    clauses = [{"status": "approved"}, {"organizer_id": user["_id"]}]
    if user["role"] == HOD and user.get("department_id"):
        clauses.append({"department_id": user["department_id"]})
    return {"$or": clauses}


def _members_text(members):
    parts = []
    for m in members or []:
        if isinstance(m, dict):
            parts.append(f"{m.get('name', '')} ({m.get('roll_no', '-')}, {m.get('department', '-')})")
        else:
            parts.append(str(m))
    return ", ".join(parts)


def _view(event, dept_names):
    return {
        "id": str(event["_id"]),
        "title": event["title"],
        "description": event.get("description", ""),
        "department": dept_names.get(event.get("department_id"), "-"),
        "venue": event.get("venue_code", "-"),
        "start": _fmt(event["start_at"]),
        "end": _fmt(event["end_at"]),
        "capacity": event["capacity"],
        "team_min": event.get("team_min", 1),
        "team_max": event.get("team_max", 1),
        "status": event["status"],
        "badge": BADGES.get(event["status"], "status-rejected"),
        "organizer": event.get("organizer_name", "-"),
        "rejection_reason": event.get("rejection_reason", ""),
    }


def _reg_view(reg, attended):
    mark = attended.get(reg["user_id"])
    return {
        "user_id": str(reg["user_id"]),
        "name": reg.get("user_name", ""),
        "email": reg.get("user_email", ""),
        "team": reg.get("team_name") or "-",
        "members": _members_text(reg.get("team_members")) or "-",
        "seats": reg.get("seats", 1),
        "attended": mark is not None,
        "method": mark["method"] if mark else "",
    }


def _notify(recipient_id, title, message, event):
    create_notification(
        recipient_id,
        title,
        message,
        "events",
        event["_id"],
        url_for("events.event_detail", event_id=str(event["_id"])),
    )


def _approvers_for(department_id):
    return list(users.find({
        "is_active": True,
        "$or": [
            {"role": {"$in": [SUPER_ADMIN, CAMPUS_ADMIN]}},
            {"role": HOD, "department_id": department_id},
        ],
    }, {"_id": 1}))


def _back(event):
    return redirect(url_for("events.event_detail", event_id=str(event["_id"])))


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
        name = form.get(f"member_name_{i}", "").strip()[:80]
        roll = form.get(f"member_roll_{i}", "").strip().upper()[:30]
        dept_raw = form.get(f"member_dept_{i}", "").strip()
        if not (name or roll or dept_raw):
            continue
        if not (name and roll and dept_raw):
            raise ValueError(f"Member {i + 1}: enter the name, roll number and department.")
        try:
            dept = departments.find_one({"_id": to_oid(dept_raw)}, {"name": 1})
        except ValueError:
            dept = None
        if dept is None:
            raise ValueError(f"Member {i + 1}: choose a valid department.")
        if roll in seen:
            raise ValueError(f"Roll number {roll} is entered more than once.")
        seen.add(roll)
        members.append({"name": name, "roll_no": roll, "department": dept["name"]})
    return members


def _mark(event, reg, method, marked_by):
    if event_attendance.find_one({"event_id": event["_id"], "user_id": reg["user_id"]}, {"_id": 1}):
        return False
    event_attendance.insert_one({
        "event_id": event["_id"],
        "user_id": reg["user_id"],
        "user_name": reg.get("user_name", ""),
        "method": method,
        "marked_by": marked_by["_id"],
        "marked_at": _utcnow(),
    })
    return True


def _checkin_open(event, now):
    return event["status"] == "approved" and _start(event) - CHECKIN_EARLY <= now <= _end(event)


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

    start_at, end_at = _parse_slot(form)
    if start_at <= _utcnow():
        raise ValueError("The event must start in the future.")

    capacity = _int_field(form, "capacity", 0)
    team_min = _int_field(form, "team_min", 1)
    team_max = _int_field(form, "team_max", 1)
    if capacity < 1:
        raise ValueError("Capacity must be at least 1.")
    if team_min < 1 or team_max < team_min or team_max > capacity or team_max > MAX_TEAM_EXTRA + 1:
        raise ValueError(f"Team size limits are invalid. Use 1 to {MAX_TEAM_EXTRA + 1} people, with min not above max.")

    venue_id = _oid(form.get("venue_id", ""), "Choose a free room.")
    room = classrooms.find_one({"_id": venue_id, "is_bookable": True, "availability_status": "available"})
    if room is None:
        raise ValueError("This room is not available for booking.")
    if room.get("capacity", 0) < capacity:
        raise ValueError(f"{room['room_code']} seats only {room.get('capacity', 0)} people.")
    if _venue_busy(venue_id, start_at, end_at):
        raise ValueError("This room is already booked for that time.")

    data = {
        "title": title,
        "description": form.get("description", "").strip()[:1000],
        "department_id": department_id,
        "start_at": start_at,
        "end_at": end_at,
        "capacity": capacity,
        "team_min": team_min,
        "team_max": team_max,
    }
    return data, room


def _certificate_pdf(name, title, date_text):
    buffer = io.BytesIO()
    width, height = landscape(A4)
    pdf = pdf_canvas.Canvas(buffer, pagesize=(width, height))
    pdf.setLineWidth(3)
    pdf.rect(30, 30, width - 60, height - 60)
    pdf.setFont("Helvetica-Bold", 34)
    pdf.drawCentredString(width / 2, height - 170, "Certificate of Participation")
    pdf.setFont("Helvetica", 16)
    pdf.drawCentredString(width / 2, height - 230, "This certifies that")
    pdf.setFont("Helvetica-Bold", 28)
    pdf.drawCentredString(width / 2, height - 275, name)
    pdf.setFont("Helvetica", 16)
    pdf.drawCentredString(width / 2, height - 315, "has participated in")
    pdf.setFont("Helvetica-Bold", 22)
    pdf.drawCentredString(width / 2, height - 355, title)
    pdf.setFont("Helvetica", 14)
    pdf.drawCentredString(width / 2, height - 395, f"held on {date_text}")
    pdf.setFont("Helvetica", 12)
    pdf.drawCentredString(width / 2, 90, "SDNB Vaishnav College for Women · COREX")
    pdf.showPage()
    pdf.save()
    buffer.seek(0)
    return buffer


@events_bp.route("/", methods=["GET"])
@login_required
def list_events():
    user = g.current_user
    conditions = [_visible_query(user)]
    status = request.args.get("status", "")
    if status in STATUSES:
        conditions.append({"status": status})
    query = {"$and": conditions} if len(conditions) > 1 else conditions[0]
    rows = list(events.find(query).sort("start_at", 1))
    names = _names_for([e.get("department_id") for e in rows])
    can_create = user["role"] in CREATORS
    return render_template(
        "modules/events.html",
        events=[_view(e, names) for e in rows],
        departments=_departments() if can_create else [],
        buildings=BUILDINGS,
        statuses=STATUSES,
        status_filter=status,
        can_create=can_create,
        is_hod=user["role"] == HOD,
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
    result = events.insert_one({
        **data,
        "organizer_id": user["_id"],
        "organizer_name": user.get("name", ""),
        "status": "pending",
        "venue_id": room["_id"],
        "venue_code": room["room_code"],
        "qr_token": secrets.token_urlsafe(16),
        "approved_by": None,
        "approved_at": None,
        "rejection_reason": "",
        "booking_id": None,
        "created_at": now,
        "updated_at": now,
    })
    booking = hall_bookings.insert_one({
        "module": "events",
        "event_id": result.inserted_id,
        "venue_id": room["_id"],
        "venue_code": room["room_code"],
        "start_at": data["start_at"],
        "end_at": data["end_at"],
        "booked_by": user["_id"],
        "booked_by_name": user.get("name", ""),
        "purpose": f"Event: {data['title']}",
        "status": "pending",
        "created_at": now,
    })
    events.update_one({"_id": result.inserted_id}, {"$set": {"booking_id": booking.inserted_id}})

    event = events.find_one({"_id": result.inserted_id})
    for approver in _approvers_for(data["department_id"]):
        _notify(
            approver["_id"],
            "Event awaiting approval",
            f"{data['title']} by {user.get('name', '')} needs your approval.",
            event,
        )
    log_action(user["_id"], "create_event", "events", "events", result.inserted_id)
    flash("Event submitted for approval.")
    return _back(event)


@events_bp.route("/<event_id>", methods=["GET"])
@login_required
def event_detail(event_id):
    user = g.current_user
    event = _load_event(event_id)
    manage = _can_manage(user, event)
    can_view = user["role"] in VIEWERS
    if event["status"] != "approved" and not manage:
        abort(404)

    now = _utcnow()
    oid = event["_id"]
    attended = {a["user_id"]: a for a in event_attendance.find({"event_id": oid})}
    mine_raw = event_registrations.find_one({"event_id": oid, "user_id": user["_id"]})
    seats_used = _seats_used(oid)
    ratings = [
        r["feedback"]["rating"]
        for r in event_registrations.find({"event_id": oid, "feedback.rating": {"$exists": True}}, {"feedback.rating": 1})
    ]
    ended = now >= _end(event)
    attended_me = user["_id"] in attended
    approved = event["status"] == "approved"
    started = now >= _start(event)
    team_max = event.get("team_max", 1)
    team_min = event.get("team_min", 1)
    registering = (
        approved and not started and mine_raw is None
        and user["role"] in REGISTRANTS and seats_used < event["capacity"]
    )
    regs = list(event_registrations.find({"event_id": oid}).sort("created_at", 1)) if can_view else []

    return render_template(
        "modules/event_detail.html",
        ev=_view(event, _names_for([event.get("department_id")])),
        can_approve=_can_approve(user, event) and event["status"] == "pending",
        can_cancel=manage and event["status"] in ("pending", "approved"),
        can_manual=manage and approved,
        can_qr=manage and approved,
        can_export=manage,
        can_view_regs=can_view,
        can_register=registering,
        departments=_departments() if registering else [],
        member_slots=list(range(min(max(team_max - 1, 0), MAX_TEAM_EXTRA))),
        team_min=team_min,
        team_max=team_max,
        team_mode=team_max > 1,
        mine=_reg_view(mine_raw, attended) if mine_raw else None,
        can_withdraw=mine_raw is not None and not started and not attended_me,
        checkin_open=_checkin_open(event, now),
        attended_me=attended_me,
        certificate_ready=attended_me and ended and approved,
        can_feedback=mine_raw is not None and attended_me and ended and not mine_raw.get("feedback"),
        regs=[_reg_view(r, attended) for r in regs],
        seats_used=seats_used,
        seats_left=max(event["capacity"] - seats_used, 0),
        feedback_avg=round(sum(ratings) / len(ratings), 1) if ratings else None,
        feedback_count=len(ratings),
    )


@events_bp.route("/<event_id>/approve", methods=["POST"])
@roles_required(*APPROVERS)
def approve_event(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_approve(user, event):
        abort(403)
    if event["status"] != "pending":
        flash("Only pending events can be approved.")
        return _back(event)

    now = _utcnow()
    events.update_one({"_id": event["_id"]}, {"$set": {
        "status": "approved",
        "approved_by": user["_id"],
        "approved_at": now,
        "updated_at": now,
    }})
    if event.get("booking_id"):
        hall_bookings.update_one({"_id": event["booking_id"]}, {"$set": {"status": "confirmed"}})
    _notify(event["organizer_id"], "Event approved", f"{event['title']} has been approved.", event)
    log_action(user["_id"], "approve_event", "events", "events", event["_id"])
    flash("Event approved.")
    return _back(event)


@events_bp.route("/<event_id>/reject", methods=["POST"])
@roles_required(*APPROVERS)
def reject_event(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_approve(user, event):
        abort(403)
    if event["status"] != "pending":
        flash("Only pending events can be rejected.")
        return _back(event)

    reason = request.form.get("reason", "").strip()[:300]
    now = _utcnow()
    events.update_one({"_id": event["_id"]}, {"$set": {
        "status": "rejected",
        "rejection_reason": reason,
        "updated_at": now,
    }})
    if event.get("booking_id"):
        hall_bookings.update_one(
            {"_id": event["booking_id"]},
            {"$set": {"status": "cancelled", "cancelled_at": now, "cancelled_by": user["_id"]}},
        )
    message = f"{event['title']} was not approved."
    if reason:
        message += f" Reason: {reason}"
    _notify(event["organizer_id"], "Event rejected", message, event)
    log_action(user["_id"], "reject_event", "events", "events", event["_id"], {"reason": reason})
    flash("Event rejected.")
    return _back(event)


@events_bp.route("/<event_id>/cancel", methods=["POST"])
@login_required
def cancel_event(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        abort(403)
    if event["status"] not in ("pending", "approved"):
        flash("This event cannot be cancelled.")
        return _back(event)

    now = _utcnow()
    events.update_one({"_id": event["_id"]}, {"$set": {"status": "cancelled", "updated_at": now}})
    if event.get("booking_id"):
        hall_bookings.update_one(
            {"_id": event["booking_id"]},
            {"$set": {"status": "cancelled", "cancelled_at": now, "cancelled_by": user["_id"]}},
        )
    for reg in event_registrations.find({"event_id": event["_id"]}, {"user_id": 1}):
        _notify(reg["user_id"], "Event cancelled", f"{event['title']} has been cancelled.", event)
    log_action(user["_id"], "cancel_event", "events", "events", event["_id"])
    flash("Event cancelled.")
    return redirect(url_for("events.list_events"))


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
        if _utcnow() >= _start(event):
            raise ValueError("Registration has closed for this event.")
        if event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1}):
            raise ValueError("You are already registered for this event.")

        team_name = ""
        members = []
        if team_max > 1:
            team_name = request.form.get("team_name", "").strip()[:80]
            members = _members_from_form(request.form, team_max)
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

    try:
        event_registrations.insert_one({
            "event_id": event["_id"],
            "user_id": user["_id"],
            "user_name": user.get("name", ""),
            "user_email": user.get("email", ""),
            "team_name": team_name,
            "team_members": members,
            "seats": seats,
            "feedback": None,
            "created_at": _utcnow(),
        })
    except DuplicateKeyError:
        flash("You are already registered for this event.")
        return _back(event)

    _notify(user["_id"], "Registration confirmed", f"You are registered for {event['title']}.", event)
    log_action(user["_id"], "register_event", "events", "events", event["_id"], {"seats": seats})
    flash("You are registered.")
    return _back(event)


@events_bp.route("/<event_id>/unregister", methods=["POST"])
@roles_required(*REGISTRANTS)
def unregister(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if _utcnow() >= _start(event):
        flash("You cannot withdraw after the event has started.")
        return _back(event)
    if event_attendance.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1}):
        flash("Attendance is already marked, so you cannot withdraw.")
        return _back(event)
    event_registrations.delete_one({"event_id": event["_id"], "user_id": user["_id"]})
    log_action(user["_id"], "unregister_event", "events", "events", event["_id"])
    flash("Registration withdrawn.")
    return _back(event)


@events_bp.route("/<event_id>/attendance", methods=["POST"])
@login_required
def mark_attendance(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        abort(403)
    if event["status"] != "approved":
        flash("Attendance can only be marked for approved events.")
        return _back(event)
    try:
        target = to_oid(request.form.get("user_id", ""))
    except ValueError:
        flash("Invalid participant selected.")
        return _back(event)

    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": target})
    if reg is None:
        flash("That person is not registered for this event.")
        return _back(event)
    if _mark(event, reg, "manual", user):
        log_action(user["_id"], "mark_attendance", "events", "events", event["_id"], {"user": str(target)})
        flash(f"{reg.get('user_name', 'Participant')} marked present.")
    else:
        flash("Attendance is already marked.")
    return _back(event)


@events_bp.route("/<event_id>/qr.png", methods=["GET"])
@login_required
def qr_image(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event) or event["status"] != "approved":
        abort(403)
    base = Config.PUBLIC_BASE_URL or request.host_url.rstrip("/")
    path = url_for("events.qr_checkin", event_id=str(event["_id"]), token=event["qr_token"])
    buffer = io.BytesIO()
    qrcode.make(base + path).save(buffer, format="PNG")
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
        return _checkin_page(event, "error", "Check-in opens 30 minutes before the event starts and closes when it ends.")

    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    if reg is None:
        return _checkin_page(event, "error", "Register for this event before checking in.")
    if _mark(event, reg, "qr", user):
        return _checkin_page(event, "ok", "Attendance marked. Thank you!")
    return _checkin_page(event, "already", "Your attendance is already marked.")


@events_bp.route("/<event_id>/feedback", methods=["POST"])
@login_required
def submit_feedback(event_id):
    user = g.current_user
    event = _load_event(event_id)
    try:
        rating = int(request.form.get("rating", "0"))
    except ValueError:
        rating = 0
    if rating < 1 or rating > 5:
        flash("Choose a rating from 1 to 5.")
        return _back(event)
    if _utcnow() < _end(event):
        flash("Feedback opens after the event ends.")
        return _back(event)

    reg = event_registrations.find_one({"event_id": event["_id"], "user_id": user["_id"]})
    attended = event_attendance.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1})
    if reg is None or attended is None:
        flash("Only attendees can leave feedback.")
        return _back(event)
    if reg.get("feedback"):
        flash("You have already sent feedback.")
        return _back(event)

    event_registrations.update_one({"_id": reg["_id"]}, {"$set": {"feedback": {
        "rating": rating,
        "comment": request.form.get("comment", "").strip()[:500],
        "submitted_at": _utcnow(),
    }}})
    flash("Thank you for your feedback.")
    return _back(event)


@events_bp.route("/<event_id>/certificate", methods=["GET"])
@login_required
def certificate(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if event["status"] != "approved" or _utcnow() < _end(event):
        flash("The certificate is available after the event ends.")
        return _back(event)
    if event_attendance.find_one({"event_id": event["_id"], "user_id": user["_id"]}, {"_id": 1}) is None:
        flash("Certificates are issued to attendees only.")
        return _back(event)

    date_text = _utc(event["start_at"]).astimezone(IST).strftime("%d %B %Y")
    pdf = _certificate_pdf(user.get("name") or user.get("email", ""), event["title"], date_text)
    return send_file(
        pdf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"certificate_{event['_id']}.pdf",
    )


@events_bp.route("/<event_id>/export", methods=["GET"])
@login_required
def export_participants(event_id):
    user = g.current_user
    event = _load_event(event_id)
    if not _can_manage(user, event):
        abort(403)
    attended = {a["user_id"]: a for a in event_attendance.find({"event_id": event["_id"]})}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Name", "Email", "Team", "Members (name, roll no, department)", "Seats", "Attended", "Method"])
    for reg in event_registrations.find({"event_id": event["_id"]}).sort("created_at", 1):
        mark = attended.get(reg["user_id"])
        writer.writerow([
            reg.get("user_name", ""),
            reg.get("user_email", ""),
            reg.get("team_name", ""),
            _members_text(reg.get("team_members")),
            reg.get("seats", 1),
            "Yes" if mark else "No",
            mark["method"] if mark else "",
        ])
    response = Response(buffer.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = f"attachment; filename=event_{event['_id']}_participants.csv"
    return response