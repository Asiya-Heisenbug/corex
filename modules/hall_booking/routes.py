from pathlib import Path

from flask import Blueprint, abort, current_app, g, send_from_directory

from services.hall_booking_sso import HALL_BOOKING_ROLE_MAP, hall_booking_handoff
from services.permissions import login_required

HALL_BOOKING_ROOT = Path(__file__).resolve().parents[2] / "hall-booking"

hall_booking_bp = Blueprint("hall_booking", __name__, url_prefix="/hall-booking")


def _start_hall_booking(user, next_path=None):
    try:
        return hall_booking_handoff(
            user,
            next_path=next_path,
            template_name="modules/hall_booking.html",
        )
    except ValueError as exc:
        current_app.logger.error("Hall Booking SSO is unavailable: %s", exc)
        return "Hall Booking sign-in is temporarily unavailable.", 503


@hall_booking_bp.route("/")
@login_required
def index():
    if g.current_user.get("role") not in HALL_BOOKING_ROLE_MAP:
        abort(403)
    return _start_hall_booking(g.current_user)


@hall_booking_bp.route("/admin/halls")
@login_required
def admin_halls():
    if g.current_user.get("role") != "super_admin":
        abort(403)
    return _start_hall_booking(g.current_user, next_path="/admin/halls#add")


@hall_booking_bp.route("/client/<path:filename>")
def client_files(filename):
    return send_from_directory(HALL_BOOKING_ROOT / "client", filename)
