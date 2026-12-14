import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path):
    """Tiny .env reader so no extra dependency is needed."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")


def _bool(name, default):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
    COREX_SSO_SECRET = os.getenv("COREX_SSO_SECRET", "")
    COREX_LOGIN_URL = os.getenv("COREX_LOGIN_URL", "http://127.0.0.1:5002/auth/login")
    MONGO_URI = os.getenv("MONGO_URI") or os.getenv("MONGODB_URI") or ""
    MONGO_DB_NAME = (
        os.getenv("MONGO_DB_NAME")
        or os.getenv("MONGODB_DB")
        or os.getenv("DB_NAME")
        or "COREX"
    )
    TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
    TOKEN_MAX_AGE = int(os.getenv("TOKEN_MAX_AGE", 60 * 60 * 12))  # seconds
    ACCESS_TOKEN_MAX_AGE = int(os.getenv("ACCESS_TOKEN_MAX_AGE", 15 * 60))
    REFRESH_TOKEN_MAX_AGE = int(os.getenv("REFRESH_TOKEN_MAX_AGE", 30 * 24 * 60 * 60))
    AUTH_COOKIE_SECURE = _bool("AUTH_COOKIE_SECURE", False)
    AUTH_COOKIE_SAMESITE = os.getenv("AUTH_COOKIE_SAMESITE", "Lax")
    LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", 5))
    LOGIN_LOCKOUT_MINUTES = int(os.getenv("LOGIN_LOCKOUT_MINUTES", 15))
    PASSWORD_RESET_MAX_AGE = int(os.getenv("PASSWORD_RESET_MAX_AGE", 30 * 60))
    APP_BASE_URL = os.getenv("APP_BASE_URL", "http://localhost:5000")
    LEGACY_BEARER_TOKENS = _bool("LEGACY_BEARER_TOKENS", False)

    # Booking rules
    OPEN_TIME = os.getenv("OPEN_TIME", "08:00")
    CLOSE_TIME = os.getenv("CLOSE_TIME", "20:00")
    SLOT_MINUTES = int(os.getenv("SLOT_MINUTES", 30))
    MIN_DURATION_MINUTES = int(os.getenv("MIN_DURATION_MINUTES", 30))
    MAX_DURATION_MINUTES = int(os.getenv("MAX_DURATION_MINUTES", 720))
    MAX_ADVANCE_DAYS = int(os.getenv("MAX_ADVANCE_DAYS", 90))
    PENDING_REQUEST_TTL_HOURS = int(os.getenv("PENDING_REQUEST_TTL_HOURS", 48))
    AUTO_APPROVE_ADMIN = _bool("AUTO_APPROVE_ADMIN", True)

    # Default admin
    ADMIN_NAME = os.getenv("ADMIN_NAME", "Hall Administrator")
    ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@college.edu")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "Admin@123")

    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "*")
    SERVE_DEMO = _bool("SERVE_DEMO", True)
    SEED_DEMO_DATA = _bool("SEED_DEMO_DATA", False)

    # Email
    SMTP_HOST = os.getenv("SMTP_HOST", "")
    SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
    SMTP_USER = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
    SMTP_USE_TLS = _bool("SMTP_USE_TLS", True)
    MAIL_FROM = os.getenv("MAIL_FROM", "Hall Booking <no-reply@college.edu>")
