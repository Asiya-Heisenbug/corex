from flask import Blueprint, g, request

from ..auth import login_required
from ..db import get_db
from ..utils import ApiError, ok, pagination

bp = Blueprint("notifications", __name__, url_prefix="/api/notifications")


def _out(r):
    d = dict(r)
    d["is_read"] = bool(d["is_read"])
    d.setdefault("link", f"/api/bookings/{d['booking_id']}" if d.get("booking_id") else None)
    d.setdefault("read_at", None)
    return d


@bp.get("")
@login_required
def list_notifications():
    """?unread=1 for unread only. meta.unread_count is always the full unread total (for a bell badge)."""
    page, per_page = pagination()
    db = get_db()
    where, params = "user_id=?", [g.user["id"]]
    if request.args.get("unread") in ("1", "true"):
        where += " AND is_read=0"
    total = db.execute(f"SELECT COUNT(*) FROM notifications WHERE {where}", params).fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM notifications WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        (*params, per_page, (page - 1) * per_page),
    ).fetchall()
    unread = db.execute(
        "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (g.user["id"],)
    ).fetchone()[0]
    return ok(
        [_out(r) for r in rows],
        meta={"page": page, "per_page": per_page, "total": total, "unread_count": unread},
    )


@bp.get("/unread-count")
@login_required
def unread_count():
    n = get_db().execute(
        "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (g.user["id"],)
    ).fetchone()[0]
    return ok({"unread_count": n})


@bp.post("/<int:nid>/read")
@login_required
def mark_read(nid):
    db = get_db()
    cur = db.execute(
        "UPDATE notifications SET is_read=1, read_at=datetime('now') WHERE id=? AND user_id=?", (nid, g.user["id"])
    )
    if cur.rowcount == 0:
        raise ApiError("Notification not found", 404, "not_found")
    return ok(_out(db.execute("SELECT * FROM notifications WHERE id=?", (nid,)).fetchone()))


@bp.post("/read-all")
@login_required
def mark_all_read():
    cur = get_db().execute(
        "UPDATE notifications SET is_read=1, read_at=datetime('now') WHERE user_id=? AND is_read=0", (g.user["id"],)
    )
    return ok({"marked": cur.rowcount})


@bp.route("/preferences", methods=["GET", "PUT"])
@login_required
def notification_preferences():
    db = get_db()
    if request.method == "GET":
        row = db.execute(
            "SELECT in_app,email,push FROM notification_preferences WHERE user_id=?",
            (g.user["id"],),
        ).fetchone()
        return ok(dict(row) if row else {"in_app": True, "email": True, "push": False})

    data = request.get_json(silent=True) or {}
    allowed = ("in_app", "email", "push")
    if not data or any(key not in allowed for key in data):
        raise ApiError("Provide one or more of in_app, email, push", 422, "validation_error")
    current = db.execute(
        "SELECT in_app,email,push FROM notification_preferences WHERE user_id=?",
        (g.user["id"],),
    ).fetchone()
    values = dict(current) if current else {"in_app": 1, "email": 1, "push": 0}
    for key, value in data.items():
        if not isinstance(value, bool):
            raise ApiError(f"{key} must be a boolean", 422, "validation_error")
        values[key] = int(value)
    db.execute(
        "INSERT INTO notification_preferences (user_id,in_app,email,push) VALUES (?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET in_app=excluded.in_app,email=excluded.email,push=excluded.push",
        (g.user["id"], values["in_app"], values["email"], values["push"]),
    )
    return ok({key: bool(values[key]) for key in allowed})
