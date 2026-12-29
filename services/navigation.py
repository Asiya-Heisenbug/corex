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
        "label": "Latecomer Management",
        "endpoint": "latecomers.list_latecomers",
        "icon": "LT",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, SECURITY),
        "description": "Record late arrivals, track ID cards, and view repeat latecomers.",
    },
    {
        "label": "My Latecomer Record",
        "endpoint": "student_latecomers.my_record",
        "icon": "LT",
        "roles": (STUDENT,),
        "description": "View your own late arrival history.",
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
        "label": "Faculty Password Reset",
        "endpoint": "users.faculty_password_reset",
        "icon": "PW",
        "roles": (HOD,),
        "description": "Issue a one-time temporary password to faculty in your department.",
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
        "label": "Campus Connect",
        "endpoint": "connect.feed",
        "icon": "CC",
        "roles": ALL_ROLES,
        "description": "Campus announcements, department updates, and social feed.",
    },
    {
        "label": "Academic Calendar",
        "endpoint": "calendar.index",
        "icon": "CA",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, STUDENT),
        "description": "Monthly and yearly holidays, exams, deadlines, and campus events.",
    },
    {
        "label": "Leave & Permission",
        "endpoint": "leave.index",
        "icon": "LV",
        "roles": ALL_ROLES,
        "description": "Apply for Leave, OD, CL, Off Duty, or short-duration permission.",
    },
    {
        "label": "Attendance",
        "endpoint": "attendance.index",
        "icon": "AT",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, STUDENT),
        "description": "Daily attendance, percentage tracking, analytics, and corrections.",
    },
    {
        "label": "Reports & Analytics",
        "endpoint": "reports.index",
        "icon": "RA",
        "roles": (SUPER_ADMIN, CAMPUS_ADMIN, HOD, EVENT_COORDINATOR, FACULTY_STAFF),
        "description": "Monthly and yearly campus reports, engagement, and exports.",
    },
    {
        "label": "Profile & Settings",
        "endpoint": "profile.settings",
        "icon": "PF",
        "roles": ALL_ROLES,
        "description": "Manage your account details, password, and notification preferences.",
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