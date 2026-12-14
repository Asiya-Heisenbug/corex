from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import secrets
from flask import Flask, abort, g, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from config import Config
from database import audit_logs, events, event_registrations, hall_bookings, latecomers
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


def _dashboard_context(user, endpoints):
    now = datetime.now(timezone.utc)
    today = datetime.now(IST).date()
    day_start, day_end = _day_bounds(today)
    stats = []

    if LATECOMER_EP in endpoints and user["role"] in RECORDER_ROLES:
        scope = {"department_id": user["department_id"]} if user["role"] == HOD and user.get("department_id") else {}
        stats.append({
            "label": "Latecomers today",
            "value": latecomers.count_documents({**scope, "arrival_at": {"$gte": day_start, "$lt": day_end}}),
            "icon": "users-round",
        })

    if CLASSROOM_EP in endpoints and user["role"] in STAFF_STAT_ROLES:
        stats.append({
            "label": "Room bookings today",
            "value": hall_bookings.count_documents({
                "status": {"$ne": "cancelled"},
                "start_at": {"$gte": day_start, "$lt": day_end},
            }),
            "icon": "calendar-check",
        })

    my_event_ids = [r["event_id"] for r in event_registrations.find({"user_id": user["_id"]}, {"event_id": 1})]
    my_upcoming = 0
    if my_event_ids:
        my_upcoming = events.count_documents({
            "_id": {"$in": my_event_ids},
            "status": "approved",
            "end_at": {"$gt": now},
        })
    stats.append({"label": "My upcoming events", "value": my_upcoming, "icon": "badge-star"})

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
            "time": _to_campus(a["created_at"]).strftime("%d %b, %I:%M %p"),
        }
        for a in audit_logs.find({"actor_id": user["_id"]}).sort("created_at", -1).limit(5)
    ]

    return {"stats": stats, "upcoming": upcoming, "activity": activity}


def _public_calendar():
    now = datetime.now(timezone.utc)
    rows = (
        events.find({"status": "approved", "end_at": {"$gt": now}}, {"title": 1, "start_at": 1, "venue_code": 1})
        .sort("start_at", 1)
        .limit(6)
    )
    return [
        {
            "title": e["title"],
            "date": _to_campus(e["start_at"]).strftime("%d %b %Y"),
            "time": _to_campus(e["start_at"]).strftime("%I:%M %p"),
            "venue": e.get("venue_code", "-"),
        }
        for e in rows
    ]


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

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
        return _to_campus(value).strftime("%d %b %Y") if value else ""

    @app.template_filter("local_time")
    def local_time(value):
        return _to_campus(value).strftime("%I:%M %p") if value else ""

    @app.route("/")
    def index():
        return render_template(
            "landing.html",
            calendar=_public_calendar(),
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

    @app.route("/go/latecomers")
    @login_required
    def latecomers_redirect():
        return redirect(url_for("latecomers.list_latecomers"))

    @app.route("/go/classrooms")
    @login_required
    def classrooms_redirect():
        return redirect(url_for("classrooms.list_classrooms"))

    app.add_url_rule("/hall-booking/", endpoint="hall_booking", view_func=_coming_soon("Hall Booking"))
    app.add_url_rule("/complaints/", endpoint="complaints", view_func=_coming_soon("Complaints"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)