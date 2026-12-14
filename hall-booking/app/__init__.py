import logging
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from flask import Flask, current_app, redirect, request, send_from_directory
from .auth import csrf_valid, optional_user, clear_auth_cookies
from werkzeug.exceptions import HTTPException

from .config import Config
from .db import close_db, init_db
from .notifications import flush_emails
from .utils import ApiError, error_response, ok

ROOT = Path(__file__).resolve().parent.parent


def _corex_login_redirect(next_path=None, code=302):
    login_url = str(current_app.config.get("COREX_LOGIN_URL") or "").strip()
    parsed = urlsplit(login_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (
            current_app.config.get("ENVIRONMENT") == "production"
            and parsed.scheme != "https"
        )
    ):
        current_app.logger.error("COREX_LOGIN_URL is missing or invalid.")
        return "Shared COREX sign-in is unavailable.", 503
    query = {"module": "hall_booking"}
    if next_path:
        query["next"] = next_path
    response = redirect(f"{login_url}?{urlencode(query)}", code=code)
    response.headers["Cache-Control"] = "no-store"
    return response


def create_app(overrides=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)
    app.url_map.strict_slashes = False
    app.json.sort_keys = False
    logging.basicConfig(level=logging.INFO)

    if not app.config.get("MONGO_URI"):
        raise RuntimeError("MONGO_URI is missing. Add it to your local .env file.")
    init_db(app)
    app.teardown_appcontext(close_db)

    from .routes import auth_routes, booking_routes, hall_routes, notification_routes, seat_routes, admin_hall_routes

    for module in (auth_routes, hall_routes, booking_routes, notification_routes, seat_routes, admin_hall_routes):
        app.register_blueprint(module.bp)

    # ---------- CORS: lets ANY front end (React, Vue, plain HTML, mobile web...) call the API
    @app.after_request
    def add_cors_and_flush(resp):
        origins = [o.strip() for o in app.config["CORS_ORIGINS"].split(",") if o.strip()]
        origin = request.headers.get("Origin")
        if "*" in origins and origin:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
        elif "*" in origins:
            resp.headers["Access-Control-Allow-Origin"] = "*"
        elif origin and origin in origins:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
        if origin and origin != "null" and ("*" in origins or origin in origins):
            resp.headers["Access-Control-Allow-Credentials"] = "true"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-CSRF-Token"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Max-Age"] = "86400"
        if resp.status_code < 400:
            flush_emails(app)
        return resp

    @app.before_request
    def preflight():
        if request.method == "OPTIONS" and request.path.startswith("/api"):
            return "", 204
        public_auth = request.path in {
            "/api/auth/login", "/api/auth/register", "/api/auth/forgot-password",
            "/api/auth/reset-password", "/api/auth/sso",
        }
        if (
            request.method in ("POST", "PUT", "PATCH", "DELETE")
            and request.cookies.get("hall_access")
            and not public_auth
        ):
            if not request.headers.get("Authorization", "").lower().startswith("bearer "):
                if not csrf_valid():
                    return error_response("CSRF token missing or invalid", 403, "csrf_failed")

    @app.before_request
    def deny_maintenance_access():
        if request.path == "/api/auth/logout":
            return None
        if request.path in ("/", "/booking", "/admin/halls") or request.path.startswith("/api/"):
            user = optional_user()
            if user and user["role"] == "maintenance":
                if request.path.startswith("/api/"):
                    return error_response(
                        "Maintenance accounts cannot access Hall Booking",
                        403,
                        "forbidden",
                    )
                return "Maintenance accounts cannot access Hall Booking.", 403

    # ---------- uniform JSON errors
    @app.errorhandler(ApiError)
    def handle_api_error(e):
        if request.path == "/api/auth/sso" and request.accept_mimetypes.accept_html:
            response = _corex_login_redirect(code=303)
            if isinstance(response, tuple):
                return response
            clear_auth_cookies(response)
            response.headers["Cache-Control"] = "no-store"
            return response
        return error_response(e.message, e.status, e.code, e.details)

    @app.errorhandler(HTTPException)
    def handle_http_error(e):
        return error_response(e.description, e.code, e.name.lower().replace(" ", "_"))

    @app.errorhandler(Exception)
    def handle_unexpected(e):
        app.logger.exception("Unhandled error")
        return error_response("Internal server error", 500, "server_error")

    # ---------- misc endpoints
    @app.get("/api")
    def api_root():
        return ok(
            {
                "service": "Hall Booking API",
                "version": "1.0",
                "docs": "See README.md - all endpoints live under /api",
                "open_time": app.config["OPEN_TIME"],
                "close_time": app.config["CLOSE_TIME"],
                "slot_minutes": app.config["SLOT_MINUTES"],
            }
        )

    @app.get("/api/health")
    def health():
        return ok({"status": "up"})

    if app.config["SERVE_DEMO"]:
        @app.get("/")
        def demo_index():
            """Redirect unauthenticated visitors to the COREX login page."""
            user = optional_user()
            if user:
                # Already authenticated — serve the booking SPA
                return send_from_directory(ROOT / "frontend-demo", "index.html")
            return _corex_login_redirect()

        @app.get("/admin/halls")
        def admin_halls_page():
            user = optional_user()
            if not user:
                return _corex_login_redirect(next_path="/hall-booking/manage/")
            if user["role"] != "super_admin":
                return "Adding halls is restricted to Super Admins.", 403
            response = send_from_directory(ROOT / "frontend-demo", "admin_halls.html")
            response.headers["Cache-Control"] = "no-store"
            return response

        @app.get("/client/<path:filename>")
        def client_files(filename):
            return send_from_directory(ROOT / "client", filename)

    return app
