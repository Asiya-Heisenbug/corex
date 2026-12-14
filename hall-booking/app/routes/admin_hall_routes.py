"""Super Admin — Hall & Room Management.

Provides:
  POST   /api/admin/halls                        create a hall
  GET    /api/admin/halls                        list all halls (with filters)
  GET    /api/admin/halls/<id>                   full hall detail
  PUT    /api/admin/halls/<id>                   update hall info
  POST   /api/admin/halls/<id>/photos            upload photos
  DELETE /api/admin/halls/<id>/photos/<filename> delete one photo
  PUT    /api/admin/halls/<id>/status            change status
  GET    /api/admin/halls/<id>/pdf               generate + stream PDF
  GET    /api/admin/halls/<id>/bookings          booking history
  GET    /api/admin/dashboard                    summary stats

All write operations are restricted to super_admin.
Read operations are restricted to admin/campus_admin/super_admin.
"""

import io
import json
import mimetypes
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

from flask import Blueprint, current_app, g, jsonify, request, send_file

from ..auth import admin_required, login_required
from ..db import get_db, transaction
from ..services import log_audit
from ..utils import ApiError, ok, to_int

bp = Blueprint("admin_halls", __name__, url_prefix="/api/admin")

# ── Storage ──────────────────────────────────────────────────────────────────
PHOTO_DIR = Path(__file__).resolve().parents[2] / "data" / "hall_photos"
PHOTO_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp"}
MAGIC = {
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG\r\n\x1a\n": "image/png",
}
MAX_PHOTO_BYTES = 8 * 1024 * 1024  # 8 MB
MAX_PHOTOS = 10

VALID_TYPES = {
    "auditorium", "seminar_hall", "conference_hall", "conference_room",
    "meeting_room", "classroom", "laboratory", "multipurpose", "other",
    "hall", "board_room", "mini_theatre", "workshop_hall", "open_air",
}
VALID_ARRANGEMENTS = {
    "theatre", "classroom", "u_shaped", "boardroom", "round_table", "flexible",
}
VALID_STATUSES = {"active", "inactive", "maintenance"}

HALL_SELECT = """
SELECT h.*, b.name AS block_name, b.description AS block_description
FROM halls h JOIN blocks b ON b.id = h.block_id
"""


# ── Auth helpers ─────────────────────────────────────────────────────────────
def _super_admin_required():
    if g.user["role"] not in ("super_admin",):
        raise ApiError("Super Admin access required", 403, "forbidden")


def _admin_read():
    """Allow super_admin, campus_admin and admin to read."""
    if g.user["role"] not in ("super_admin", "campus_admin", "admin"):
        raise ApiError("Administrator access required", 403, "forbidden")


# ── Helpers ───────────────────────────────────────────────────────────────────
def _photo_url(filename):
    return f"/api/admin/hall-photos/{filename}"


def _serialize_hall(row):
    d = dict(row)
    d["facilities"] = json.loads(d.get("facilities") or "[]")
    filenames = json.loads(d.get("photos") or "[]")
    d["photos"] = [_photo_url(f) for f in filenames]
    d["photo_filenames"] = filenames
    d["is_active"] = bool(d["is_active"])
    return d


def _fetch_hall(db, hall_id):
    row = db.execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()
    if row is None:
        raise ApiError("Hall not found", 404, "not_found")
    return row


def _validate_code(code, db, exclude_id=None):
    code = str(code).strip().upper()
    if not re.fullmatch(r"[A-Z0-9\-/]{2,20}", code):
        raise ApiError(
            "Hall code must be 2–20 characters (letters, digits, hyphens, slashes)",
            422, "validation_error",
        )
    sql = "SELECT 1 FROM halls WHERE hall_code=?"
    params = [code]
    if exclude_id:
        sql += " AND id<>?"
        params.append(exclude_id)
    if db.execute(sql, params).fetchone():
        raise ApiError(f"Hall code '{code}' is already used by another hall", 409, "duplicate_code")
    return code


def _check_mime(data: bytes):
    for magic, mime in MAGIC.items():
        if data[:len(magic)] == magic:
            return mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# ── Dashboard ─────────────────────────────────────────────────────────────────
