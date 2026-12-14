"""Maintenance commands.

    python manage.py init-db         create tables + seed blocks/halls/admin (safe to re-run)
    python manage.py reset-db        DELETE everything and start fresh
    python manage.py create-admin    python manage.py create-admin "Name" email password
"""
import os
import sys
import time

from app import create_app
from app.db import get_db, init_db
from app.jobs import process_notifications
from werkzeug.security import generate_password_hash


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    app = create_app()
    if cmd == "process-notifications":
        print(process_notifications(app))
        return 0
    if cmd == "run-worker":
        interval = int(os.getenv("WORKER_INTERVAL_SECONDS", "30"))
        print(f"Notification worker running; polling every {interval}s. Press Ctrl+C to stop.")
        try:
            while True:
                print(process_notifications(app))
                time.sleep(interval)
        except KeyboardInterrupt:
            print("Notification worker stopped.")
        return 0
    with app.app_context():
        if cmd == "init-db":
            init_db(app)
            print("MongoDB database ready:", app.config["MONGO_DB_NAME"])
        elif cmd == "reset-db":
            db = get_db()
            for collection_name in db.db.list_collection_names():
                db.db.drop_collection(collection_name)
            init_db(app)
            print("MongoDB database reset and re-seeded:", app.config["MONGO_DB_NAME"])
        elif cmd == "create-admin":
            if len(argv) != 5:
                print('Usage: python manage.py create-admin "Name" email password')
                return 1
            name, email, password = argv[2], argv[3].lower(), argv[4]
            db = get_db()
            db.execute(
                "INSERT INTO users (name,email,password_hash,role,force_password_change) VALUES (?,?,?,'admin',1)",
                (name, email, generate_password_hash(password)),
            )
            print("Admin created:", email)
        else:
            print(__doc__)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
