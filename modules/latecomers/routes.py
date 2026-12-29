import csv
import io
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for, Response
from config import Config
from database import departments, latecomers, users, to_oid
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import CAMPUS_ADMIN, FACULTY_STAFF, HOD, MAINTENANCE, SECURITY, STUDENT, SUPER_ADMIN, roles_required

latecomers_bp = Blueprint("latecomers", __name__, url_prefix="/latecomers")
RECORDERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, SECURITY)
VIEWERS = RECORDERS
CAMPUS_TZ = ZoneInfo(Config.CAMPUS_TIMEZONE)
REPEAT_THRESHOLD = 3
DATE_FORMAT = "%d-%m-%Y"

def _utcnow():
    return datetime.now(timezone.utc)

def _today():
    return datetime.now(CAMPUS_TZ).date()

def _local_start(day):
    return datetime.combine(day, datetime.min.time(), tzinfo=CAMPUS_TZ).astimezone(timezone.utc)

def _to_campus(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(CAMPUS_TZ)

def _parse_day(value):
    if not value:
        return None
    try:
        try:
            return datetime.strptime(value.strip(), "%d-%m-%Y").date()
        except ValueError:
            return datetime.strptime(value.strip(), "%d/%m/%Y").date()
    except ValueError:
        raise ValueError("Date must be in DD-MM-YYYY format.")

def _is_department_scoped(user):
    return user["role"] in (HOD, FACULTY_STAFF)

def _scope(user):
    if _is_department_scoped(user):
        return {"department_id": user["department_id"]} if user.get("department_id") else {"_id": None}
    return {}

def _is_ajax():
    return request.headers.get("X-Requested-With") == "fetch"

def _reply(message, ok=True, **extra):
    if _is_ajax():
        payload = {"ok": ok, "message": message}
        payload.update(extra)
        return jsonify(payload), (200 if ok else 400)
    flash(message)
    return redirect(url_for("latecomers.list_latecomers"))

def _card_state(record):
    card = record.get("id_card") or {}
    if card.get("returned"):
        return "returned"
    if card.get("collected"):
        return "collected"
    return "none"

def _row_payload(record, dept_names, times_late=None):
    arrived = _to_campus(record["arrival_at"])
    return {
        "id": str(record["_id"]),
        "student_id": record["student_id"],
        "student_name": record.get("student_name", ""),
        "department_id": str(record.get("department_id")),
        "department": dept_names.get(record.get("department_id"), "-"),
        "day": arrived.strftime(DATE_FORMAT),
        "time": arrived.strftime("%I:%M %p"),
        "remarks": record.get("remarks", ""),
        "id_card": _card_state(record),
        "times_late": times_late,
        "now_time": datetime.now(CAMPUS_TZ).strftime("%H:%M"),
        "collect_url": url_for("latecomers.collect_id_card", record_id=str(record["_id"])),
        "return_url": url_for("latecomers.return_id_card", record_id=str(record["_id"])),
        "verify_url": url_for("latecomers.verify_record", record_id=str(record["_id"])),
    }

def _day_query(user, args):
    query = _scope(user)
    if not _is_department_scoped(user) and args.get("department_id"):
        query["department_id"] = to_oid(args["department_id"])
    day = _parse_day(args.get("date")) or _today()
    query["arrival_at"] = {
        "$gte": _local_start(day),
        "$lt": _local_start(day + timedelta(days=1)),
    }
    if args.get("id_card") == "pending":
        query.update({"id_card.collected": True, "id_card.returned": False})
    return query, day

def _repeat_rows(user):
    pipeline = [
        {"$match": _scope(user)},
        {"$sort": {"arrival_at": 1}},
        {"$group": {
            "_id": "$student_id",
            "count": {"$sum": 1},
            "student_name": {"$last": "$student_name"},
            "department_id": {"$last": "$department_id"},
        }},
        {"$match": {"count": {"$gte": REPEAT_THRESHOLD}}},
        {"$sort": {"count": -1}},
    ]
    return [
        {
            "student_id": r["_id"],
            "student_name": r.get("student_name", ""),
            "department_id": r.get("department_id"),
            "count": r["count"],
        }
        for r in latecomers.aggregate(pipeline)
    ]

def _build_record(form, user):
    student_id = form.get("student_id", "").strip().upper()
    student_name = form.get("student_name", "").strip()
    if not student_id:
        raise ValueError("Roll number is required.")
    if not student_name:
        raise ValueError("Student name is required.")
    try:
        clock = datetime.strptime(form.get("arrival_time", ""), "%H:%M").time()
    except ValueError:
        raise ValueError("Enter a valid time.")
    if _is_department_scoped(user):
        if not user.get("department_id"):
            raise ValueError("Your account must be assigned to a department to record latecomers.")
        department_id = user["department_id"]
    else:
        raw = form.get("department_id", "")
        if not raw:
            raise ValueError("Choose a department.")
        department_id = to_oid(raw)
        if not departments.find_one({"_id": department_id}, {"_id": 1}):
            raise ValueError("Unknown department.")
    today = _today()
    if latecomers.find_one({
        "student_id": student_id,
        "arrival_at": {"$gte": _local_start(today), "$lt": _local_start(today + timedelta(days=1))},
    }, {"_id": 1}):
        raise ValueError(f"{student_id} is already recorded as late today.")
    arrival_at = datetime.combine(today, clock, tzinfo=CAMPUS_TZ).astimezone(timezone.utc)
    if arrival_at > _utcnow() + timedelta(minutes=5):
        raise ValueError("Arrival time cannot be in the future.")
    collected = form.get("id_card_collected") == "on"
    now = _utcnow()
    return {
        "student_id": student_id,
        "student_name": student_name,
        "department_id": department_id,
        "arrival_at": arrival_at,
        "remarks": form.get("remarks", "").strip(),
        "recorded_by": user["_id"],
        "id_card": {
            "collected": collected,
            "collected_at": now if collected else None,
            "returned": False,
            "returned_at": None,
        },
        "created_at": now,
        "updated_at": now,
    }

def _find_scoped(record_id):
    record = latecomers.find_one({"_id": to_oid(record_id), **_scope(g.current_user)})
    if not record:
        abort(404)
    return record

@latecomers_bp.route("/", methods=["GET"])
@roles_required(*VIEWERS)
def list_latecomers():
    user = g.current_user
    try:
        query, day = _day_query(user, request.args)
    except ValueError as error:
        flash(str(error))
        query, day = _day_query(user, {})
    records = list(latecomers.find(query).sort("arrival_at", 1))
    repeat_rows = _repeat_rows(user)
    department_list = list(departments.find({}).sort("name", 1))
    dept_names = {d["_id"]: d["name"] for d in department_list}
    now_campus = datetime.now(CAMPUS_TZ)

    # Monthly department-wise statistics
    month_start = now_campus.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    dept_pipeline = [
        {"$match": {**_scope(user), "arrival_at": {"$gte": month_start}}},
        {"$group": {"_id": "$department_id", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    dept_stats = [
        {"department": dept_names.get(row["_id"], "-"), "count": row["count"]}
        for row in latecomers.aggregate(dept_pipeline)
    ]
    monthly_total = sum(d["count"] for d in dept_stats)

    return render_template(
        "modules/latecomers.html",
        records=records,
        repeat_rows=repeat_rows,
        repeat_counts={r["student_id"]: r["count"] for r in repeat_rows},
        threshold=REPEAT_THRESHOLD,
        dept_names=dept_names,
        department_list=department_list,
        dept_stats=dept_stats,
        monthly_total=monthly_total,
        month_label=now_campus.strftime("%B %Y"),
        selected_day=day.strftime(DATE_FORMAT),
        today_label=day.strftime("%d-%m-%Y"),
        now_time=now_campus.strftime("%H:%M"),
        can_record=user["role"] in RECORDERS,
        can_verify=user["role"] in (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF),
        show_verify_unavailable=user["role"] == SECURITY,
        is_department_scoped=_is_department_scoped(user),
        my_department_name=dept_names.get(user.get("department_id"), "-"),
        filters=request.args,
        export_url=url_for("latecomers.export_day", **request.args.to_dict()),
    )

@latecomers_bp.route("/", methods=["POST"])
@roles_required(*RECORDERS)
def create_latecomer():
    user = g.current_user
    try:
        record = _build_record(request.form, user)
    except ValueError as error:
        return _reply(str(error), False)
    result = latecomers.insert_one(record)
    log_action(user["_id"], "record_latecomer", "latecomers", "latecomers", result.inserted_id)
    times_late = latecomers.count_documents({"student_id": record["student_id"], **_scope(user)})
    if times_late >= REPEAT_THRESHOLD:
        try:
            stu = users.find_one({"roll_no": record["student_id"], "role": STUDENT, "is_active": True}, {"_id": 1})
            if stu:
                create_notification(
                    stu["_id"],
                    "Repeated late arrival notice",
                    f"You have {times_late} recorded late arrivals. Please report on time.",
                    "latecomers",
                    result.inserted_id,
                    url_for("student_latecomers.my_record"),
                )
            for adm in users.find({
                "is_active": True,
                "$or": [
                    {"role": CAMPUS_ADMIN},
                    {"role": HOD, "department_id": record["department_id"]},
                ],
            }, {"_id": 1}):
                create_notification(
                    adm["_id"],
                    "Repeated latecomer alert",
                    f"{record['student_id']} ({record.get('student_name') or '-'}) has {times_late} late arrivals.",
                    "latecomers",
                    result.inserted_id,
                    url_for("latecomers.list_latecomers"),
                )
        except Exception:
            pass
    dept_names = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}
    return _reply(
        f"{record['student_id']} recorded.",
        record=_row_payload(record, dept_names, times_late),
    )

@latecomers_bp.route("/lookup", methods=["GET"])
@roles_required(*RECORDERS)
def lookup_student():
    roll = request.args.get("roll", "").strip().upper()
    if not roll:
        return jsonify({})
    last = latecomers.find_one(
        {"student_id": roll, **_scope(g.current_user)},
        sort=[("arrival_at", -1)],
    )
    if not last:
        return jsonify({})
    return jsonify({
        "student_name": last.get("student_name", ""),
        "department_id": str(last["department_id"]),
    })

@latecomers_bp.route("/export", methods=["GET"])
@roles_required(*VIEWERS)
def export_day():
    try:
        query, day = _day_query(g.current_user, request.args)
    except ValueError as error:
        abort(400, str(error))
    dept_names = {d["_id"]: d["name"] for d in departments.find({}, {"name": 1})}
    labels = {"returned": "Returned", "collected": "Collected, not returned", "none": "Not collected"}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Roll number", "Name", "Department", "Date", "Time", "Remarks", "ID card"])
    for r in latecomers.find(query).sort("arrival_at", 1):
        arrived = _to_campus(r["arrival_at"])
        writer.writerow([
            r["student_id"],
            r.get("student_name", ""),
            dept_names.get(r["department_id"], "-"),
            arrived.strftime("%d-%m-%Y"),
            arrived.strftime("%I:%M %p"),
            r.get("remarks", ""),
            labels[_card_state(r)],
        ])
    response = Response(buffer.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = f"attachment; filename=latecomers_{day.isoformat()}.csv"
    return response

@latecomers_bp.route("/<record_id>/id-card/collect", methods=["POST"])
@roles_required(*RECORDERS)
def collect_id_card(record_id):
    record = _find_scoped(record_id)
    if _card_state(record) != "none":
        return _reply("ID card is already marked as collected.", False)
    now = _utcnow()
    latecomers.update_one(
        {"_id": record["_id"]},
        {"$set": {"id_card.collected": True, "id_card.collected_at": now, "updated_at": now}},
    )
    log_action(g.current_user["_id"], "collect_id_card", "latecomers", "latecomers", record["_id"])
    return _reply("ID card marked as collected.", id_card="collected")

@latecomers_bp.route("/<record_id>/id-card/return", methods=["POST"])
@roles_required(*RECORDERS)
def return_id_card(record_id):
    record = _find_scoped(record_id)
    state = _card_state(record)
    if state == "none":
        return _reply("No ID card was collected for this record.", False)
    if state == "returned":
        return _reply("ID card is already marked as returned.", False)
    now = _utcnow()
    latecomers.update_one(
        {"_id": record["_id"]},
        {"$set": {"id_card.returned": True, "id_card.returned_at": now, "updated_at": now}},
    )
    log_action(g.current_user["_id"], "return_id_card", "latecomers", "latecomers", record["_id"])
    return _reply("ID card marked as returned.", id_card="returned")


@latecomers_bp.route("/<record_id>/verify", methods=["POST"])
@roles_required(SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF)
def verify_record(record_id):
    record = _find_scoped(record_id)
    now = _utcnow()
    user = g.current_user
    latecomers.update_one(
        {"_id": record["_id"]},
        {"$set": {
            "verified_by": user["_id"],
            "verified_by_name": user.get("name") or user.get("email"),
            "verified_at": now,
            "updated_at": now,
        }},
    )
    log_action(user["_id"], "verify_latecomer", "latecomers", "latecomers", record["_id"])
    flash(f"Latecomer record {record['student_id']} verified.")
    return redirect(url_for("latecomers.list_latecomers"))