@bp.get("/dashboard")
@admin_required
def admin_dashboard():
    _admin_read()
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM halls").fetchone()[0]
    active = db.execute("SELECT COUNT(*) FROM halls WHERE status='active'").fetchone()[0]
    maintenance = db.execute("SELECT COUNT(*) FROM halls WHERE status='maintenance'").fetchone()[0]
    inactive = db.execute("SELECT COUNT(*) FROM halls WHERE status='inactive'").fetchone()[0]
    capacity = db.execute("SELECT COALESCE(SUM(capacity),0) FROM halls WHERE status='active'").fetchone()[0]
    pending = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status IN ('PENDING_HOD','PENDING_ADMIN')"
    ).fetchone()[0]
    today = datetime.now().strftime("%Y-%m-%d")
    todays_bookings = db.execute(
        "SELECT COUNT(*) FROM bookings WHERE booking_date=? AND status='APPROVED'", (today,)
    ).fetchone()[0]
    return ok({
        "total_halls": total,
        "active_halls": active,
        "maintenance_halls": maintenance,
        "inactive_halls": inactive,
        "total_active_capacity": capacity,
        "pending_bookings": pending,
        "todays_bookings": todays_bookings,
    })


# ── Create hall ───────────────────────────────────────────────────────────────
@bp.post("/halls")
@admin_required
def create_hall():
    _super_admin_required()
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        raise ApiError("Hall name is required", 422, "validation_error")
    if len(name) > 100:
        raise ApiError("Hall name must be 100 characters or fewer", 422, "validation_error")

    db = get_db()
    block_id = to_int(data.get("block_id"), "block_id", minimum=1)
    if db.execute("SELECT 1 FROM blocks WHERE id=?", (block_id,)).fetchone() is None:
        raise ApiError("Block not found", 404, "not_found")
    if db.execute(
        "SELECT 1 FROM halls WHERE block_id=? AND lower(name)=lower(?)", (block_id, name)
    ).fetchone():
        raise ApiError("A hall with this name already exists in that block", 409, "duplicate")

    hall_type = str(data.get("type") or "hall").strip()
    if hall_type not in VALID_TYPES:
        raise ApiError(f"Invalid hall type. Use one of: {', '.join(sorted(VALID_TYPES))}", 422, "validation_error")

    status = str(data.get("status") or "active").strip()
    if status not in VALID_STATUSES:
        raise ApiError(f"status must be one of: {', '.join(sorted(VALID_STATUSES))}", 422, "validation_error")

    capacity = to_int(data.get("capacity"), "capacity", minimum=1, maximum=50000)
    buffer_minutes = to_int(data.get("buffer_minutes", 0), "buffer_minutes", minimum=0, maximum=120)

    hall_code = None
    if data.get("hall_code"):
        hall_code = _validate_code(data["hall_code"], db)

    seating = str(data.get("seating_arrangement") or "").strip().lower() or None
    if seating and seating not in VALID_ARRANGEMENTS:
        raise ApiError(f"Invalid seating arrangement", 422, "validation_error")

    facilities = data.get("facilities") or []
    if not isinstance(facilities, list) or not all(isinstance(f, str) for f in facilities):
        raise ApiError("facilities must be a list of strings", 422, "validation_error")
    facilities = [str(f).strip() for f in facilities if str(f).strip()][:30]

    area = to_int(data.get("area_sqft"), "area_sqft", minimum=1, maximum=1000000, required=False)

    with transaction(db):
        cur = db.execute(
            "INSERT INTO halls (block_id,name,type,capacity,facilities,description,building,floor,"
            "status,buffer_minutes,hall_code,area_sqft,seating_arrangement,special_instructions,"
            "is_active,photos) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'[]')",
            (
                block_id, name, hall_type, capacity, json.dumps(facilities),
                (data.get("description") or "").strip() or None,
                (data.get("building") or "").strip() or None,
                (data.get("floor") or "").strip() or None,
                status,
                buffer_minutes, hall_code, area, seating,
                (data.get("special_instructions") or "").strip() or None,
                1 if status == "active" else 0,
            ),
        )
        hall_id = cur.lastrowid
        log_audit(db, None, g.user["id"], "hall_created",
                  f"Hall '{name}' (id={hall_id}) created by {g.user['name']}")

    row = db.execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()
    return ok(_serialize_hall(row), 201)


