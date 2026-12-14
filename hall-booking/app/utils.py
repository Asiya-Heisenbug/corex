import re
from datetime import datetime

from flask import jsonify, request


class ApiError(Exception):
    def __init__(self, message, status=400, code="bad_request", details=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.details = details


def ok(data=None, status=200, **meta):
    body = {"success": True, "data": data}
    body.update(meta)
    return jsonify(body), status


def error_response(message, status, code, details=None):
    body = {"success": False, "error": {"code": code, "message": message}}
    if details is not None:
        body["error"]["details"] = details
    return jsonify(body), status


def get_json():
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ApiError("Request body must be a JSON object", 400, "invalid_body")
    return data


def require_fields(data, *fields):
    missing = [f for f in fields if data.get(f) in (None, "")]
    if missing:
        raise ApiError(
            "Missing required field(s): " + ", ".join(missing),
            422,
            "validation_error",
            {"missing": missing},
        )


def parse_date(value, field="date"):
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise ApiError(f"'{field}' must be in YYYY-MM-DD format", 422, "validation_error")


def parse_time(value, field="time"):
    m = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?\s*", str(value))
    if not m:
        raise ApiError(f"'{field}' must be in HH:MM (24-hour) format", 422, "validation_error")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def to_minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def to_hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def to_int(value, field, minimum=None, maximum=None, required=True):
    if value in (None, ""):
        if required:
            raise ApiError(f"'{field}' is required", 422, "validation_error")
        return None
    try:
        n = int(value)
    except (ValueError, TypeError):
        raise ApiError(f"'{field}' must be a whole number", 422, "validation_error")
    if minimum is not None and n < minimum:
        raise ApiError(f"'{field}' must be at least {minimum}", 422, "validation_error")
    if maximum is not None and n > maximum:
        raise ApiError(f"'{field}' must be at most {maximum}", 422, "validation_error")
    return n


def pagination():
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = request.args.get("per_page", 25, type=int) or 25
    per_page = min(max(1, per_page), 200)
    return page, per_page
