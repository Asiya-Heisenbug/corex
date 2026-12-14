import os
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv

COREX_ENV = Path(__file__).with_name(".env")
SHARED_ENV = Path(__file__).resolve().parents[1] / "campus-db" / ".env"
load_dotenv(SHARED_ENV)
load_dotenv(COREX_ENV, override=True)

class Config:
    ENVIRONMENT = (
        "production"
        if os.getenv("RENDER", "").lower() == "true"
        or os.getenv("NODE_ENV", "").lower() == "production"
        or os.getenv("FLASK_ENV", "").lower() == "production"
        else "development"
    )
    SECRET_KEY = os.getenv("SECRET_KEY", "")
    JWT_ACCESS_SECRET = os.getenv("JWT_ACCESS_SECRET", "")
    REFRESH_HASH_SECRET = os.getenv("REFRESH_HASH_SECRET", "")
    BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
    MAIL_FROM = os.getenv("MAIL_FROM", "")
    MAIL_FROM_NAME = os.getenv("MAIL_FROM_NAME", "COREX")
    COREX_PUBLIC_URL = os.getenv("COREX_PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
    GATE_PASS_QR_SECRET = os.getenv("GATE_PASS_QR_SECRET") or os.getenv("QR_SECRET", "")
    GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
    MONGO_URI = os.getenv("MONGO_URI") or os.getenv("MONGODB_URI")
    DB_NAME = os.getenv("DB_NAME") or os.getenv("MONGODB_DB", "COREX")
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = (
        os.getenv("NODE_ENV", "").lower() == "production"
        or os.getenv("FLASK_ENV", "").lower() == "production"
        or os.getenv("RENDER", "").lower() == "true"
    )
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    CAMPUS_TIMEZONE = "Asia/Kolkata"