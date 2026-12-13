import re
from datetime import timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, g, render_template

from config import Config
from database import latecomers
from services.permissions import STUDENT, roles_required

self_latecomer_bp = Blueprint("student_latecomers", __name__, url_prefix="/my-latecomer-record")
CAMPUS_TZ = ZoneInfo(Config.CAMPUS_TIMEZONE)
CARD_LABELS = {
    "returned": "Returned",
    "collected": "Collected, not yet returned",
    "none": "Not collected",
}


def _fmt(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(CAMPUS_TZ).strftime("%d/%m/%Y %I:%M %p")


def _card_state(record):
    card = record.get("id_card") or {}
    if card.get("returned"):
        return "returned"
    if card.get("collected"):
        return "collected"
    return "none"


@self_latecomer_bp.route("/", methods=["GET"])
@roles_required(STUDENT)
def my_record():
    user = g.current_user
    roll = (user.get("roll_no") or "").strip()
    if not roll:
        return render_template("modules/latecomer_self.html", count=0, history=[], no_roll=True)
    pattern = f"^{re.escape(roll)}$"
    rows = list(
        latecomers.find(
            {"student_id": {"$regex": pattern, "$options": "i"}},
            {"arrival_at": 1, "id_card": 1, "remarks": 1},
        ).sort("arrival_at", -1)
    )
    history = [
        {
            "when": _fmt(r["arrival_at"]),
            "id_card": CARD_LABELS[_card_state(r)],
            "remarks": r.get("remarks", ""),
        }
        for r in rows if r.get("arrival_at")
    ]
    return render_template(
        "modules/latecomer_self.html",
        count=len(history),
        history=history,
        no_roll=False,
    )