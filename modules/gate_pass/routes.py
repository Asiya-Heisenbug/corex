import csv
import io
import json
import threading
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import Blueprint, current_app, flash, g, jsonify, make_response, redirect, render_template, request, url_for
from werkzeug.exceptions import BadRequest

from services.permissions import (
    CAMPUS_ADMIN,
    FACULTY_STAFF,
    HOD,
    SECURITY,
    STUDENT,
    SUPER_ADMIN,
    roles_required,
)
from database import departments, serialize

from . import services
from . import admin_services

gate_bp = Blueprint("gate", __name__, url_prefix="/gate-pass")
WORKSPACE_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT)
SECURITY_ROLES = (SECURITY, SUPER_ADMIN, CAMPUS_ADMIN)
SCAN_ROLES = (SECURITY,)
ADMIN_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN)
ADMIN_WORKSPACE_ROLES = (*ADMIN_ROLES, HOD, FACULTY_STAFF)
_GEOCODER_LOCK = threading.Lock()
_GEOCODER_CACHE = {}
_GEOCODER_LAST_REQUEST = 0.0


def _payload():
    if request.is_json:
        data = request.get_json()
        if not isinstance(data, dict):
            raise BadRequest("Expected a JSON object.")
        return data
    return request.form.to_dict()


def _json_error(error):
    return jsonify({
        "success": False,
        "error": {"code": error.code, "message": error.message},
    }), error.status


def _admin_json(callback):
    try:
        result = callback()
    except services.GatePassError as error:
        return _json_error(error)
    return jsonify({"success": True, "data": serialize(result)})


def _admin_permission_response(user, capability):
    try:
        admin_services.require_permission(user, capability)
    except services.GatePassError as error:
        return _json_error(error)
    return None


