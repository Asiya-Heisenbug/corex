from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD,
    MAINTENANCE, SECURITY, STUDENT, SUPER_ADMIN,
)

ALL_ROLES = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT, SECURITY, MAINTENANCE, EVENT_COORDINATOR)

MENU = [
    {
        "label": "Dashboard",
        "endpoint": "dashboard",
        "icon": "DB",
        "roles": ALL_ROLES,
        "description": "Your modules and today's activity.",
    },
    {
        "label": "Campus Connect",
        "endpoint": "campus_connect.index",
        "icon": "CC",
        "roles": ALL_ROLES,
        "description": "College-wide announcements, events, and community feed.",
    },
    {
        "label": "Latecomer Management",
        "endpoint": "latecomers.list_latecomers",
        "icon": "LT",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, SECURITY, STUDENT, MAINTENANCE),
        "description": "Record late arrivals, track ID cards, and view repeat latecomers.",
    },
    {
        "label": "Classroom Information",
        "endpoint": "classrooms.list_classrooms",
        "icon": "CR",
        "roles": ALL_ROLES,
        "description": "Find free rooms by date and time. Staff can also book and manage rooms.",
    },
    {
        "label": "Department Bookings",
        "endpoint": "classrooms.department_bookings",
        "icon": "DP",
        "roles": (HOD,),
        "description": "See rooms and events booked by your department's staff.",
    },
    {
        "label": "Hall Booking",
        "endpoint": "hall_booking.index",
        "icon": "HB",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR),
        "description": "Request halls, check availability, and track approvals.",
    },
    {
        "label": "Gate Pass",
        "endpoint": "gate.gate_passes_page",
        "icon": "GP",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT),
        "description": "Request gate passes, approve them, and verify entry and exit.",
    },
    {
        "label": "Faculty Attendance",
        "endpoint": "faculty_attendance.index",
        "icon": "FA",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF),
        "description": "Daily check-in, monthly attendance register, and department presence.",
    },
    {
        "label": "Leave & Permission",
        "endpoint": "faculty_leave.index",
        "icon": "LV",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF),
        "description": "Apply for leave or short permission, assign substitutes, and approve requests.",
    },
    {
        "label": "Profile & Settings",
        "endpoint": "faculty_profile.index",
        "icon": "PS",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF),
        "description": "Manage your faculty profile, cabin, availability, password, and preferences.",
    },
    {
        "label": "Gate Scan",
        "endpoint": "gate.scan",
        "icon": "GS",
        "roles": (SECURITY,),
        "description": "Verify passes and record gate exits and returns.",
    },
    {
        "label": "Gate Activity",
        "endpoint": "gate.activity",
        "icon": "GA",
        "roles": (SECURITY, SUPER_ADMIN, CAMPUS_ADMIN),
        "description": "Review recorded gate exits and returns.",
    },
    {
        "label": "College Events",
        "endpoint": "events.list_events",
        "icon": "EV",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT, EVENT_COORDINATOR),
        "description": "Create and approve events, register, and check in attendees.",
    },
    {
        "label": "My Certificates",
        "endpoint": "events.my_certificates",
        "icon": "CE",
        "roles": (STUDENT,),
        "description": "Download certificates for events you attended.",
    },
            {
        "label": "Complaints",
        "endpoint": "complaints.list_complaints",
        "icon": "CM",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT, MAINTENANCE),
        "description": "Raise complaints with photos and track their resolution.",
    },
    {
        "label": "User Management",
        "endpoint": "users.list_users",
        "icon": "UM",
        "roles": (SUPER_ADMIN,),
        "description": "Create users, assign roles and departments, and reset passwords.",
    },
]


def menu_for(role):
    return [item for item in MENU if role in item["roles"]]