# ── List halls ────────────────────────────────────────────────────────────────
@bp.get("/halls")
@admin_required
def list_halls():
    _admin_read()
    a = request.args
    where, params = [], []
    if a.get("block_id"):
        where.append("h.block_id=?")
        params.append(to_int(a["block_id"], "block_id"))
    if a.get("type"):
        where.append("h.type=?")
        params.append(a["type"])
    if a.get("status"):
        where.append("h.status=?")
        params.append(a["status"])
    if a.get("min_capacity"):
        where.append("h.capacity>=?")
        params.append(to_int(a["min_capacity"], "min_capacity"))
    if a.get("q"):
        where.append("(h.name LIKE ? OR h.hall_code LIKE ? OR b.name LIKE ?)")
        params += [f"%{a['q']}%"] * 3
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    rows = get_db().execute(
        HALL_SELECT + clause + " ORDER BY b.name, h.name", params
    ).fetchall()
    return ok([_serialize_hall(r) for r in rows])


# ── Get single hall ────────────────────────────────────────────────────────────
@bp.get("/halls/<int:hall_id>")
@admin_required
def get_hall(hall_id):
    _admin_read()
    db = get_db()
    row = _fetch_hall(db, hall_id)
    hall = _serialize_hall(row)
    # attach recent booking stats
    stats = db.execute(
        "SELECT status, COUNT(*) AS cnt FROM bookings WHERE hall_id=? GROUP BY status",
        (hall_id,),
    ).fetchall()
    hall["booking_stats"] = {r["status"]: r["cnt"] for r in stats}
    hall["total_bookings"] = sum(r["cnt"] for r in stats)
    return ok(hall)


# ── Update hall ───────────────────────────────────────────────────────────────
@bp.put("/halls/<int:hall_id>")
@admin_required
def update_hall(hall_id):
    _super_admin_required()
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = _fetch_hall(db, hall_id)

    sets, params = [], []

    if "name" in data:
        name = str(data["name"]).strip()
        if not name or len(name) > 100:
            raise ApiError("Hall name must be 1–100 characters", 422, "validation_error")
        # check duplicate name in same block
        block_id = data.get("block_id", row["block_id"])
        if db.execute(
            "SELECT 1 FROM halls WHERE block_id=? AND lower(name)=lower(?) AND id<>?",
            (block_id, name, hall_id),
        ).fetchone():
            raise ApiError("Another hall in this block already has that name", 409, "duplicate")
        sets.append("name=?"); params.append(name)

    if "block_id" in data:
        bid = to_int(data["block_id"], "block_id", minimum=1)
        if db.execute("SELECT 1 FROM blocks WHERE id=?", (bid,)).fetchone() is None:
            raise ApiError("Block not found", 404, "not_found")
        sets.append("block_id=?"); params.append(bid)

    if "type" in data:
        t = str(data["type"]).strip()
        if t not in VALID_TYPES:
            raise ApiError("Invalid hall type", 422, "validation_error")
        sets.append("type=?"); params.append(t)

    if "capacity" in data:
        sets.append("capacity=?")
        params.append(to_int(data["capacity"], "capacity", minimum=1, maximum=50000))

    if "buffer_minutes" in data:
        sets.append("buffer_minutes=?")
        params.append(to_int(data["buffer_minutes"], "buffer_minutes", minimum=0, maximum=120))

    if "hall_code" in data:
        if data["hall_code"]:
            code = _validate_code(data["hall_code"], db, exclude_id=hall_id)
        else:
            code = None
        sets.append("hall_code=?"); params.append(code)

    if "seating_arrangement" in data:
        sa = str(data["seating_arrangement"] or "").strip().lower() or None
        if sa and sa not in VALID_ARRANGEMENTS:
            raise ApiError("Invalid seating arrangement", 422, "validation_error")
        sets.append("seating_arrangement=?"); params.append(sa)

    if "area_sqft" in data:
        sets.append("area_sqft=?")
        params.append(to_int(data["area_sqft"], "area_sqft", minimum=1, maximum=1000000, required=False))

    for field in ("description", "building", "floor", "special_instructions"):
        if field in data:
            sets.append(f"{field}=?")
            params.append((str(data[field] or "").strip()) or None)

    if "facilities" in data:
        f = data["facilities"]
        if not isinstance(f, list) or not all(isinstance(x, str) for x in f):
            raise ApiError("facilities must be a list of strings", 422, "validation_error")
        sets.append("facilities=?")
        params.append(json.dumps([str(x).strip() for x in f if str(x).strip()][:30]))

    if not sets:
        raise ApiError("Nothing to update", 422, "validation_error")

    with transaction(db):
        db.execute(f"UPDATE halls SET {', '.join(sets)} WHERE id=?", (*params, hall_id))
        log_audit(db, None, g.user["id"], "hall_updated",
                  f"Hall id={hall_id} updated fields: {', '.join(s.split('=')[0] for s in sets)}")

    return ok(_serialize_hall(db.execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()))


