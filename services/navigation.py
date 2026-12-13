from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD,
    MAINTENANCE, SECURITY, STUDENT, SUPER_ADMIN,
)

ALL_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT, SECURITY, MAINTENANCE, EVENT_COORDINATOR)

MENU = [
    {
        "label": "Dashboard",
        "endpoint": "dashboard",
        "icon": "⌂",
        "roles": ALL_ROLES,
        "description": "Your modules and today's activity.",
    },
    {
        "label": "Latecomer Management",
        "endpoint": "latecomers.list_latecomers",
        "icon": "◷",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, SECURITY, STUDENT, MAINTENANCE),
        "description": "Record late arrivals, track ID cards, and view repeat latecomers.",
    },
    {
        "label": "Classroom Information",
        "endpoint": "classrooms.list_classrooms",
        "icon": "▤",
        "roles": ALL_ROLES,
        "description": "Find free rooms by date and time. Staff can also book and manage rooms.",
    },
    {
        "label": "Department Bookings",
        "endpoint": "classrooms.department_bookings",
        "icon": "▣",
        "roles": (HOD,),
        "description": "See rooms and events booked by your department's staff.",
    },
    {
        "label": "Hall Booking",
        "endpoint": "hall_booking",
        "icon": "▦",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR),
        "description": "Request halls, check availability, and track approvals.",
    },
    {
        "label": "Gate Pass",
        "endpoint": "gate_pass",
        "icon": "⇥",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT, SECURITY),
        "description": "Request gate passes, approve them, and verify entry and exit.",
    },
    {
        "label": "College Events",
        "endpoint": "events.list_events",
        "icon": "✧",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT, EVENT_COORDINATOR),
        "description": "Create and approve events, register, and check in attendees.",
    },
    {
        "label": "My Certificates",
        "endpoint": "events.my_certificates",
        "icon": "✎",
        "roles": (STUDENT,),
        "description": "Download certificates for events you attended.",
    },
    {
        "label": "Complaints",
        "endpoint": "complaints",
        "icon": "☷",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, MAINTENANCE),
        "description": "Raise complaints with photos and track their resolution.",
    },
    {
        "label": "User Management",
        "endpoint": "users.list_users",
        "icon": "⚙",
        "roles": (SUPER_ADMIN,),
        "description": "Create users, assign roles and departments, and reset passwords.",
    },
]


def menu_for(role):
    return [item for item in MENU if role in item["roles"]]