"""In-app notifications (stored in DB) + optional e-mail.

Emails are queued during the request and only sent after the request succeeds,
so a rolled-back booking never sends a message. If SMTP_HOST is empty the e-mail
is simply written to the log, so the system works with zero mail setup."""
import logging
import smtplib
import threading
import uuid
from html import escape
from email.message import EmailMessage
from flask import current_app

from .db import _connect

log = logging.getLogger("hallbooking.mail")
_worker_lock = threading.Lock()
_worker_running = False


def notify(db, user_id, booking_id, ntype, title, message):
    savepoint = "notification_" + uuid.uuid4().hex
    started = False
    try:
        db.execute(f"SAVEPOINT {savepoint}")
        started = True
        prefs = db.execute(
            "SELECT in_app,email FROM notification_preferences WHERE user_id=?", (user_id,)
        ).fetchone()
        in_app, email_enabled = (1, 1) if prefs is None else (prefs["in_app"], prefs["email"])
        if in_app:
            db.execute(
                "INSERT INTO notifications (user_id, booking_id, type, title, message, link) "
                "VALUES (?,?,?,?,?,?)",
                (user_id, booking_id, ntype, title, message,
                 f"/api/bookings/{booking_id}" if booking_id else None),
            )
        if email_enabled:
            row = db.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
            if row:
                if current_app.config.get("SMTP_HOST"):
                    queue_email(db, row["email"], title, message)
                else:
                    log.info("Email notification skipped without SMTP_HOST for %s: %s", row["email"], title)
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if started:
            try:
                db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                db.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:
                log.exception("Failed to roll back a notification savepoint")
        log.exception("Failed to create notification for user %s", user_id)


def queue_email(db, recipient, subject, body):
    db.execute(
        "INSERT INTO email_outbox (recipient,subject,body) VALUES (?,?,?)",
        (recipient, subject, body),
    )


def notify_admins(db, booking_id, ntype, title, message, exclude_user_id=None):
    try:
        admins = db.execute(
            "SELECT id FROM users WHERE role IN ('admin','campus_admin','super_admin') AND is_active=1"
        ).fetchall()
        for admin in admins:
            if admin["id"] != exclude_user_id:
                notify(db, admin["id"], booking_id, ntype, title, message)
    except Exception:
        log.exception("Failed to notify administrators about booking %s", booking_id)


def notify_campus_admins(db, booking_id, ntype, title, message, exclude_user_id=None):
    try:
        admins = db.execute(
            "SELECT id FROM users WHERE role='campus_admin' AND is_active=1"
        ).fetchall()
        for admin in admins:
            if admin["id"] != exclude_user_id:
                notify(db, admin["id"], booking_id, ntype, title, message)
    except Exception:
        log.exception("Failed to notify campus administrators about booking %s", booking_id)


def notify_hods(db, booking_id, department, ntype, title, message, exclude_user_id=None):
    if not department:
        log.warning("Cannot notify HODs for booking %s without a department", booking_id)
        return
    try:
        hods = db.execute(
            "SELECT id FROM users WHERE role='hod' AND is_active=1 AND department=?",
            (department,),
        ).fetchall()
        for hod in hods:
            if hod["id"] != exclude_user_id:
                notify(db, hod["id"], booking_id, ntype, title, message)
    except Exception:
        log.exception("Failed to notify HODs about booking %s", booking_id)


def flush_emails(app):
    global _worker_running
    if not app.config["SMTP_HOST"]:
        return
    with _worker_lock:
        if _worker_running:
            return
        _worker_running = True

    def run_worker():
        global _worker_running
        try:
            process_email_outbox(app)
        finally:
            with _worker_lock:
                _worker_running = False

    threading.Thread(target=run_worker, daemon=True).start()


def process_email_outbox(app, limit=25):
    cfg = {
        k: app.config[k]
        for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_USE_TLS", "MAIL_FROM")
    }
    if not cfg["SMTP_HOST"]:
        return 0
    conn = _connect(app.config["MONGO_URI"], app.config["MONGO_DB_NAME"])
    sent = 0
    rows = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id,recipient,subject,body FROM email_outbox "
            "WHERE sent_at IS NULL AND datetime(available_at)<=datetime('now') "
            "AND (claimed_at IS NULL OR datetime(claimed_at)<datetime('now','-5 minutes')) "
            "ORDER BY id LIMIT ?", (limit,),
        ).fetchall()
        if not rows:
            conn.execute("COMMIT")
            return 0
        ids = [row["id"] for row in rows]
        conn.executemany(
            "UPDATE email_outbox SET claimed_at=datetime('now') WHERE id=?",
            [(item_id,) for item_id in ids],
        )
        conn.execute("COMMIT")
        with smtplib.SMTP(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=20) as smtp:
            if cfg["SMTP_USE_TLS"]:
                smtp.starttls()
            if cfg["SMTP_USER"]:
                smtp.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
            for row in rows:
                msg = EmailMessage()
                msg["From"] = cfg["MAIL_FROM"]
                msg["To"] = row["recipient"]
                msg["Subject"] = row["subject"]
                msg.set_content(row["body"])
                msg.add_alternative(
                    "<html><body><h2>" + escape(row["subject"]) + "</h2><p>"
                    + escape(row["body"]).replace("\n", "<br>") + "</p></body></html>",
                    subtype="html",
                )
                smtp.send_message(msg)
                conn.execute(
                    "UPDATE email_outbox SET sent_at=datetime('now'),claimed_at=NULL WHERE id=?",
                    (row["id"],)
                )
                sent += 1
    except Exception:
        log.exception("Failed to process notification e-mail outbox")
        for row in rows[sent:]:
            conn.execute(
                "UPDATE email_outbox SET attempts=attempts+1,claimed_at=NULL,"
                "available_at=datetime('now','+5 minutes') "
                "WHERE id=?", (row["id"],),
            )
    finally:
        conn.close()
    return sent
