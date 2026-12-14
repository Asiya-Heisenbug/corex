"""Default campus layout. Edit freely - it only runs when the blocks table is empty."""
import json
from datetime import datetime, timedelta

from werkzeug.security import generate_password_hash

AV = ["Projector", "Sound system", "Microphones", "Air conditioning", "Wi-Fi"]

CAMPUS = [
    {
        "name": "Garden Block",
        "description": "Main events block facing the campus garden.",
        "halls": [
            ("Auditorium 1", "auditorium", 500, AV + ["Stage", "Green room", "Live streaming"]),
            ("Auditorium 2", "auditorium", 300, AV + ["Stage", "Green room"]),
            ("Seminar Hall 1", "seminar_hall", 120, AV + ["Podium"]),
            ("Seminar Hall 2", "seminar_hall", 100, AV + ["Podium"]),
            ("Seminar Hall 3", "seminar_hall", 80, ["Projector", "Air conditioning", "Wi-Fi", "Whiteboard"]),
        ],
    },
    {
        "name": "Lotus Block",
        "description": "Administrative wing with meeting and conference spaces.",
        "halls": [
            ("Conference Hall", "conference_hall", 60, AV + ["Video conferencing"]),
            ("Board Room", "board_room", 20, ["Projector", "Video conferencing", "Air conditioning", "Wi-Fi"]),
            ("Mini Theatre", "mini_theatre", 150, AV + ["Tiered seating"]),
        ],
    },
    {
        "name": "Cedar Block",
        "description": "Academic block with workshop and seminar spaces.",
        "halls": [
            ("Seminar Hall 4", "seminar_hall", 90, AV),
            ("Workshop Hall", "workshop_hall", 50, ["Projector", "Whiteboard", "Power sockets", "Wi-Fi"]),
        ],
    },
    {
        "name": "Orchid Block",
        "description": "Cultural and open-air venues.",
        "halls": [
            ("Mini Auditorium", "auditorium", 200, AV + ["Stage"]),
            ("Open Air Theatre", "open_air", 600, ["Stage", "Sound system", "Microphones", "Floodlights"]),
        ],
    },
]


def seed_defaults(conn, cfg):
    if not cfg.get("SEED_DEMO_DATA", True):
        return

    if conn.execute("SELECT COUNT(*) FROM blocks").fetchone()[0] == 0:
        for block in CAMPUS:
            cur = conn.execute(
                "INSERT INTO blocks (name, description) VALUES (?, ?)",
                (block["name"], block["description"]),
            )
            for name, htype, capacity, facilities in block["halls"]:
                conn.execute(
                    "INSERT INTO halls (block_id, name, type, capacity, facilities) VALUES (?,?,?,?,?)",
                    (cur.lastrowid, name, htype, capacity, json.dumps(facilities)),
                )

    if conn.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0] == 0:
        conn.execute(
            "INSERT OR IGNORE INTO users (name, email, password_hash, role) VALUES (?,?,?,'admin')",
            (
                cfg["ADMIN_NAME"],
                cfg["ADMIN_EMAIL"].lower(),
                generate_password_hash(cfg["ADMIN_PASSWORD"]),
            ),
        )

    demo_users = [
        ("Campus Administrator", "campus.admin@college.edu", "Campus@123", "campus_admin"),
        ("Computer Science HOD", "hod.cse@college.edu", "HOD@123", "hod"),
        ("CSE Faculty", "faculty.cse@college.edu", "Faculty@123", "faculty"),
        ("Event Coordinator", "events@college.edu", "Events@123", "event_coordinator"),
        ("Super Administrator", "superadmin@college.edu", "Super@123", "super_admin"),
        ("Student Viewer", "student@college.edu", "Student@123", "student"),
    ]
    for name, email, password, role in demo_users:
        conn.execute(
            "INSERT OR IGNORE INTO users (name,email,password_hash,role,department) VALUES (?,?,?,?,?)",
            (name, email, generate_password_hash(password), role, "CSE" if role in ("hod", "faculty") else None),
        )

    block = conn.execute("SELECT id FROM blocks WHERE name='Evening Block'").fetchone()
    if block is None:
        block_id = conn.execute(
            "INSERT INTO blocks (name,description) VALUES (?,?)",
            ("Evening Block", "Student seminar and ticket-booking venues."),
        ).lastrowid
    else:
        block_id = block["id"]
    ticket_halls = (
        ("Seminar Hall 1", "seminar_hall", 70, "Second Floor"),
        ("Seminar Hall 2", "seminar_hall", 70, "Second Floor"),
        ("Auditorium 1", "auditorium", 250, "Ground Floor"),
    )
    for name, hall_type, capacity, floor in ticket_halls:
        conn.execute(
            "INSERT OR IGNORE INTO halls "
            "(block_id,name,type,capacity,facilities,description,building,floor,photos) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (block_id, name, hall_type, capacity,
             json.dumps(["Projector", "Microphones", "Air conditioning", "Wi-Fi"]),
             "Student event seating", "Evening Block", floor, "[]"),
        )

    if cfg.get("TESTING"):
        return

    faculty = conn.execute("SELECT id FROM users WHERE email='faculty.cse@college.edu'").fetchone()
    hod = conn.execute("SELECT id FROM users WHERE email='hod.cse@college.edu'").fetchone()
    campus = conn.execute("SELECT id FROM users WHERE email='campus.admin@college.edu'").fetchone()
    if faculty and hod and campus:
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        day_after = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
        seminar = conn.execute("SELECT id FROM halls WHERE name='Seminar Hall 1'").fetchone()
        auditorium = conn.execute("SELECT id FROM halls WHERE name='Auditorium 1'").fetchone()
        conference = conn.execute("SELECT id FROM halls WHERE name='Conference Hall'").fetchone()
        if seminar and auditorium:
            for hall_id, title, department, start, end, status in (
                (seminar["id"], "Placement Training", "CSE", "10:00", "12:00", "APPROVED"),
                (seminar["id"], "Pending HOD Scenario", "CSE", "15:00", "16:00", "PENDING_HOD"),
                (auditorium["id"], "Annual Day Rehearsal", "Cultural", "14:00", "17:00", "APPROVED"),
            ):
                exists = conn.execute(
                    "SELECT 1 FROM bookings WHERE hall_id=? AND booking_date=? AND start_time=?",
                    (hall_id, tomorrow, start),
                ).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO bookings "
                        "(hall_id,user_id,title,purpose,attendees,booking_date,start_time,end_time,status,"
                        "department,decided_by,decided_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                        (
                            hall_id, faculty["id"], title, title, 50, tomorrow, start, end,
                            status, department, campus["id"] if status == "APPROVED" else hod["id"],
                        ),
                    )
        if conference:
            if conn.execute("SELECT 1 FROM blocked_slots WHERE id=1").fetchone() is None:
                conn.execute(
                    "INSERT OR IGNORE INTO blocked_slots "
                    "(id,hall_id,start_at,end_at,reason,created_by) "
                    "VALUES (1,?,?,?,?,?)",
                    (conference["id"], day_after + "T08:00:00", day_after + "T20:00:00",
                     "Maintenance", campus["id"]),
                )
