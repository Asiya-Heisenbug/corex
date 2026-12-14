from flask import Flask, redirect, render_template, url_for
from flask_wtf.csrf import CSRFProtect
from pymongo.errors import PyMongoError

from config import Config
from modules.auth.routes import auth_bp
from modules.gate_pass.routes import gate_bp

csrf = CSRFProtect()


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    app.config["MAX_CONTENT_LENGTH"] = 26 * 1024 * 1024
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    csrf.init_app(app)

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(self), geolocation=(self)")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "img-src 'self' data: https://*.tile.openstreetmap.org https://*.googleapis.com "
            "https://*.gstatic.com https://*.google.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://*.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "script-src 'self' 'unsafe-inline' https://maps.googleapis.com https://maps.gstatic.com; "
            "connect-src 'self' https://*.googleapis.com https://*.google.com https://*.gstatic.com; "
            "worker-src blob:; form-action 'self'",
        )
        return response

    @app.route("/")
    def index():
        return redirect(url_for("auth.login", module="gate_pass"))

    @app.route("/api/v1/health")
    def health():
        from database import db

        try:
            db.command("ping")
        except PyMongoError:
            app.logger.exception("Gate Pass database health check failed")
            return {
                "success": False,
                "error": {"code": "database_unavailable", "message": "Database unavailable"},
            }, 503
        return {"success": True, "data": {"status": "healthy"}}

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled Gate Pass application error")
        return render_template("errors/500.html"), 500

    app.register_blueprint(auth_bp)
    app.register_blueprint(gate_bp)
    return app


app = create_app()