def _as_bool(value):
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _search_openstreetmap(query):
    global _GEOCODER_LAST_REQUEST
    cache_key = query.casefold()
    now = monotonic()
    with _GEOCODER_LOCK:
        cached = _GEOCODER_CACHE.get(cache_key)
        if cached and now - cached[0] < 600:
            return cached[1], 200
        if now - _GEOCODER_LAST_REQUEST < 1:
            return None, 429
        _GEOCODER_LAST_REQUEST = now

    url = "https://nominatim.openstreetmap.org/search?" + urlencode({
        "format": "jsonv2",
        "limit": 5,
        "q": query,
    })
    upstream_request = Request(
        url,
        headers={"User-Agent": "COREX Gate Pass/1.0 (https://github.com/Asiya-Heisenbug/corex)"},
    )
    try:
        with urlopen(upstream_request, timeout=8) as response:
            places = json.loads(response.read().decode("utf-8"))
    except HTTPError:
        return None, 502
    except (URLError, TimeoutError):
        return None, 502
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, 502

    if not isinstance(places, list):
        return None, 502
    results = []
    for place in places:
        try:
            latitude = float(place["lat"])
            longitude = float(place["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            continue
        results.append({
            "name": str(place.get("display_name") or "")[:300],
            "lat": latitude,
            "lng": longitude,
        })
    with _GEOCODER_LOCK:
        _GEOCODER_CACHE[cache_key] = (monotonic(), results)
        if len(_GEOCODER_CACHE) > 100:
            _GEOCODER_CACHE.pop(next(iter(_GEOCODER_CACHE)))
    return results, 200


@gate_bp.route("/", methods=["GET", "POST"])
@roles_required(*WORKSPACE_ROLES)
def gate_passes_page():
    if admin_services._role(g.current_user) in ADMIN_ROLES:
        denied = _admin_permission_response(g.current_user, "view_passes")
        if denied:
            return denied
    if request.method == "POST":
        try:
            services.create_pass(g.current_user, request.form)
            flash("Gate-pass request submitted.")
        except services.GatePassError as error:
            flash(error.message, "error")
            if error.code == "active_pass_exists" and error.pass_id:
                return redirect(url_for("gate.pass_detail", pass_id=error.pass_id))
        return redirect(url_for("gate.gate_passes_page"))

    filters = request.args.to_dict()
    student_view = "dashboard"
    qr_pass = None
    qr_token_value = None
    pending_pass = None
    if g.current_user.get("role") == STUDENT:
        requested_view = request.args.get("view", "dashboard")
        student_view = requested_view if requested_view in {
            "dashboard", "pending", "approved", "all", "qr",
        } else "dashboard"
        if student_view == "pending":
            filters = {"view": student_view, "status": "PENDING"}
        elif student_view == "approved":
            filters = {"view": student_view, "status": "ACTIVE,COMPLETED"}
        elif student_view == "all":
            filters = {"view": student_view}
        elif student_view == "qr":
            filters = {
                "view": student_view,
                "status": "ACTIVE",
                "limit": "200",
                "sort_by": "departure",
                "sort_order": "desc",
            }
        else:
            filters = {"view": student_view}
    page_data = services.list_passes(g.current_user, filters)
    if student_view in {"dashboard", "qr"} and g.current_user.get("role") == STUDENT:
        qr_pass = next(
            (
                pass_record for pass_record in page_data["items"]
                if pass_record["status"] in {"APPROVED", "OUT"}
            ),
            None,
        )
        if student_view == "qr":
            qr_kind = None
            if qr_pass and qr_pass["status"] == "APPROVED" and qr_pass["token_validity"] == "Valid":
                qr_kind = "exit"
            elif qr_pass and qr_pass["status"] == "OUT" and qr_pass["token_validity"] == "Exit recorded":
                qr_kind = "return"
            if qr_kind:
                qr_document = services.get_visible_document(qr_pass["id"], g.current_user)
                qr_token_value = services.qr_token(qr_document, qr_kind)
        if student_view in {"dashboard", "qr"} and qr_pass is None:
            pending_page = services.list_passes(
                g.current_user,
                {"status": "PENDING", "limit": "1"},
            )
            pending_pass = next(iter(pending_page["items"]), None)
    page_data["previous_url"] = None
    page_data["next_url"] = None
    if page_data["offset"] > 0:
        previous_args = {**filters, "limit": page_data["limit"], "offset": max(0, page_data["offset"] - page_data["limit"])}
        page_data["previous_url"] = url_for("gate.gate_passes_page", **previous_args)
    if page_data["offset"] + len(page_data["items"]) < page_data["total"]:
        next_args = {**filters, "limit": page_data["limit"], "offset": page_data["offset"] + page_data["limit"]}
        page_data["next_url"] = url_for("gate.gate_passes_page", **next_args)
    stats = services.dashboard_stats(g.current_user)
    settings = services.settings_for_ui()
    student_profile = (
        services.student_profile_for_ui(g.current_user)
        if g.current_user.get("role") == STUDENT else None
    )
    role = admin_services._role(g.current_user)
    role_permissions = (
        admin_services._permissions().get(role, {})
        if role in ADMIN_WORKSPACE_ROLES else {}
    )
    admin_console_section = next((
        section for section, capability in (
            ("overview", "view_dashboard"),
            ("passes", "view_passes"),
            ("pending", "view_pending"),
            ("outside", "view_outside"),
            ("lookup", "lookup"),
        )
        if role_permissions.get(capability)
    ), None)
    department_rows = (
        list(departments.find({}, {"name": 1, "code": 1}).sort("name", 1))
        if g.current_user.get("role") in ADMIN_ROLES else []
    )
    response = make_response(render_template(
        "modules/gate_pass.html",
        passes=page_data["items"],
        total=page_data["total"],
        page_data=page_data,
        stats=stats,
        settings=settings,
        filters=filters,
        departments=department_rows,
        student_profile=student_profile,
        student_view=student_view,
        qr_pass=qr_pass,
        qr_token_value=qr_token_value,
        pending_pass=pending_pass,
        admin_console_section=admin_console_section,
        form_defaults=services.request_form_defaults(),
        google_maps_api_key=current_app.config.get("GOOGLE_MAPS_API_KEY", ""),
    ))
    if qr_token_value:
        response.headers["Cache-Control"] = "no-store"
    return response


@gate_bp.route("/destination/search")
@roles_required(STUDENT)
def search_destination():
    query = request.args.get("q", "").strip()
    if len(query) < 3 or len(query) > 120:
        return jsonify({
            "success": False,
            "error": {"message": "Enter a destination between 3 and 120 characters."},
        }), 422
    results, status = _search_openstreetmap(query)
    if status == 429:
        return jsonify({
            "success": False,
            "error": {"message": "Please wait a moment before searching the map again."},
        }), 429, {"Retry-After": "1"}
    if status != 200:
        return jsonify({
            "success": False,
            "error": {"message": "OpenStreetMap search is temporarily unavailable. You can still enter the destination manually."},
        }), status
    return jsonify({"success": True, "results": results}), 200, {
        "Cache-Control": "private, max-age=60",
    }


@gate_bp.route("/<pass_id>")
@roles_required(*WORKSPACE_ROLES)
def pass_detail(pass_id):
    qr_token_value = None
    try:
        if admin_services._role(g.current_user) in ADMIN_ROLES:
            denied = _admin_permission_response(g.current_user, "view_passes")
            if denied:
                return denied
        pass_record = services.get_visible_pass(g.current_user, pass_id)
        if g.current_user.get("role") == STUDENT:
            qr_kind = None
            if pass_record["status"] == "APPROVED" and pass_record["token_validity"] == "Valid":
                qr_kind = "exit"
            elif pass_record["status"] == "OUT" and pass_record["token_validity"] == "Exit recorded":
                qr_kind = "return"
            if qr_kind:
                qr_document = services.get_visible_document(pass_id, g.current_user)
                qr_token_value = services.qr_token(qr_document, qr_kind)
        history = services.pass_activity(g.current_user, pass_id)
    except services.GatePassError as error:
        flash(error.message, "error")
        return redirect(url_for("gate.gate_passes_page"))
    response = make_response(render_template(
        "modules/gate_pass_detail.html",
        pass_record=pass_record,
        history=history,
        qr_token_value=qr_token_value,
    ))
    if qr_token_value:
        response.headers["Cache-Control"] = "no-store"
    return response


@gate_bp.route("/<pass_id>/approve", methods=["POST"])
@roles_required(HOD, FACULTY_STAFF, SUPER_ADMIN, CAMPUS_ADMIN)
def decide(pass_id):
    decision = request.form.get("decision", "approve")
    note = request.form.get("note", "")
    try:
        services.decide_pass(pass_id, g.current_user, decision, note)
        flash("Approval decision recorded.")
    except services.GatePassError as error:
        flash(error.message, "error")
    return redirect(request.referrer or url_for("gate.gate_passes_page"))


@gate_bp.route("/<pass_id>/cancel", methods=["POST"])
@roles_required(STUDENT, SUPER_ADMIN, CAMPUS_ADMIN)
def cancel(pass_id):
    try:
        services.cancel_pass(pass_id, g.current_user)
        flash("Gate-pass request cancelled and removed from active requests.")
    except services.GatePassError as error:
        flash(error.message, "error")
    return redirect(url_for("gate.gate_passes_page"))


@gate_bp.route("/<pass_id>/revoke", methods=["POST"])
@roles_required(SUPER_ADMIN, CAMPUS_ADMIN)
def revoke(pass_id):
    try:
        admin_services.require_permission(g.current_user, "revoke_pass")
        services.cancel_pass(
            pass_id,
            g.current_user,
            revoke=True,
            note=request.form.get("note", ""),
        )
        flash("Gate pass revoked.")
    except services.GatePassError as error:
        flash(error.message, "error")
    return redirect(url_for("gate.pass_detail", pass_id=pass_id))


@gate_bp.route("/<pass_id>/reissue-qr", methods=["POST"])
@roles_required(SUPER_ADMIN, CAMPUS_ADMIN)
def reissue_qr(pass_id):
    try:
        admin_services.require_permission(g.current_user, "revoke_pass")
        services.reissue_qr(pass_id, g.current_user)
        flash("A new exit QR code was issued.")
    except services.GatePassError as error:
        flash(error.message, "error")
    return redirect(url_for("gate.pass_detail", pass_id=pass_id))


@gate_bp.route("/<pass_id>/qr.svg")
@roles_required(STUDENT, SUPER_ADMIN, CAMPUS_ADMIN)
def qr_code(pass_id):
    try:
        if admin_services._role(g.current_user) in ADMIN_ROLES:
            denied = _admin_permission_response(g.current_user, "view_passes")
            if denied:
                return denied
        document = services.get_visible_document(pass_id, g.current_user)
        content = services.qr_svg(document, request.args.get("kind", "exit"))
    except services.GatePassError as error:
        return _json_error(error)
    return content, 200, {"Content-Type": "image/svg+xml; charset=utf-8", "Cache-Control": "no-store"}


@gate_bp.route("/scan", methods=["GET", "POST"])
@roles_required(*SCAN_ROLES)
def scan():
    result = None
    verify_payload = None
    if request.method == "POST":
        try:
            data = _payload()
            verify_payload = services.verify_pass(
                g.current_user,
                token=data.get("token"),
                pass_no=data.get("pass_no"),
            )
            result = {"allowed": True, **verify_payload}
        except services.GatePassError as error:
            if request.is_json:
                return _json_error(error)
            result = {"allowed": False, "reason": error.message}
    activity = services.recent_activity(limit=20, user=g.current_user)
    all_gates = services.list_gates()
    gates = [gate for gate in all_gates if gate.get("active")]
    return render_template(
        "modules/gate_scan.html",
        result=result,
        verify_payload=verify_payload,
        activity=activity,
        stats=services.dashboard_stats(g.current_user),
        gates=gates,
        checkpoint_required=bool(all_gates),
    )


@gate_bp.route("/scan/verify", methods=["POST"])
@roles_required(*SCAN_ROLES)
def scan_verify():
    data = _payload()
    try:
        result = services.verify_pass(
            g.current_user,
            token=data.get("token"),
            pass_no=data.get("pass_no"),
        )
    except services.GatePassError as error:
        return _json_error(error)
    return jsonify({"success": True, **result})


@gate_bp.route("/scan/record", methods=["POST"])
@roles_required(*SCAN_ROLES)
def scan_record():
    data = _payload()
    try:
        movement = services.record_movement(g.current_user, {
            "token": data.get("token"),
            "pass_no": data.get("pass_no"),
            "lat": data.get("latitude", data.get("lat")),
            "lng": data.get("longitude", data.get("lng")),
            "accuracy": data.get("accuracy"),
            "override_geofence": _as_bool(data.get("override_geofence")),
            "override_note": data.get("override_note", ""),
            "gate": data.get("gate"),
            "note": data.get("note"),
        })
    except services.GatePassError as error:
        if request.is_json:
            return _json_error(error)
        flash(error.message, "error")
        return redirect(url_for("gate.scan"))
    if request.is_json:
        return jsonify({"success": True, "movement": movement})
    flash("Movement recorded.")
    return redirect(url_for("gate.scan"))


@gate_bp.route("/activity")
@roles_required(*SECURITY_ROLES)
def activity():
    if admin_services._role(g.current_user) in ADMIN_ROLES:
        denied = _admin_permission_response(g.current_user, "view_activity")
        if denied:
            return denied
    rows = services.recent_activity(request.args, limit=200, user=g.current_user)
    department_rows = list(departments.find({}, {"name": 1, "code": 1}).sort("name", 1))
    gates = services.list_gates()
    return render_template(
        "modules/gate_activity.html",
        activity=rows,
        filters=request.args,
        departments=department_rows,
        gates=gates,
    )


@gate_bp.route("/activity.json")
@roles_required(*SECURITY_ROLES)
def activity_json():
    if admin_services._role(g.current_user) in ADMIN_ROLES:
        denied = _admin_permission_response(g.current_user, "view_activity")
        if denied:
            return denied
    rows = services.recent_activity(request.args, limit=20, user=g.current_user)
    return jsonify({"success": True, "activity": rows})


@gate_bp.route("/activity.csv")
@roles_required(*SECURITY_ROLES)
def activity_csv():
    if admin_services._role(g.current_user) in ADMIN_ROLES:
        for capability in ("export_reports", "view_activity"):
            denied = _admin_permission_response(g.current_user, capability)
            if denied:
                return denied
    rows = services.recent_activity(request.args, limit=1000, user=g.current_user)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Pass", "Student", "Movement", "Time", "Gate", "Recorded by"])
    for row in rows:
        writer.writerow([
            row.get("pass_no", ""),
            row.get("student_name", ""),
            row.get("type", ""),
            row.get("at", ""),
            row.get("gate", ""),
            row.get("scanned_by_name", ""),
        ])
    return (
        output.getvalue(),
        200,
        {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": "attachment; filename=gate-pass-activity.csv",
            "Cache-Control": "no-store",
        },
    )


@gate_bp.route("/admin", methods=["GET", "POST"])
@roles_required(*ADMIN_ROLES)
def admin():
    if request.method == "POST":
        form = request.form
        if form.get("gate_name"):
            try:
                admin_services.require_permission(g.current_user, "manage_checkpoints")
                services.save_gate(g.current_user, {
                    "name": form.get("gate_name"),
                    "active": _as_bool(form.get("gate_active")),
                    "latitude": form.get("gate_lat"),
                    "longitude": form.get("gate_lng"),
                    "radius_m": form.get("gate_radius"),
                    "change_reason": form.get("change_reason"),
                })
                flash("Gate location saved.")
            except services.GatePassError as error:
                flash(error.message, "error")
        else:
            try:
                services.save_settings(g.current_user, {
                    "approval_workflow": form.getlist("approval_workflow"),
                    "require_gate_geofence": _as_bool(form.get("require_gate_geofence")),
                    "max_gps_accuracy_m": form.get("max_gps_accuracy_m"),
                    "return_qr_validity_days": form.get("return_qr_validity_days"),
                    "max_pass_hours": form.get("max_pass_hours"),
                    "early_exit_minutes": form.get("early_exit_minutes"),
                    "grace_minutes": form.get("grace_minutes"),
                    "min_trip_seconds": form.get("min_trip_seconds"),
                    "reason_types": form.get("reason_types", "").splitlines(),
                    "change_reason": form.get("change_reason", ""),
                })
                flash("Gate-pass settings saved.")
            except services.GatePassError as error:
                flash(error.message, "error")
        return redirect(url_for("gate.admin"))

    denied = _admin_permission_response(g.current_user, "view_dashboard")
    if denied:
        return denied
    return render_template(
        "modules/gate_admin.html",
        stats=services.dashboard_stats(g.current_user),
        analytics=services.admin_analytics(g.current_user),
        settings=services.settings_for_ui(),
        gates=services.list_gates(),
    )


@gate_bp.route("/admin/workspace/<section>")
@roles_required(*ADMIN_WORKSPACE_ROLES)
def admin_workspace(section):
    role = admin_services._role(g.current_user)
    campus_sections = [
        ("overview", "Overview"), ("passes", "All Gate Passes"),
        ("pending", "Pending Approvals"), ("outside", "Currently Outside"),
        ("lookup", "Pass Lookup & Verification"), ("activity", "Gate Activity"),
        ("approvers", "Approver Management"), ("checkpoints", "Gate & Security"),
        ("settings", "Gate Pass Settings"), ("reports", "Reports & Analytics"),
    ]
    super_sections = [
        ("overview", "Overview"), ("passes", "All Gate Passes"),
        ("workflows", "Approval Workflow"), ("permissions", "Role & Permissions"),
        ("security", "Security & Verification"), ("checkpoints", "Gate Configuration"),
        ("policies", "Gate Pass Policies"), ("reports", "Reports & Analytics"),
        ("audit", "Audit Logs"), ("notifications", "System Notifications"),
    ]
    if role in {FACULTY_STAFF, HOD}:
        campus_sections = [
            ("passes", "Assigned Gate Passes" if role == FACULTY_STAFF else "Department Gate Passes"),
            ("pending", "Pending Approvals"),
            ("outside", "Currently Outside"),
            ("lookup", "Pass Lookup"),
        ]
    sections = super_sections if role == "super_admin" else campus_sections
    allowed = {
        "overview": "view_dashboard", "passes": "view_passes",
        "pending": "view_pending", "outside": "view_outside",
        "lookup": "lookup", "activity": "view_activity",
        "approvers": "manage_approvers", "checkpoints": "manage_checkpoints",
        "settings": "view_dashboard", "reports": "view_dashboard",
        "workflows": "manage_workflow", "permissions": "manage_permissions",
        "security": "manage_security", "policies": "manage_policies",
        "audit": "view_audit", "notifications": "manage_notifications",
        "system-settings": "manage_system_settings",
    }
    role_permissions = admin_services._permissions().get(role, {})
    sections = [
        item for item in sections
        if role_permissions.get(allowed[item[0]], False)
    ]
    workspace_home_section = sections[0][0] if sections else "overview"
    if section not in allowed:
        return redirect(url_for("gate.admin_workspace", section=workspace_home_section))
    try:
        admin_services.require_permission(g.current_user, allowed[section])
    except services.GatePassError as error:
        return _json_error(error)

    data = {"filters": request.args.to_dict(), "settings": services.settings_for_ui()}
    if section == "overview":
        data.update(admin_services.admin_dashboard(g.current_user))
    elif section == "passes":
        data["result"] = services.list_passes(g.current_user, request.args)
    elif section == "pending":
        data["result"] = admin_services.pending_approvals(g.current_user, request.args)
    elif section == "outside":
        data["result"] = admin_services.currently_outside(g.current_user, request.args)
    elif section == "lookup":
        term = request.args.get("q", "")
        data["results"] = admin_services.lookup_passes(g.current_user, term) if term else []
    elif section == "activity":
        data["activity"] = services.recent_activity(request.args, 200, g.current_user)
        data["verification"] = admin_services.verification_attempt_rows(g.current_user, request.args, 100)
    if section in ("passes", "pending", "outside", "activity", "reports"):
        data["departments"] = admin_services.department_directory(g.current_user)
    if section in ("passes", "pending", "outside"):
        result = data["result"]
        filters = request.args.to_dict()
        data["previous_url"] = (
            url_for("gate.admin_workspace", section=section, **{
                **filters,
                "limit": result["limit"],
                "offset": max(0, result["offset"] - result["limit"]),
            })
            if result["offset"] > 0 else None
        )
        data["next_url"] = (
            url_for("gate.admin_workspace", section=section, **{
                **filters,
                "limit": result["limit"],
                "offset": result["offset"] + result["limit"],
            })
            if result["offset"] + len(result["items"]) < result["total"] else None
        )
    elif section == "approvers":
        data["approvers"] = admin_services.approver_directory(g.current_user)
        data["departments"] = admin_services.department_directory(g.current_user)
    elif section == "checkpoints":
        data["checkpoints"] = admin_services.checkpoint_directory(g.current_user)
        data["security"] = admin_services.security_directory(g.current_user)
    elif section in ("settings", "policies", "system-settings", "workflows", "security", "notifications"):
        settings = services._settings()
        data["settings"] = {**data["settings"], **serialize(settings)}
        data["departments"] = admin_services.department_directory(g.current_user)
    if section == "workflows":
        data["workflow_history"] = admin_services.workflow_history(g.current_user)
        data["workflow_assignment_summary"] = admin_services.workflow_assignment_summary(g.current_user)
    elif section == "policies":
        data["policy_history"] = data["settings"].get("policyVersions", [])
    elif section == "security":
        data["verification"] = admin_services.verification_attempt_rows(g.current_user, request.args, 200)
    elif section == "audit":
        data["audit"] = admin_services.audit_log_rows(g.current_user, request.args)
    elif section == "reports":
        data["report"] = admin_services.report_data(g.current_user, request.args)
    if section in ("passes", "pending", "outside", "reports"):
        data["clear_filter_urls"] = {}
        for key in request.args:
            preserved = request.args.to_dict()
            preserved.pop(key, None)
            data["clear_filter_urls"][key] = url_for(
                "gate.admin_workspace",
                section=section,
                **preserved,
            )
    elif section == "permissions":
        data["permissions"] = admin_services.permission_matrix()
    return render_template(
        "modules/gate_admin_workspace.html",
        section=section,
        sections=sections,
        workspace_home_section=workspace_home_section,
        data=data,
        is_super_admin=role == "super_admin",
        role_label={
            SUPER_ADMIN: "Super Admin",
            CAMPUS_ADMIN: "Campus Admin",
            FACULTY_STAFF: "Faculty",
            HOD: "HOD",
        }.get(role, role.replace("_", " ").title()),
        can_manage_approvers=role_permissions.get("manage_approvers", False),
        can_export_reports=role_permissions.get("export_reports", False),
    )


@gate_bp.route("/admin/api/dashboard")
@roles_required(*ADMIN_ROLES)
def admin_dashboard_api():
    return _admin_json(lambda: admin_services.admin_dashboard(g.current_user))


@gate_bp.route("/admin/api/requests")
@roles_required(*ADMIN_WORKSPACE_ROLES)
def admin_requests_api():
    return _admin_json(lambda: _admin_list_passes(g.current_user, request.args))


def _admin_list_passes(user, filters):
    admin_services.require_permission(user, "view_passes")
    return services.list_passes(user, filters)


@gate_bp.route("/admin/api/pending")
@roles_required(*ADMIN_WORKSPACE_ROLES)
def admin_pending_api():
    return _admin_json(lambda: admin_services.pending_approvals(g.current_user, request.args))


@gate_bp.route("/admin/api/currently-outside")
@roles_required(*ADMIN_WORKSPACE_ROLES)
def admin_outside_api():
    return _admin_json(lambda: admin_services.currently_outside(g.current_user, request.args))


@gate_bp.route("/admin/api/lookup")
@roles_required(*ADMIN_WORKSPACE_ROLES)
def admin_lookup_api():
    return _admin_json(lambda: admin_services.lookup_passes(g.current_user, request.args.get("q", "")))


@gate_bp.route("/admin/api/activity")
@roles_required(*ADMIN_ROLES)
def admin_activity_api():
    def get_activity():
        admin_services.require_permission(g.current_user, "view_activity")
        return {
            "transactions": services.recent_activity(request.args, 200, g.current_user),
            "verification": admin_services.verification_attempt_rows(g.current_user, request.args, 200),
        }
    return _admin_json(get_activity)


@gate_bp.route("/admin/api/approvers", methods=["GET", "POST"])
@roles_required(*ADMIN_ROLES)
def admin_approvers_api():
    if request.method == "POST":
        return _admin_json(lambda: admin_services.assign_approver(g.current_user, _payload()))
    return _admin_json(lambda: {
        "approvers": admin_services.approver_directory(g.current_user),
        "departments": admin_services.department_directory(g.current_user),
    })


@gate_bp.route("/admin/api/approvers/<department_id>/<level>/deactivate", methods=["POST"])
@roles_required(*ADMIN_ROLES)
def admin_deactivate_approver_api(department_id, level):
    body = _payload()
    return _admin_json(lambda: admin_services.deactivate_approver_assignment(
        g.current_user, department_id, level, body.get("category"), body.get("reason")
    ))


@gate_bp.route("/admin/api/requests/<pass_id>/reassign", methods=["POST"])
@roles_required(*ADMIN_ROLES)
def admin_reassign_api(pass_id):
    body = _payload()
    return _admin_json(lambda: admin_services.reassign_pending_pass(
        g.current_user, pass_id, body.get("approver_id"), body.get("reason")
    ))


@gate_bp.route("/admin/api/checkpoints", methods=["GET", "POST"])
@roles_required(*ADMIN_ROLES)
def admin_checkpoints_api():
    if request.method == "POST":
        return _admin_json(lambda: admin_services.save_checkpoint(g.current_user, _payload()))
    return _admin_json(lambda: {
        "checkpoints": admin_services.checkpoint_directory(g.current_user),
        "security": admin_services.security_directory(g.current_user),
    })


@gate_bp.route("/admin/api/settings", methods=["GET", "PUT"])
@roles_required(*ADMIN_ROLES)
def admin_settings_api():
    if request.method == "PUT":
        body = _payload()
        if "reason_types" in body and isinstance(body["reason_types"], str):
            body["reason_types"] = body["reason_types"].splitlines()
        for key in ("require_gate_geofence", "module_enabled", "applications_enabled"):
            if key in body and not isinstance(body[key], bool):
                body[key] = _as_bool(body[key])
        return _admin_json(lambda: services.save_settings(g.current_user, body))
    def get_settings():
        admin_services.require_permission(g.current_user, "view_dashboard")
        return services.settings_for_ui()
    return _admin_json(get_settings)


@gate_bp.route("/admin/api/workflows", methods=["GET", "PUT", "POST"])
@roles_required(SUPER_ADMIN)
def admin_workflows_api():
    if request.method == "POST":
        body = _payload()
        workflow = body.get("approval_workflow")
        if isinstance(workflow, str):
            workflow = [part.strip() for part in workflow.split(",") if part.strip()]
        validation = services.validate_approval_workflow(workflow)
        assignment_summary = admin_services.workflow_assignment_summary(g.current_user)
        errors = list(validation["errors"])
        warnings = []
        if validation["valid"]:
            for level in workflow:
                status = assignment_summary[level]
                if status["eligible_user_count"] == 0:
                    errors.append(f"No active COREX approver account is available for {level.replace('_', ' ').title()}.")
                elif status["assignment_count"] == 0:
                    warnings.append(
                        f"{level.replace('_', ' ').title()} has no explicit department/category assignment; "
                        "the existing per-student or department fallback will be used."
                    )
        return _admin_json(lambda: {
            "valid": not errors,
            "errors": errors,
            "warnings": warnings,
        })
    if request.method == "PUT":
        body = _payload()
        if "approval_workflow" in body and isinstance(body["approval_workflow"], str):
            body["approval_workflow"] = [part for part in body["approval_workflow"].split(",") if part]
        return _admin_json(lambda: services.save_settings(g.current_user, body))
    return _admin_json(lambda: {
        "settings": services.settings_for_ui(),
        "versions": services._settings().get("workflowVersions", []),
    })


@gate_bp.route("/admin/api/permissions", methods=["GET", "PUT"])
@roles_required(SUPER_ADMIN)
def admin_permissions_api():
    if request.method == "PUT":
        body = _payload()
        return _admin_json(lambda: admin_services.save_permission_matrix(g.current_user, body))
    admin_services.require_permission(g.current_user, "manage_permissions")
    return _admin_json(admin_services.permission_matrix)


@gate_bp.route("/admin/api/security", methods=["GET", "PUT"])
@roles_required(SUPER_ADMIN)
def admin_security_api():
    if request.method == "PUT":
        admin_services.require_permission(g.current_user, "manage_security")
        body = _payload()
        return _admin_json(lambda: services.save_settings(g.current_user, body))
    admin_services.require_permission(g.current_user, "manage_security")
    return _admin_json(lambda: {
        "attempts": admin_services.verification_attempt_rows(g.current_user, request.args, 200),
        "settings": services.settings_for_ui(),
    })


@gate_bp.route("/admin/api/policies", methods=["GET", "PUT"])
@roles_required(SUPER_ADMIN)
def admin_policies_api():
    if request.method == "PUT":
        admin_services.require_permission(g.current_user, "manage_policies")
        body = _payload()
        if isinstance(body.get("reason_types"), str):
            body["reason_types"] = body["reason_types"].splitlines()
        return _admin_json(lambda: services.save_settings(g.current_user, body))
    admin_services.require_permission(g.current_user, "manage_policies")
    return _admin_json(lambda: {
        "settings": services.settings_for_ui(),
        "versions": services._settings().get("policyVersions", []),
    })


@gate_bp.route("/admin/api/notifications", methods=["GET", "PUT"])
@roles_required(SUPER_ADMIN)
def admin_notifications_api():
    if request.method == "PUT":
        admin_services.require_permission(g.current_user, "manage_notifications")
        body = _payload()
        return _admin_json(lambda: services.save_settings(g.current_user, body))
    admin_services.require_permission(g.current_user, "manage_notifications")
    return _admin_json(lambda: services._settings().get("notificationEvents", {}))


@gate_bp.route("/admin/api/audit")
@roles_required(*ADMIN_ROLES)
def admin_audit_api():
    return _admin_json(lambda: admin_services.audit_log_rows(g.current_user, request.args))


@gate_bp.route("/admin/api/audit.csv")
@roles_required(*ADMIN_ROLES)
def admin_audit_csv():
    for capability in ("export_reports", "view_audit"):
        denied = _admin_permission_response(g.current_user, capability)
        if denied:
            return denied
    try:
        rows = admin_services.audit_log_rows(g.current_user, request.args, 500)
    except services.GatePassError as error:
        return _json_error(error)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Timestamp", "Actor", "Role", "Action", "Entity", "Record ID", "Details"])
    for row in rows:
        writer.writerow([
            row["at"], row["actor_name"], row["actor_role"], row["action"],
            row["collection"], row["target_id"],
            json.dumps(row["details"], ensure_ascii=True, sort_keys=True),
        ])
    return output.getvalue(), 200, {
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": "attachment; filename=gate-pass-audit.csv",
        "Cache-Control": "no-store",
    }


@gate_bp.route("/admin/api/reports")
@roles_required(*ADMIN_ROLES)
def admin_reports_api():
    return _admin_json(lambda: admin_services.report_data(g.current_user, request.args))


@gate_bp.route("/admin/api/reports.csv")
@roles_required(*ADMIN_ROLES)
def admin_reports_csv():
    for capability in ("export_reports", "view_passes"):
        denied = _admin_permission_response(g.current_user, capability)
        if denied:
            return denied
    first_page = services.list_passes(g.current_user, {
        **request.args,
        "limit": 200,
        "offset": 0,
    })
    if first_page["total"] > 5000:
        return jsonify({
            "success": False,
            "error": {
                "code": "export_limit",
                "message": "More than 5,000 records match. Narrow the date or department filters before exporting.",
            },
        }), 413
    rows = list(first_page["items"])
    offset = len(rows)
    while offset < first_page["total"]:
        page = services.list_passes(g.current_user, {
            **request.args,
            "limit": 200,
            "offset": offset,
        })
        rows.extend(page["items"])
        offset += len(page["items"])
        if not page["items"]:
            break
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Pass", "Student", "Register number", "Department", "Status", "Destination", "Departure", "Expected return"])
    for row in rows:
        writer.writerow([
            row.get("pass_no", ""), row.get("student_name", ""),
            row.get("reg_no", ""), row.get("department", ""),
            row.get("status", ""), row.get("destination", ""),
            row.get("from_time", ""), row.get("to_time", ""),
        ])
    return output.getvalue(), 200, {
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": "attachment; filename=gate-pass-report.csv",
        "Cache-Control": "no-store",
    }
