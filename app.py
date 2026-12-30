from datetime import datetime, time, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import secrets
from flask import Flask, abort, g, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from config import Config
from database import (
    academic_calendar, attendance_records, audit_logs, campuses, complaints,
    campus_posts, departments, event_attendance, event_registrations, event_volunteers, events,
    faculty_attendance, faculty_leaves,
    gate_passes, hall_bookings, latecomers, leave_requests, notifications, users,
)
from services.navigation import menu_for
from services.notifications import unread_count
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, MAINTENANCE, SECURITY, STUDENT, SUPER_ADMIN,
    get_current_user, login_required,
)
from modules.auth.routes import auth_bp
from modules.classrooms.routes import classrooms_bp
from modules.events.routes import events_bp
from modules.gate_pass.routes import gate_bp
from modules.latecomers.routes import latecomers_bp
from modules.notifications.routes import notifications_bp
from modules.public.routes import public_bp
from modules.student_latecomers.routes import self_latecomer_bp
from modules.users.routes import users_bp
from modules.complaints.routes import complaints_bp
from modules.hall_booking.routes import hall_booking_bp
from modules.campus_connect import services as campus_connect_services
from modules.campus_connect.routes import campus_connect_bp
from modules.faculty_attendance.routes import faculty_attendance_bp
from modules.faculty_leave.routes import faculty_leave_bp, compute_leave_balances
from modules.profile.routes import profile_bp
from modules.calendar.routes import calendar_bp
from modules.reports.routes import reports_bp
from modules.leave.routes import leave_bp
from modules.attendance.routes import attendance_bp

IST = ZoneInfo(Config.CAMPUS_TIMEZONE)
LATECOMER_EP = "latecomers.list_latecomers"
CLASSROOM_EP = "classrooms.list_classrooms"
RECORDER_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, SECURITY)
STAFF_STAT_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR, SECURITY, MAINTENANCE)


def _to_campus(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST)


def _day_bounds(day):
    start = datetime.combine(day, time.min, tzinfo=IST).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=IST).astimezone(timezone.utc)
    return start, end


def _coming_soon(title):
    @login_required
    def view():
        return render_template("coming_soon.html", title=title)
    return view


def _csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _csrf_request_is_valid():
    expected = session.get("csrf_token")
    supplied = (
        request.form.get("csrf_token")
        or request.headers.get("X-CSRFToken")
        or request.headers.get("X-CSRF-Token")
    )
    if supplied is not None:
        return bool(expected) and secrets.compare_digest(expected, supplied)

    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source:
        return False
    try:
        parsed = urlsplit(source)
    except ValueError:
        return False
    return (
        parsed.scheme == request.scheme
        and parsed.netloc.casefold() == request.host.casefold()
    )


