"""Periodic maintenance jobs for pending requests and booking reminders."""
from datetime import datetime

from flask import Flask

from .db import get_db, transaction
from .notifications import (
    notify,
    notify_campus_admins,
    notify_hods,
    process_email_outbox,
)
from .services import log_audit, now


def process_notifications(app: Flask) -> dict:
    expired = 0
    reminders = 0
    with app.app_context():
        db = get_db()
        with transaction(db):
            stale = db.execute(
                "SELECT b.id,b.user_id,b.status,COALESCE(b.department,u.department) AS department,b.title "
                "FROM bookings b JOIN users u ON u.id=b.user_id WHERE b.status IN "
                "('PENDING_HOD','PENDING_ADMIN') AND expires_at IS NOT NULL "
                "AND datetime(expires_at)<=datetime('now')"
            ).fetchall()
            for booking in stale:
                db.execute(
                    "UPDATE bookings SET status='REJECTED_BY_ADMIN',admin_remark='Automatically expired',"
                    "decided_at=datetime('now'),updated_at=datetime('now'),version=version+1 "
                    "WHERE id=? AND status IN ('PENDING_HOD','PENDING_ADMIN')",
                    (booking["id"],),
                )
                notify(db, booking["user_id"], booking["id"], "booking_expired",
                       "Booking request expired", "Your pending hall booking request expired.")
                notify_hods(
                    db, booking["id"], booking["department"], "booking_rejected",
                    "Booking request expired",
                    f"{booking['title']} expired before approval and was closed.",
                )
                if booking["status"] == "PENDING_ADMIN":
                    notify_campus_admins(db, booking["id"], "request_expired", "Pending request expired",
                                         "A pending hall booking request has expired.")
                log_audit(db, booking["id"], None, "expired", "Pending request reached its expiry time.")
                expired += 1

            current = now()
            rows = db.execute(
                "SELECT id,user_id,booking_date,start_time,title,hall_id FROM bookings "
                "WHERE status='APPROVED' AND booking_date BETWEEN date('now','-1 day') "
                "AND date('now','+2 days')"
            ).fetchall()
            for booking in rows:
                start = datetime.strptime(
                    f"{booking['booking_date']} {booking['start_time']}", "%Y-%m-%d %H:%M"
                ).replace(tzinfo=current.tzinfo)
                if start <= current:
                    continue
                for kind, hours in (("reminder_24h", 24), ("reminder_1h", 1)):
                    if (start - current).total_seconds() > hours * 3600:
                        continue
                    scheduled = start.timestamp() - hours * 3600
                    claim = db.execute(
                        "INSERT OR IGNORE INTO notification_events "
                        "(user_id,booking_id,kind,scheduled_at) VALUES (?,?,?,datetime(?, 'unixepoch'))",
                        (booking["user_id"], booking["id"], kind, scheduled),
                    )
                    if claim.rowcount:
                        label = "24 hours" if hours == 24 else "1 hour"
                        notify(
                            db, booking["user_id"], booking["id"], kind,
                            f"Booking reminder: {label}",
                            f"Reminder: your booking \"{booking['title']}\" starts in {label}.",
                        )
                        db.execute(
                            "UPDATE notification_events SET sent_at=datetime('now') "
                            "WHERE user_id=? AND booking_id=? AND kind=?",
                            (booking["user_id"], booking["id"], kind),
                        )
                        reminders += 1
        process_email_outbox(app)
        return {"expired_requests": expired, "reminders_sent": reminders}
