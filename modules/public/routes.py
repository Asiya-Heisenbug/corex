from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, render_template

from database import departments, events, to_oid
from services.permission_matrix import PERMISSION_NOTES, PERMISSION_ROLES, PERMISSION_ROWS
from services.permissions import CAMPUS_ADMIN, SUPER_ADMIN, roles_required

public_bp = Blueprint("public", __name__)
IST = ZoneInfo("Asia/Kolkata")
PARTICIPATION_LABELS = {"individual": "Individual", "team": "Team"}


def _utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _fmt(value):
    return _utc(value).astimezone(IST).strftime("%d/%m/%Y %I:%M %p")


def _public_view(event, dept_names):
    participation = event.get("participation", "team" if event.get("team_max", 1) > 1 else "individual")
    return {
        "id": str(event["_id"]),
        "title": event["title"],
        "description": event.get("description", ""),
        "department": dept_names.get(event.get("department_id"), "-"),
        "venue": event.get("venue_code", "-"),
        "start": _fmt(event["start_at"]),
        "end": _fmt(event["end_at"]),
        "participation": PARTICIPATION_LABELS.get(participation, participation),
    }


@public_bp.route("/explore/", methods=["GET"])
def explore():
    now = datetime.now(timezone.utc)
    rows = list(events.find({"status": "approved", "end_at": {"$gt": now}}).sort("start_at", 1).limit(100))
    dept_ids = list({r["department_id"] for r in rows if r.get("department_id")})
    names = {}
    if dept_ids:
        names = {d["_id"]: d["name"] for d in departments.find({"_id": {"$in": dept_ids}}, {"name": 1})}
    return render_template("public/explore.html", ev=None, events=[_public_view(r, names) for r in rows])


@public_bp.route("/explore/<event_id>", methods=["GET"])
def explore_event(event_id):
    try:
        oid = to_oid(event_id)
    except ValueError:
        abort(404)
    event = events.find_one({"_id": oid, "status": "approved"})
    if event is None:
        abort(404)
    names = {}
    if event.get("department_id"):
        dept = departments.find_one({"_id": event["department_id"]}, {"name": 1})
        if dept:
            names[dept["_id"]] = dept["name"]
    return render_template("public/explore.html", ev=_public_view(event, names), events=[])


@public_bp.route("/permissions/", methods=["GET"])
@roles_required(SUPER_ADMIN, CAMPUS_ADMIN)
def permission_matrix():
    return render_template(
        "public/permissions.html",
        roles=PERMISSION_ROLES,
        rows=PERMISSION_ROWS,
        notes=PERMISSION_NOTES,
    )