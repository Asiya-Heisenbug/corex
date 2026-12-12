import os
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

IS_RENDER = os.getenv("RENDER") == "true"
_secret = os.getenv("SECRET_KEY", "")

if IS_RENDER and not _secret:
    raise RuntimeError("SECRET_KEY is not set. Add it in Render's Environment settings.")


class Config:
    SECRET_KEY = _secret or "dev-secret-change-me"
    MONGO_URI = os.getenv("MONGO_URI")
    DB_NAME = os.getenv("DB_NAME", "corex_db")
    PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    CAMPUS_TIMEZONE = "Asia/Kolkata"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = IS_RENDER
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)