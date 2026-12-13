PERMISSION_ROLES = [
    "Super Admin",
    "Campus Admin",
    "HOD",
    "Faculty",
    "Event Coordinator",
    "Student",
    "Maintenance",
    "Security",
]

PERMISSION_ROWS = [
    ("Request a new event", ["Yes", "Yes", "Own dept", "Yes", "Yes", "No", "No", "No"]),
    ("Approve or reject an event (not your own)", ["Yes", "Yes", "Own dept only", "No", "Yes", "No", "No", "No"]),
    ("Cancel events, mark attendance, set certificates, record winners", ["Yes", "Yes", "Own dept", "Own events", "Yes", "No", "No", "No"]),
    ("Invite and remove volunteers", ["Yes", "Yes", "Own dept", "Own events", "Yes", "No", "No", "No"]),
    ("See participant list and feedback summary", ["Yes", "Yes", "Own dept", "Own events", "Yes", "No", "No", "No"]),
    ("Change feedback resubmission setting", ["Yes", "Yes", "Own dept", "Own events", "Yes", "No", "No", "No"]),
    ("Register for events and accept volunteer invitations", ["No", "No", "No", "No", "No", "Yes", "No", "No"]),
    ("Scan attendance (only with an accepted scanner link)", ["No", "No", "No", "No", "No", "Yes", "No", "No"]),
    ("Give event feedback (attendees only)", ["No", "No", "No", "No", "No", "Yes", "No", "No"]),
    ("Record late arrivals", ["Yes", "Yes", "Yes", "Yes", "No", "No", "No", "Yes"]),
    ("View latecomer records", ["Yes", "Yes", "Yes", "Yes", "No", "Own only", "Yes", "Yes"]),
    ("Book classrooms and labs", ["Yes", "Yes", "Yes", "Yes", "Yes", "No", "Yes", "Yes"]),
    ("View classroom information", ["Yes", "Yes", "Yes", "Yes", "Yes", "Yes", "Yes", "Yes"]),
    ("View approved events and Explore (public)", ["Yes", "Yes", "Yes", "Yes", "Yes", "Yes", "Yes", "Yes"]),
    ("Manage users and roles", ["Yes", "No", "No", "No", "No", "No", "No", "No"]),
]

PERMISSION_NOTES = [
    "Own dept: only events and bookings from your department.",
    "Own events: only events you created.",
    "Own only: only your own records.",
    "Explore is public. Visitors can read approved events, but they cannot register or give feedback until they sign in.",
    "Students see only the events they registered for or were invited to, plus open events they can view and register for.",
]