# ── Status change ─────────────────────────────────────────────────────────────
@bp.put("/halls/<int:hall_id>/status")
@admin_required
def change_status(hall_id):
    _super_admin_required()
    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status") or "").strip()
    if new_status not in VALID_STATUSES:
        raise ApiError(f"status must be one of: {', '.join(VALID_STATUSES)}", 422, "validation_error")
    confirmed = bool(data.get("confirmed", False))

    db = get_db()
    row = _fetch_hall(db, hall_id)
    old_status = row["status"]
    if old_status == new_status:
        return ok(_serialize_hall(row))

    if new_status in ("inactive", "maintenance"):
        today = datetime.now().strftime("%Y-%m-%d")
        future = db.execute(
            "SELECT COUNT(*) FROM bookings WHERE hall_id=? AND status='APPROVED' AND booking_date>=?",
            (hall_id, today),
        ).fetchone()[0]
        if future > 0 and not confirmed:
            return ok({
                "warning": True,
                "future_bookings": future,
                "message": (
                    f"This hall has {future} upcoming approved booking(s). "
                    "Resubmit with confirmed=true to proceed. Existing bookings will NOT be cancelled."
                ),
            })

    is_active = 1 if new_status == "active" else 0
    with transaction(db):
        db.execute(
            "UPDATE halls SET status=?, is_active=? WHERE id=?",
            (new_status, is_active, hall_id),
        )
        log_audit(db, None, g.user["id"], "hall_status_changed",
                  f"Hall id={hall_id} status changed from '{old_status}' to '{new_status}' by {g.user['name']}")

    return ok(_serialize_hall(db.execute(HALL_SELECT + " WHERE h.id=?", (hall_id,)).fetchone()))


# ── Photo upload ───────────────────────────────────────────────────────────────
@bp.post("/halls/<int:hall_id>/photos")
@admin_required
def upload_photos(hall_id):
    _super_admin_required()
    db = get_db()
    row = _fetch_hall(db, hall_id)
    existing = json.loads(row["photos"] or "[]")

    files = request.files.getlist("photos")
    if not files or all(f.filename == "" for f in files):
        raise ApiError("No photos provided", 422, "validation_error")
    if len(existing) + len(files) > MAX_PHOTOS:
        raise ApiError(
            f"A hall can have at most {MAX_PHOTOS} photos. Currently has {len(existing)}.",
            422, "validation_error",
        )

    saved = []
    try:
        for upload in files:
            if upload.filename == "":
                continue
            data = upload.stream.read(MAX_PHOTO_BYTES + 1)
            if len(data) > MAX_PHOTO_BYTES:
                raise ApiError(f"Each photo must be under 8 MB", 413, "file_too_large")
            if len(data) < 8:
                raise ApiError("Uploaded file is empty or too small", 422, "invalid_file")
            mime = _check_mime(data)
            if mime not in ALLOWED_MIME:
                raise ApiError("Only JPEG, PNG, and WebP images are accepted", 422, "invalid_mime")
            ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[mime]
            filename = f"hall_{hall_id}_{uuid.uuid4().hex}{ext}"
            (PHOTO_DIR / filename).write_bytes(data)
            saved.append(filename)

        new_list = existing + saved
        with transaction(db):
            db.execute("UPDATE halls SET photos=? WHERE id=?", (json.dumps(new_list), hall_id))
            log_audit(db, None, g.user["id"], "hall_photos_added",
                      f"Hall id={hall_id}: added {len(saved)} photo(s): {', '.join(saved)}")
    except ApiError:
        for f in saved:
            try: (PHOTO_DIR / f).unlink(missing_ok=True)
            except Exception: pass
        raise

    return ok({"photos": [_photo_url(f) for f in new_list], "added": len(saved)})