def _dashboard_context(user, endpoints):
    now = datetime.now(timezone.utc)
    today = datetime.now(IST).date()
    day_start, day_end = _day_bounds(today)
    role = user.get("role", STUDENT)
    stats = []

    my_event_ids = [r["event_id"] for r in event_registrations.find({"user_id": user["_id"]}, {"event_id": 1})]
    my_upcoming = (
        events.count_documents({"_id": {"$in": my_event_ids}, "status": "approved", "end_at": {"$gt": now}})
        if my_event_ids else 0
    )

    if role == STUDENT:
        stats.append({"label": "My upcoming events", "value": my_upcoming})
        stats.append({"label": "Events attended", "value": event_attendance.count_documents({"user_id": user["_id"]})})
        stats.append({"label": "Unread updates", "value": notifications.count_documents({"recipient_id": user["_id"], "is_read": False})})
        if "gate.gate_passes_page" in endpoints:
            stats.append({"label": "My gate passes", "value": gate_passes.count_documents({"student_id": user["_id"]})})
        role_meta = {
            "headline": "Your campus hub, organized.",
            "subtitle": "View upcoming events, announcements, attendance, and campus updates.",
            "primary_cta": {"label": "Explore events", "url": url_for("events.list_events")},
            "secondary_cta": {"label": "My certificates", "url": url_for("events.my_certificates")},
        }

    elif role == EVENT_COORDINATOR:
        my_created_ids = [e["_id"] for e in events.find({"organizer_id": user["_id"]}, {"_id": 1})]
        stats.append({"label": "Approved events", "value": events.count_documents({"organizer_id": user["_id"], "status": "approved"})})
        stats.append({"label": "Pending approvals", "value": events.count_documents({"organizer_id": user["_id"], "status": "pending"})})
        reg_count = event_registrations.count_documents({"event_id": {"$in": my_created_ids}}) if my_created_ids else 0
        vol_count = event_volunteers.count_documents({"event_id": {"$in": my_created_ids}}) if my_created_ids else 0
        stats.append({"label": "Registrations", "value": reg_count})
        stats.append({"label": "Volunteers", "value": vol_count})
        role_meta = {
            "headline": "Event creation & live coordination.",
            "subtitle": "Create events, manage registrations, volunteers, and attendance.",
            "primary_cta": {"label": "Manage events", "url": url_for("events.list_events")},
            "secondary_cta": {"label": "Book a hall", "url": url_for("hall_booking.index")},
        }

    elif role in (FACULTY_STAFF, HOD):
        scope = {"department_id": user["department_id"]} if user.get("department_id") else {"_id": None}
        today_str = today.strftime("%Y-%m-%d")
        today_att = faculty_attendance.find_one({"user_id": user["_id"], "date_str": today_str})
        pending_gp = list(gate_passes.find({"status": {"$regex": "^PENDING"}}).sort("created_at", -1).limit(5))
        stu_map = {u["_id"]: (u.get("name") or u.get("email")) for u in users.find({"_id": {"$in": [g["student_id"] for g in pending_gp if g.get("student_id")]}}, {"name": 1, "email": 1})} if pending_gp else {}
        leave_bal = compute_leave_balances(user["_id"]) if role == FACULTY_STAFF else []
        handovers = faculty_leaves.count_documents({"substitute_id": user["_id"], "substitute_status": "pending", "status": {"$in": ["pending_hod", "pending_admin", "approved"]}})
        pending_leaves_hod = faculty_leaves.count_documents({
            **scope,
            "status": {"$in": ["pending_hod", "pending_admin"]},
            "user_id": {"$ne": user["_id"]},
        }) if role == HOD else 0
        pending_student_leaves_hod = leave_requests.count_documents({
            **scope,
            "applicant_role": STUDENT,
            "status": "pending",
        }) if role == HOD else 0
        recent_cc = list(campus_posts.find({"status": "published"}).sort([("pinned", -1), ("created_at", -1)]).limit(4))

        stats.append({
            "label": "Today's attendance",
            "value": (today_att["status"].replace("_", " ").title() if today_att else "Not Checked In"),
        })
        stats.append({"label": "Pending gate passes", "value": gate_passes.count_documents({"status": {"$regex": "^PENDING"}})})
        if role == FACULTY_STAFF:
            stats.append({"label": "Casual leave left", "value": next((b["remaining"] for b in leave_bal if b["code"] == "CL"), 12)})
        else:
            stats.append({"label": "Pending student leave requests", "value": pending_student_leaves_hod})
            stats.append({"label": "Pending faculty leave requests", "value": pending_leaves_hod})
        stats.append({
            "label": "Room bookings today",
            "value": hall_bookings.count_documents({"status": {"$ne": "cancelled"}, "start_at": {"$gte": day_start, "$lt": day_end}}),
        })
        role_meta = {
            "headline": "Faculty operations & daily command center.",
            "subtitle": "Check in, manage class attendance, review requests, and stay synced.",
            "primary_cta": {"label": "Faculty attendance", "url": url_for("faculty_attendance.index")},
            "secondary_cta": {
                "label": "Leave Management Centre" if role == HOD else "My Faculty Leave",
                "url": url_for("faculty_leave.index"),
            },
        }
        faculty_hub = {
            "today_str": today_str,
            "checked_in": bool(today_att and today_att.get("check_in_at")),
            "checked_out": bool(today_att and today_att.get("check_out_at")),
            "att_status": today_att["status"].replace("_", " ").title() if today_att else "Not Marked",
            "in_time": _to_campus(today_att["check_in_at"]).strftime("%I:%M %p") if today_att and today_att.get("check_in_at") else "",
            "balances": leave_bal[:4],
            "is_hod": role == HOD,
            "handovers": handovers,
            "pending_leaves_hod": pending_leaves_hod,
            "pending_student_leaves_hod": pending_student_leaves_hod,
            "pending_gate_passes": [
                {
                    "id": str(gp["_id"]),
                    "code": gp.get("pass_code", "GP"),
                    "student": stu_map.get(gp.get("student_id"), "Student"),
                    "reason": gp.get("reason", "Pass request"),
                    "status": gp.get("status", "PENDING"),
                }
                for gp in pending_gp
            ],
            "recent_posts": [
                {
                    "id": str(p["_id"]),
                    "title": p.get("title") or p.get("category", "Campus Update"),
                    "category": p.get("category", "General"),
                    "author": p.get("author_name", "Campus Connect"),
                }
                for p in recent_cc
            ],
        }

    elif role == CAMPUS_ADMIN:
        stats.append({"label": "Pending events", "value": events.count_documents({"status": "pending"})})
        stats.append({"label": "Open complaints", "value": complaints.count_documents({"status": {"$nin": ["resolved", "closed", "withdrawn", "rejected"]}})})
        stats.append({"label": "Latecomers today", "value": latecomers.count_documents({"arrival_at": {"$gte": day_start, "$lt": day_end}})})
        stats.append({
            "label": "Room bookings today",
            "value": hall_bookings.count_documents({"status": {"$ne": "cancelled"}, "start_at": {"$gte": day_start, "$lt": day_end}}),
        })
        role_meta = {
            "headline": "Campus operations & approvals.",
            "subtitle": "Oversee campus operations, approvals, and live operational reports.",
            "primary_cta": {"label": "Gate passes", "url": url_for("gate.gate_passes_page")},
            "secondary_cta": {"label": "Complaints", "url": url_for("complaints.list_complaints")},
        }

    elif role == SUPER_ADMIN:
        stats.append({"label": "Active users", "value": users.count_documents({"is_active": True})})
        stats.append({"label": "Pending events", "value": events.count_documents({"status": "pending"})})
        stats.append({"label": "Open complaints", "value": complaints.count_documents({"status": {"$nin": ["resolved", "closed", "withdrawn", "rejected"]}})})
        stats.append({
            "label": "Room bookings today",
            "value": hall_bookings.count_documents({"status": {"$ne": "cancelled"}, "start_at": {"$gte": day_start, "$lt": day_end}}),
        })
        role_meta = {
            "headline": "Platform control & governance.",
            "subtitle": "Manage the entire platform, role permissions, users, and configurations.",
            "primary_cta": {"label": "User management", "url": url_for("users.list_users")},
            "secondary_cta": {"label": "Permissions", "url": url_for("public.permission_matrix")},
        }

    else:
        if LATECOMER_EP in endpoints and role in RECORDER_ROLES:
            stats.append({"label": "Latecomers today", "value": latecomers.count_documents({"arrival_at": {"$gte": day_start, "$lt": day_end}})})
        if "complaints.list_complaints" in endpoints:
            stats.append({"label": "Open complaints", "value": complaints.count_documents({"status": {"$nin": ["resolved", "closed", "withdrawn", "rejected"]}})})
        stats.append({"label": "Upcoming events", "value": events.count_documents({"status": "approved", "end_at": {"$gt": now}})})
        primary_url = url_for("gate.scan") if role == SECURITY else (url_for("complaints.list_complaints") if "complaints.list_complaints" in endpoints else url_for("notifications.list_notifications"))
        primary_lbl = "Open gate scan" if role == SECURITY else ("Open complaints" if "complaints.list_complaints" in endpoints else "Notifications")
        role_meta = {
            "headline": "Your operational workspace.",
            "subtitle": "Access only the tools and queues assigned to your role.",
            "primary_cta": {"label": primary_lbl, "url": primary_url},
            "secondary_cta": {"label": "Notifications", "url": url_for("notifications.list_notifications")},
        }

    upcoming = []
    for e in events.find({"status": "approved", "end_at": {"$gt": now}}).sort("start_at", 1).limit(4):
        local = _to_campus(e["start_at"])
        upcoming.append({
            "title": e["title"],
            "day": local.strftime("%d"),
            "month": local.strftime("%b").upper(),
            "where": f"{e.get('venue_code', '-')} · {local.strftime('%I:%M %p')}",
            "url": url_for("events.event_detail", event_id=str(e["_id"])),
        })

    activity = [
        {
            "text": a["action"].replace("_", " ").capitalize(),
            "time": _to_campus(a["created_at"]).strftime("%d-%m-%Y, %I:%M %p"),
        }
        for a in audit_logs.find({"actor_id": user["_id"]}).sort("created_at", -1).limit(5)
    ]

    student_panel = None
    if role == STUDENT:
        campus_settings = campus_connect_services.get_settings()
        campus_perms = campus_connect_services.user_permissions(user, campus_settings)
        campus_connect_highlights = []
        if campus_perms.get("view_feed"):
            campus_post_query = {
                "status": "published",
                "is_deleted": {"$ne": True},
            }
            if campus_settings.get("archive_expired_announcements", True):
                campus_post_query["$or"] = [
                    {"expires_at": None},
                    {"expires_at": {"$exists": False}},
                    {"expires_at": {"$gt": now}},
                ]
            campus_candidates = list(
                campus_posts.find(campus_post_query)
                .sort([("pinned", -1), ("published_at", -1)])
                .limit(300)
            )
            visible_campus_posts = [
                post for post in campus_candidates
                if campus_connect_services.user_can_view_post(user, post)
            ]
            campus_connect_highlights = [
                {
                    "id": str(post["_id"]),
                    "title": post.get("title") or post.get("category", "Campus Update"),
                    "author": post.get("author_name", "Campus"),
                    "category": post.get("category", "General"),
                    "url": url_for("campus_connect.index", post=str(post["_id"])),
                }
                for post in visible_campus_posts[:4]
            ]

        reg_docs = list(event_registrations.find({"user_id": user["_id"]}).sort("created_at", -1).limit(8))
        reg_event_ids = [r["event_id"] for r in reg_docs]
        reg_events_map = {
            e["_id"]: e
            for e in events.find({"_id": {"$in": reg_event_ids}, "status": "approved"})
        } if reg_event_ids else {}
        att_docs = list(event_attendance.find({"user_id": user["_id"]}).sort("marked_at", -1).limit(8))
        att_event_ids = [a["event_id"] for a in att_docs]
        att_events_map = {e["_id"]: e for e in events.find({"_id": {"$in": att_event_ids}})} if att_event_ids else {}
        attended_event_ids = {
            record["event_id"]
            for record in event_attendance.find({"user_id": user["_id"]}, {"event_id": 1})
        }
        registered_ids = {
            record["event_id"]
            for record in event_registrations.find({"user_id": user["_id"]}, {"event_id": 1})
        }
        volunteered_ids = {
            record["event_id"]
            for record in event_volunteers.find(
                {"user_id": user["_id"], "status": "accepted"},
                {"event_id": 1},
            )
        }

        registered_list = []
        for r in reg_docs:
            ev = reg_events_map.get(r["event_id"])
            if not ev:
                continue
            registered_list.append({
                "title": ev["title"],
                "when": _to_campus(ev["start_at"]).strftime("%d-%m-%Y · %I:%M %p"),
                "venue": ev.get("venue_code", "-"),
                "status": "Volunteered" if ev["_id"] in volunteered_ids else "Registered",
                "url": url_for("events.event_detail", event_id=str(ev["_id"])),
            })

        history_list = []
        history_event_ids = set()
        for a in att_docs:
            ev = att_events_map.get(a["event_id"])
            if not ev:
                continue
            event_ended = _to_campus(ev["end_at"]) <= _to_campus(now)
            history_list.append({
                "title": ev["title"],
                "when": _to_campus(ev["start_at"]).strftime("%d-%m-%Y"),
                "cert_ready": bool(ev.get("certificates_enabled") and event_ended),
                "status": (
                    "Certificate"
                    if ev.get("certificates_enabled") and event_ended
                    else "Attended"
                ),
                "url": url_for("events.event_detail", event_id=str(ev["_id"])),
            })
            history_event_ids.add(ev["_id"])

        finished_registered_events = events.find({
            "_id": {"$in": list(registered_ids)},
            "status": "approved",
            "end_at": {"$lte": now},
        }).sort("end_at", -1).limit(8)
        for ev in finished_registered_events:
            if ev["_id"] in history_event_ids:
                continue
            attended = ev["_id"] in attended_event_ids
            history_list.append({
                "title": ev["title"],
                "when": _to_campus(ev["start_at"]).strftime("%d-%m-%Y"),
                "cert_ready": bool(attended and ev.get("certificates_enabled")),
                "status": (
                    "Certificate" if attended and ev.get("certificates_enabled")
                    else "Attended" if attended
                    else "Registered"
                ),
                "url": url_for("events.event_detail", event_id=str(ev["_id"])),
            })
            history_event_ids.add(ev["_id"])

        available_events = [
            {
                "title": event["title"],
                "day": _to_campus(event["start_at"]).strftime("%d"),
                "month": _to_campus(event["start_at"]).strftime("%b").upper(),
                "where": f"{event.get('venue_code', '-')} · {_to_campus(event['start_at']).strftime('%I:%M %p')}",
                "status": (
                    "Volunteered" if event["_id"] in volunteered_ids
                    else "Registered" if event["_id"] in registered_ids
                    else "Approved"
                ),
                "url": url_for("events.event_detail", event_id=str(event["_id"])),
            }
            for event in events.find({
                "status": "approved",
                "end_at": {"$gt": now},
            }).sort("start_at", 1)
        ]

        deadlines = [
            {
                "title": d["title"],
                "when": _to_campus(d["start_at"]).strftime("%d-%m-%Y"),
                "category": d.get("category", "deadline").title(),
            }
            for d in academic_calendar.find({"start_at": {"$gte": now}}).sort("start_at", 1).limit(5)
        ]

        student_panel = {
            "registered": registered_list,
            "history": history_list,
            "available_events": available_events,
            "deadlines": deadlines,
            "campus_connect_enabled": campus_perms.get("view_feed", False),
            "campus_connect_highlights": campus_connect_highlights,
        }

    admin_panel = None
    if role in (CAMPUS_ADMIN, SUPER_ADMIN):
        pending_leaves = leave_requests.count_documents({"status": "pending", "applicant_role": STUDENT})
        pending_events_list = [
            {
                "title": e["title"],
                "organizer": e.get("organizer_name", "-"),
                "when": _to_campus(e["start_at"]).strftime("%d-%m-%Y · %I:%M %p"),
                "url": url_for("events.event_detail", event_id=str(e["_id"])),
            }
            for e in events.find({"status": "pending"}).sort("start_at", 1).limit(5)
        ]
        recent_audit = [
            {
                "action": a.get("action", "").replace("_", " ").capitalize(),
                "module": a.get("module", "system"),
                "when": _to_campus(a["created_at"]).strftime("%d-%m-%Y, %I:%M %p"),
            }
            for a in audit_logs.find({}).sort("created_at", -1).limit(6)
        ]
        admin_panel = {
            "is_super": role == SUPER_ADMIN,
            "pending_leaves": pending_leaves,
            "pending_events": pending_events_list,
            "recent_audit": recent_audit,
            "total_students": users.count_documents({"role": STUDENT, "is_active": True}),
            "total_faculty": users.count_documents({"role": {"$in": [FACULTY_STAFF, HOD]}, "is_active": True}),
            "total_depts": departments.count_documents({}),
            "total_campuses": max(campuses.count_documents({}), 1),
        }

    return {
        "stats": stats,
        "upcoming": upcoming,
        "activity": activity,
        "role_meta": role_meta,
        "faculty_hub": locals().get("faculty_hub"),
        "student_panel": student_panel,
        "admin_panel": admin_panel,
    }


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    @app.before_request
    def protect_state_changes():
        if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
            return None
        if not _csrf_request_is_valid():
            abort(400, description="CSRF validation failed.")

    @app.before_request
    def guard_student_latecomer_pages():
        endpoint = request.endpoint or ""
        if not endpoint.startswith("latecomers."):
            return None
        user = get_current_user()
        if user is None or user["role"] != STUDENT:
            return None
        if request.method == "GET":
            return redirect(url_for("student_latecomers.my_record"))
        abort(403)

    @app.after_request
    def no_cache(response):
        if not request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.context_processor
    def inject_navigation():
        user = getattr(g, "current_user", None)
        if not user:
            return {"nav_items": [], "unread_count": 0, "csrf_token": _csrf_token}
        return {
            "nav_items": menu_for(user["role"]),
            "unread_count": unread_count(user["_id"]),
            "csrf_token": _csrf_token,
        }

    @app.template_filter("local_date")
    def local_date(value):
        return _to_campus(value).strftime("%d-%m-%Y") if value else ""

    @app.template_filter("local_time")
    def local_time(value):
        return _to_campus(value).strftime("%I:%M %p") if value else ""

    @app.template_filter("display_date")
    def display_date(value):
        if not value:
            return ""
        if isinstance(value, str):
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y", "%d %b %Y"):
                try:
                    return datetime.strptime(value, fmt).strftime("%d-%m-%Y")
                except ValueError:
                    continue
            return value
        if getattr(value, "tzinfo", None) is None:
            value = value.replace(tzinfo=timezone.utc)
        return _to_campus(value).strftime("%d-%m-%Y")

    @app.route("/")
    def index():
        return render_template(
            "landing.html",
            logged_in=get_current_user() is not None,
        )

    @app.route("/dashboard/")
    @login_required
    def dashboard():
        user = g.current_user
        modules = [m for m in menu_for(user["role"]) if m["endpoint"] != "dashboard"]
        endpoints = {m["endpoint"] for m in modules}
        context = _dashboard_context(user, endpoints)
        return render_template("dashboard.html", modules=modules, user=user, **context)

    app.register_blueprint(auth_bp)
    app.register_blueprint(latecomers_bp)
    app.register_blueprint(classrooms_bp)
    app.register_blueprint(users_bp)
    app.register_blueprint(events_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(public_bp)
    app.register_blueprint(self_latecomer_bp)
    app.register_blueprint(gate_bp)
    app.register_blueprint(complaints_bp)
    app.register_blueprint(hall_booking_bp)
    app.register_blueprint(campus_connect_bp)
    app.register_blueprint(faculty_attendance_bp)
    app.register_blueprint(faculty_leave_bp)
    app.register_blueprint(profile_bp)
    app.register_blueprint(calendar_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(leave_bp)
    app.register_blueprint(attendance_bp)

    @app.route("/go/latecomers")
    @login_required
    def latecomers_redirect():
        return redirect(url_for("latecomers.list_latecomers"))

    @app.route("/go/classrooms")
    @login_required
    def classrooms_redirect():
        return redirect(url_for("classrooms.list_classrooms"))

    @app.route("/favicon.ico")
    def favicon():
        return send_from_directory(
            app.static_folder, "favicon.svg", mimetype="image/svg+xml"
        )

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)