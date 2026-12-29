CSAI_S6_TIMETABLE = {
    "Monday": [
        "Essentials of Effective Communication – Skill",
        "DSE-III: Neuro-Evolutionary Graph Learning",
        "Capstone Project",
        "Deep Learning Systems",
        "Deep Learning Systems – Skill",
        "DSE-II: Applications of AI",
    ],
    "Tuesday": [
        "Essentials of Effective Communication – Skill",
        "DSE-III: Neuro-Evolutionary Graph Learning",
        "Capstone Project",
        "Deep Learning Systems",
        "Deep Learning Systems – Skill",
        "AEC-II: Agentic AI Design Patterns – Skill",
    ],
    "Wednesday": [
        "Essentials of Effective Communication – Skill",
        "DSE-III: Neuro-Evolutionary Graph Learning",
        "Capstone Project",
        "Deep Learning Systems",
        "Deep Learning Systems – Skill",
        "Analytical Reasoning & Problem Solving – II",
    ],
    "Thursday": [
        "Essentials of Effective Communication – Skill",
        "Capstone Project",
        "DSE-II: Applications of AI",
        "Deep Learning Systems",
        "Deep Learning Systems – Skill",
        "AEC-II: Agentic AI Design Patterns – Skill",
    ],
    "Friday": [
        "Essentials of Effective Communication – Skill",
        "Capstone Project",
        "DSE-II: Applications of AI",
        "Deep Learning Systems",
        "Deep Learning Systems – Skill",
        "Analytical Reasoning & Problem Solving – II",
    ],
}

SHIFT_1_LABEL = "Shift 1 (8:30 AM – 1:00 PM)"
SHIFT_2_LABEL = "Shift 2 (1:00 PM – 5:30 PM)"
SHIFT_2_KEYWORDS = (
    "english", "literature", "tamil", "hindi", "french", "sanskrit",
    "psychology", "visual communication", "nutrition", "food service", "arts",
)
SHIFT_1_KEYWORDS = (
    "computer", "artificial intelligence", "cognitive", "data science",
    "commerce", "b.com", "business administration", "b.b.a", "bca",
    "mathematics", "physical education",
)

def _slots_from_subjects(subjects, shift):
    if shift == "CSAI-S6 (6 Hours)":
        times = (
            "8:30 AM – 9:30 AM",
            "9:30 AM – 10:30 AM",
            "10:30 AM – 11:30 AM",
            "11:30 AM – 12:30 PM",
            "12:30 PM – 1:30 PM",
            "1:30 PM – 2:30 PM",
        )
    elif "Shift 1" in shift:
        times = ("8:30 AM – 9:30 AM", "9:30 AM – 10:30 AM", "10:30 AM – 11:30 AM", "11:30 AM – 12:30 PM")
    else:
        times = ("1:00 PM – 2:00 PM", "2:00 PM – 3:00 PM", "3:00 PM – 4:00 PM", "4:00 PM – 5:30 PM")
    return [
        {"period": f"Hour {i + 1}", "subject": subject, "time": times[i]}
        for i, subject in enumerate(subjects)
    ]


def get_department_schedule(dept_name: str, weekday_name: str):
    """Return shift label and hour-wise slots for a department."""
    name_low = (dept_name or "").lower()
    if "artificial intelligence" in name_low or "cs-ai" in name_low:
        subjects = CSAI_S6_TIMETABLE.get(weekday_name, CSAI_S6_TIMETABLE["Monday"])
        return {
            "shift": "B.Sc. CS with AI - Semester 6 (CSAI-S6)",
            "hours": [f"Hour {i + 1}: {subj}" for i, subj in enumerate(subjects)],
            "slots": _slots_from_subjects(subjects, "CSAI-S6 (6 Hours)"),
        }
    is_shift_2 = any(kw in name_low for kw in SHIFT_2_KEYWORDS)
    shift = SHIFT_2_LABEL if is_shift_2 else SHIFT_1_LABEL
    return {
        "shift": shift,
        "hours": [f"Hour {i + 1}" for i in range(4)],
        "slots": _slots_from_subjects([f"Hour {i + 1}" for i in range(4)], shift),
    }