# ── Photo delete ───────────────────────────────────────────────────────────────
@bp.delete("/halls/<int:hall_id>/photos/<filename>")
@admin_required
def delete_photo(hall_id, filename):
    _super_admin_required()
    # Prevent path traversal
    if not re.fullmatch(r"hall_\d+_[a-f0-9]+\.(jpg|png|webp)", filename):
        raise ApiError("Invalid photo filename", 400, "invalid_filename")
    db = get_db()
    row = _fetch_hall(db, hall_id)
    photos = json.loads(row["photos"] or "[]")
    if filename not in photos:
        raise ApiError("Photo not found on this hall", 404, "not_found")
    photos.remove(filename)
    with transaction(db):
        db.execute("UPDATE halls SET photos=? WHERE id=?", (json.dumps(photos), hall_id))
        log_audit(db, None, g.user["id"], "hall_photo_deleted",
                  f"Hall id={hall_id}: deleted photo {filename}")
    try:
        (PHOTO_DIR / filename).unlink(missing_ok=True)
    except Exception:
        pass
    return ok({"photos": [_photo_url(f) for f in photos]})


# ── Serve photo ────────────────────────────────────────────────────────────────
@bp.get("/hall-photos/<filename>")
@login_required
def serve_photo(filename):
    if not re.fullmatch(r"hall_\d+_[a-f0-9]+\.(jpg|png|webp)", filename):
        raise ApiError("Not found", 404, "not_found")
    path = PHOTO_DIR / filename
    if not path.exists():
        raise ApiError("Photo not found", 404, "not_found")
    mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(path.suffix[1:], "image/jpeg")
    return send_file(str(path), mimetype=mime, conditional=True)


# ── Booking history ────────────────────────────────────────────────────────────
@bp.get("/halls/<int:hall_id>/bookings")
@admin_required
def hall_bookings(hall_id):
    _admin_read()
    db = get_db()
    _fetch_hall(db, hall_id)
    a = request.args
    where = ["b.hall_id=?"]
    params = [hall_id]
    if a.get("status"):
        where.append("b.status=?"); params.append(a["status"])
    if a.get("date_from"):
        where.append("b.booking_date>=?"); params.append(a["date_from"])
    if a.get("date_to"):
        where.append("b.booking_date<=?"); params.append(a["date_to"])
    rows = db.execute(
        "SELECT b.id,b.title,b.booking_date,b.start_time,b.end_time,b.status,"
        "b.attendees,b.created_at,u.name AS user_name,u.email AS user_email "
        "FROM bookings b JOIN users u ON u.id=b.user_id "
        "WHERE " + " AND ".join(where) + " ORDER BY b.booking_date DESC,b.start_time DESC LIMIT 200",
        params,
    ).fetchall()
    return ok([dict(r) for r in rows], meta={"total": len(rows)})


# ── PDF generation ─────────────────────────────────────────────────────────────
@bp.get("/halls/<int:hall_id>/pdf")
@login_required
def generate_pdf(hall_id):
    db = get_db()
    row = _fetch_hall(db, hall_id)
    hall = _serialize_hall(row)
    photos = json.loads(row["photos"] or "[]")

    try:
        import fitz  # PyMuPDF
        from PIL import Image as PILImage
    except ImportError as e:
        raise ApiError(f"PDF generation requires PyMuPDF and Pillow: {e}", 500, "dependency_missing")

    buf = io.BytesIO()
    _build_pdf(hall, photos, buf)
    buf.seek(0)
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", hall["name"])
    return send_file(
        buf,
        mimetype="application/pdf",
        as_attachment=False,
        download_name=f"{safe_name}_hall_info.pdf",
    )


# ── PDF builder ────────────────────────────────────────────────────────────────
def _build_pdf(hall, photo_filenames, buf):
    """Generate a professional hall information PDF using PyMuPDF (fitz)."""
    import fitz
    from PIL import Image as PILImage

    # Page size A4 in points (72 pts/inch)
    W, H = 595, 842
    MARGIN = 50
    CONTENT_W = W - 2 * MARGIN

    # Colour palette
    C_DARK    = (0.07, 0.11, 0.22)   # dark navy
    C_BLUE    = (0.16, 0.46, 1.0)    # accent blue
    C_LIGHT   = (0.96, 0.97, 0.99)   # very light grey
    C_WHITE   = (1.0, 1.0, 1.0)
    C_MUTED   = (0.5, 0.56, 0.68)
    C_GREEN   = (0.13, 0.69, 0.4)
    C_AMBER   = (0.85, 0.52, 0.1)
    C_RED     = (0.78, 0.22, 0.22)

    def status_color(s):
        return {"active": C_GREEN, "inactive": C_RED, "maintenance": C_AMBER}.get(s, C_MUTED)

    def type_label(t):
        return t.replace("_", " ").title()

    def add_page(doc):
        p = doc.new_page(width=W, height=H)
        return p

    def draw_header(page, doc, page_no, total_pages):
        # Header band
        page.draw_rect(fitz.Rect(0, 0, W, 70), color=None, fill=C_DARK)
        # Logo area
        page.draw_rect(fitz.Rect(MARGIN, 15, MARGIN + 40, 55), color=None, fill=C_BLUE)
        page.insert_text(
            fitz.Point(MARGIN + 12, 42),
            "H", fontname="hebo", fontsize=18, color=C_WHITE,
        )
        page.insert_text(
            fitz.Point(MARGIN + 48, 32),
            "COREX Campus", fontname="helv", fontsize=14, color=C_WHITE,
        )
        page.insert_text(
            fitz.Point(MARGIN + 48, 50),
            "Hall Information Brochure", fontname="helv", fontsize=10, color=C_MUTED,
        )
        # Page number
        page.insert_text(
            fitz.Point(W - MARGIN - 60, 42),
            f"Page {page_no} of {total_pages}", fontname="helv", fontsize=10, color=C_MUTED,
        )

    def draw_footer(page, hall_name, hall_code):
        y = H - 28
        page.draw_line(fitz.Point(MARGIN, y), fitz.Point(W - MARGIN, y), color=C_LIGHT, width=0.8)
        code_txt = f" | Code: {hall_code}" if hall_code else ""
        page.insert_text(
            fitz.Point(MARGIN, y + 14),
            f"{hall_name}{code_txt}",
            fontname="helv", fontsize=9, color=C_MUTED,
        )
        page.insert_text(
            fitz.Point(W - MARGIN - 120, y + 14),
            f"Generated: {datetime.now().strftime('%d %b %Y')}",
            fontname="helv", fontsize=9, color=C_MUTED,
        )

    def draw_badge(page, x, y, text, bg_color, text_color=None):
        tc = text_color or C_WHITE
        tw = len(text) * 6.5 + 14
        page.draw_rect(fitz.Rect(x, y - 11, x + tw, y + 5), color=None, fill=bg_color)
        page.insert_text(fitz.Point(x + 7, y), text, fontname="helv", fontsize=10, color=tc)
        return x + tw + 8

    def wrap_text(page, text, x, y, width, fontname, fontsize, color, line_height=16):
        """Simple word-wrap for plain text. Returns the final y position."""
        words = str(text or "").split()
        line, lines = [], []
        for w in words:
            test = " ".join(line + [w])
            if len(test) * fontsize * 0.52 > width and line:
                lines.append(" ".join(line))
                line = [w]
            else:
                line.append(w)
        if line:
            lines.append(" ".join(line))
        for ln in lines:
            if y > H - 70:
                break
            page.insert_text(fitz.Point(x, y), ln, fontname=fontname, fontsize=fontsize, color=color)
            y += line_height
        return y

    # ── First pass: count total pages ─────────────────────────────────────────
    # Keep all photos on dedicated pages so every image is included and numbered accurately.
    photo_pages = (len(photo_filenames) + 1) // 2
    total_pages = 1 + photo_pages

    doc = fitz.open()

    # ══ PAGE 1: Hall Details ════════════════════════════════════════════════
    page = add_page(doc)
    draw_header(page, doc, 1, total_pages)
    draw_footer(page, hall["name"], hall.get("hall_code"))

    y = 90

    # Hall name banner
    page.draw_rect(fitz.Rect(MARGIN, y, W - MARGIN, y + 60), color=None, fill=C_LIGHT)
    page.insert_text(
        fitz.Point(MARGIN + 16, y + 24),
        hall["name"], fontname="hebo", fontsize=22, color=C_DARK,
    )
    code_txt = f"Code: {hall['hall_code']}" if hall.get("hall_code") else ""
    page.insert_text(
        fitz.Point(MARGIN + 16, y + 44),
        code_txt, fontname="helv", fontsize=11, color=C_MUTED,
    )
    # Status badge (top-right of banner)
    s_color = status_color(hall.get("status", "active"))
    s_text = (hall.get("status") or "active").upper()
    bx = W - MARGIN - 16 - len(s_text) * 7 - 14
    page.draw_rect(fitz.Rect(bx - 7, y + 15, bx + len(s_text) * 7 + 14, y + 42),
                   color=None, fill=s_color)
    page.insert_text(fitz.Point(bx, y + 34), s_text, fontname="hebo", fontsize=11, color=C_WHITE)
    y += 76

    # ── Detail grid: two columns ───────────────────────────────────────────
    COL1_X = MARGIN
    COL2_X = MARGIN + CONTENT_W // 2 + 10
    COL_W  = CONTENT_W // 2 - 10

    def kv(page, lx, ly, label, value, label_fs=9, val_fs=13):
        page.insert_text(fitz.Point(lx, ly), label.upper(),
                         fontname="helv", fontsize=label_fs, color=C_MUTED)
        page.insert_text(fitz.Point(lx, ly + 16), str(value or "—"),
                         fontname="hebo", fontsize=val_fs, color=C_DARK)
        return ly + 36

    # Row 1
    kv(page, COL1_X, y, "Block / Building",
       f"{hall['block_name']}" + (f" — {hall['building']}" if hall.get('building') else ""))
    kv(page, COL2_X, y, "Hall Type", type_label(hall.get("type", "hall")))
    y += 36

    # Row 2
    kv(page, COL1_X, y, "Seating Capacity", f"{hall['capacity']} persons")
    kv(page, COL2_X, y, "Floor", hall.get("floor") or "Ground Floor")
    y += 36

    # Row 3
    kv(page, COL1_X, y, "Seating Arrangement",
       type_label(hall.get("seating_arrangement") or "flexible"))
    kv(page, COL2_X, y, "Total Area",
       f"{hall['area_sqft']:,} sq. ft." if hall.get("area_sqft") else "—")
    y += 36

    kv(page, COL1_X, y, "Buffer Between Bookings",
       f"{hall.get('buffer_minutes', 0)} minutes")
    y += 36

    # Divider
    y += 4
    page.draw_line(fitz.Point(MARGIN, y), fitz.Point(W - MARGIN, y), color=C_LIGHT, width=1)
    y += 14

    # ── Description ───────────────────────────────────────────────────────
    if hall.get("description"):
        page.insert_text(fitz.Point(MARGIN, y), "DESCRIPTION",
                         fontname="helv", fontsize=9, color=C_MUTED)
        y += 14
        y = wrap_text(page, hall["description"], MARGIN, y, CONTENT_W,
                      "helv", 12, C_DARK, line_height=17)
        y += 8

    # ── Facilities ────────────────────────────────────────────────────────
    if hall.get("facilities"):
        page.insert_text(fitz.Point(MARGIN, y), "AVAILABLE FACILITIES",
                         fontname="helv", fontsize=9, color=C_MUTED)
        y += 16
        fx = MARGIN
        for facility in hall["facilities"]:
            tw = len(facility) * 6.5 + 20
            if fx + tw > W - MARGIN:
                fx = MARGIN
                y += 24
            if y > H - 100:
                break
            page.draw_rect(fitz.Rect(fx, y - 12, fx + tw, y + 6),
                           color=C_BLUE, fill=None, width=1)
            page.insert_text(fitz.Point(fx + 10, y), facility,
                             fontname="helv", fontsize=10, color=C_BLUE)
            fx += tw + 8
        y += 28

    # ── Special instructions ───────────────────────────────────────────────
    if hall.get("special_instructions"):
        page.draw_rect(fitz.Rect(MARGIN, y, W - MARGIN, y + 8), color=None, fill=C_AMBER)
        y += 16
        page.insert_text(fitz.Point(MARGIN, y), "SPECIAL INSTRUCTIONS / RESTRICTIONS",
                         fontname="helv", fontsize=9, color=C_MUTED)
        y += 14
        y = wrap_text(page, hall["special_instructions"], MARGIN, y, CONTENT_W,
                      "helv", 11, (0.4, 0.3, 0.1), line_height=16)
        y += 6

    # ══ PHOTO PAGES ════════════════════════════════════════════════════════
    photos_to_render = photo_filenames

    page_no = 2
    i = 0
    while i < len(photos_to_render):
        ph_page = add_page(doc)
        draw_header(ph_page, doc, page_no, total_pages)
        draw_footer(ph_page, hall["name"], hall.get("hall_code"))
        ph_page.insert_text(
            fitz.Point(MARGIN, 90), "HALL PHOTOGRAPHS",
            fontname="helv", fontsize=9, color=C_MUTED,
        )
        # Two photos per page, stacked
        slots = [
            fitz.Rect(MARGIN, 105, W - MARGIN, 430),
            fitz.Rect(MARGIN, 455, W - MARGIN, 780),
        ]
        for slot in slots:
            if i >= len(photos_to_render):
                break
            ph_path = PHOTO_DIR / photos_to_render[i]
            if ph_path.exists():
                try:
                    with PILImage.open(ph_path) as image:
                        image_width, image_height = image.size
                        image_bytes = io.BytesIO()
                        image.convert("RGB").save(image_bytes, format="PNG")
                    img_bytes = image_bytes.getvalue()
                    scale = min(slot.width / image_width, slot.height / image_height)
                    image_width *= scale
                    image_height *= scale
                    image_rect = fitz.Rect(
                        slot.x0 + (slot.width - image_width) / 2,
                        slot.y0 + (slot.height - image_height) / 2,
                        slot.x0 + (slot.width + image_width) / 2,
                        slot.y0 + (slot.height + image_height) / 2,
                    )
                    # Draw a light border
                    ph_page.draw_rect(
                        fitz.Rect(slot.x0 - 2, slot.y0 - 2, slot.x1 + 2, slot.y1 + 2),
                        color=C_LIGHT,
                        fill=None,
                        width=1,
                    )
                    ph_page.insert_image(image_rect, stream=img_bytes)
                    # Caption
                    ph_page.insert_text(
                        fitz.Point(MARGIN, slot.y1 + 12),
                        f"Photo {i + 1} of {len(photo_filenames)} — {hall['name']}",
                        fontname="helv", fontsize=9, color=C_MUTED,
                    )
                except Exception:
                    current_app.logger.exception(
                        "Failed to render photo %s for hall id=%s",
                        photos_to_render[i],
                        hall["id"],
                    )
                    ph_page.insert_text(
                        fitz.Point(MARGIN, slot.y0 + 20),
                        f"[Photo {i + 1} could not be rendered]",
                        fontname="helv", fontsize=11, color=C_MUTED,
                    )
            i += 1
        page_no += 1

    doc.save(buf, garbage=4, deflate=True)
    doc.close()
