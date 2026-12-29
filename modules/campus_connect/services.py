"""Campus Connect — Business logic, permissions, audience targeting, ranking & sanitizer."""
from __future__ import annotations

import html
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, OperationFailure
from werkzeug.utils import secure_filename

from database import (
    campus_connect_prefs,
    campus_connect_settings,
    campus_post_audiences,
    campus_post_comments,
    campus_post_likes,
    campus_post_media,
    campus_post_reports,
    campus_post_tags,
    campus_post_views,
    campus_posts,
    campus_saved_posts,
    campus_tags,
    departments,
    events,
    notifications,
    to_oid,
    users,
)
from services.audit import log_action
from services.notifications import create_notification
from services.permissions import (
    CAMPUS_ADMIN,
    EVENT_COORDINATOR,
    FACULTY_STAFF,
    HOD,
    MAINTENANCE,
    SECURITY,
    STUDENT,
    SUPER_ADMIN,
)

ALL_ROLES = (
    SUPER_ADMIN,
    CAMPUS_ADMIN,
    HOD,
    FACULTY_STAFF,
    EVENT_COORDINATOR,
    STUDENT,
    SECURITY,
    MAINTENANCE,
)

ROLE_LABELS = {
    SUPER_ADMIN: "Super Administrator",
    CAMPUS_ADMIN: "Campus Administrator",
    HOD: "Head of Department",
    FACULTY_STAFF: "Faculty / Staff",
    EVENT_COORDINATOR: "Event Coordinator",
    STUDENT: "Student",
    SECURITY: "Security Personnel",
    MAINTENANCE: "Maintenance Staff",
}

DEFAULT_CATEGORIES = [
    "General",
    "Academic",
    "Events",
    "Examination",
    "Holiday",
    "Placement",
    "Workshop",
    "Achievement",
    "Department Update",
    "Emergency",
    "Other",
]

DEFAULT_TAGS = [
    "Announcement",
    "Examination",
    "ComputerScience",
    "Workshop",
    "Holiday",
    "Placement",
    "CollegeEvent",
    "Symposium",
    "Achievement",
    "AcademicUpdate",
]

PRIORITIES = ("NORMAL", "IMPORTANT", "URGENT", "CRITICAL")
PRIORITY_WEIGHT = {"NORMAL": 0, "IMPORTANT": 25, "URGENT": 55, "CRITICAL": 95}
PHOTO_RATIOS = ("original", "1:1", "4:5", "16:9")
REPORT_REASONS = (
    "Inappropriate content",
    "Spam",
    "Misleading information",
    "Harassment",
    "Unrelated content",
    "Other",
)

UPLOAD_ROOT = Path(__file__).resolve().parents[2] / "uploads" / "campus_connect"

IMAGE_SIGNATURES = {
    ".jpg": ("image/jpeg", lambda d: d.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda d: d.startswith(b"\xff\xd8\xff")),
    ".png": ("image/png", lambda d: d.startswith(b"\x89PNG\r\n\x1a\n")),
    ".webp": ("image/webp", lambda d: len(d) >= 12 and d[:4] == b"RIFF" and d[8:12] == b"WEBP"),
    ".gif": ("image/gif", lambda d: d.startswith((b"GIF87a", b"GIF89a"))),
}
VIDEO_SIGNATURES = {
    ".mp4": ("video/mp4", lambda d: len(d) >= 12 and d[4:8] == b"ftyp"),
    ".webm": ("video/webm", lambda d: d.startswith(b"\x1a\x45\xdf\xa3")),
}
DOC_SIGNATURES = {
    ".pdf": ("application/pdf", lambda d: d.startswith(b"%PDF")),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", lambda d: d.startswith(b"PK\x03\x04")),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", lambda d: d.startswith(b"PK\x03\x04")),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", lambda d: d.startswith(b"PK\x03\x04")),
    ".txt": ("text/plain", lambda d: True),
}

DEFAULT_PERMISSIONS = {
    SUPER_ADMIN: {
        "view_feed": True,
        "create_post": True,
        "create_announcement": True,
        "create_event_post": True,
        "target_all_campus": True,
        "target_departments": True,
        "schedule_post": True,
        "upload_attachments": True,
        "like": True,
        "comment": True,
        "share": True,
        "edit_own_post": True,
        "delete_own_post": True,
        "pin_post": True,
        "moderate_posts": True,
        "view_analytics": True,
        "view_viewer_list": True,
        "manage_settings": True,
    },
    CAMPUS_ADMIN: {
        "view_feed": True,
        "create_post": True,
        "create_announcement": True,
        "create_event_post": True,
        "target_all_campus": True,
        "target_departments": True,
        "schedule_post": True,
        "upload_attachments": True,
        "like": True,
        "comment": True,
        "share": True,
        "edit_own_post": True,
        "delete_own_post": True,
        "pin_post": True,
        "moderate_posts": True,
        "view_analytics": True,
        "view_viewer_list": True,
        "manage_settings": True,
    },
    HOD: {
        "view_feed": True,
        "create_post": True,
        "create_announcement": True,
        "create_event_post": True,
        "target_all_campus": False,
        "target_departments": True,
        "schedule_post": True,
        "upload_attachments": True,
        "like": True,
        "comment": True,
        "share": True,
        "edit_own_post": True,
        "delete_own_post": True,
        "pin_post": True,
        "moderate_posts": False,
        "view_analytics": True,
        "view_viewer_list": True,
        "manage_settings": False,
    },
    FACULTY_STAFF: {
        "view_feed": True,
        "create_post": True,
        "create_announcement": True,
        "create_event_post": False,
        "target_all_campus": False,
        "target_departments": True,
        "schedule_post": False,
        "upload_attachments": True,
        "like": True,
        "comment": True,
        "share": True,
        "edit_own_post": True,
        "delete_own_post": True,
        "pin_post": False,
        "moderate_posts": False,
        "view_analytics": True,
        "view_viewer_list": True,
        "manage_settings": False,
    },
    EVENT_COORDINATOR: {
        "view_feed": True,
        "create_post": True,
        "create_announcement": True,
        "create_event_post": True,
        "target_all_campus": True,
        "target_departments": True,
        "schedule_post": True,
        "upload_attachments": True,
        "like": True,
        "comment": True,
        "share": True,
        "edit_own_post": True,
        "delete_own_post": True,
        "pin_post": False,
        "moderate_posts": False,
        "view_analytics": True,
        "view_viewer_list": True,
        "manage_settings": False,
    },
    STUDENT: {
        "view_feed": True,
        "create_post": False,
        "create_announcement": False,
        "create_event_post": False,
        "target_all_campus": False,
        "target_departments": False,
        "schedule_post": False,
        "upload_attachments": False,
        "like": True,
        "comment": True,
        "share": True,
        "edit_own_post": False,
        "delete_own_post": False,
        "pin_post": False,
        "moderate_posts": False,
        "view_analytics": False,
        "view_viewer_list": False,
        "manage_settings": False,
    },
    SECURITY: {
        "view_feed": True,
        "create_post": False,
        "create_announcement": False,
        "create_event_post": False,
        "target_all_campus": False,
        "target_departments": False,
        "schedule_post": False,
        "upload_attachments": False,
        "like": True,
        "comment": True,
        "share": False,
        "edit_own_post": False,
        "delete_own_post": False,
        "pin_post": False,
        "moderate_posts": False,
        "view_analytics": False,
        "view_viewer_list": False,
        "manage_settings": False,
    },
    MAINTENANCE: {
        "view_feed": True,
        "create_post": False,
        "create_announcement": False,
        "create_event_post": False,
        "target_all_campus": False,
        "target_departments": False,
        "schedule_post": False,
        "upload_attachments": False,
        "like": True,
        "comment": True,
        "share": False,
        "edit_own_post": False,
        "delete_own_post": False,
        "pin_post": False,
        "moderate_posts": False,
        "view_analytics": False,
        "view_viewer_list": False,
        "manage_settings": False,
    },
}

DEFAULT_SETTINGS = {
    "_id": "campus_connect",
    "enabled": True,
    "student_viewing": True,
    "faculty_viewing": True,
    "allow_comments": True,
    "allow_replies": True,
    "allow_likes": True,
    "allow_sharing": True,
    "allow_viewer_lists": True,
    "allow_mentions": True,
    "algorithmic_ranking": True,
    "default_sort": "for_you",
    "page_size": 12,
    "max_images_per_post": 8,
    "max_file_size_mb": 10,
    "allow_video": True,
    "archive_expired_announcements": True,
    "categories": list(DEFAULT_CATEGORIES),
    "permissions": DEFAULT_PERMISSIONS,
}

_INDEXES_ENSURED = False


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _safe_index(col, keys, **kwargs):
    try:
        col.create_index(keys, **kwargs)
    except (OperationFailure, DuplicateKeyError):
        pass


def ensure_indexes():
    global _INDEXES_ENSURED
    if _INDEXES_ENSURED:
        return
    _safe_index(campus_posts, [("status", 1), ("is_deleted", 1), ("published_at", -1)])
    _safe_index(campus_posts, [("author_id", 1), ("status", 1), ("created_at", -1)])
    _safe_index(campus_posts, [("post_type", 1), ("priority", 1), ("pinned", -1)])
    _safe_index(campus_posts, [("audience_type", 1), ("status", 1)])
    _safe_index(campus_posts, [("category", 1), ("published_at", -1)])
    _safe_index(campus_posts, [("tags", 1)])
    _safe_index(campus_post_media, [("post_id", 1), ("order", 1)])
    _safe_index(campus_post_audiences, [("post_id", 1), ("scope_type", 1), ("value", 1)], unique=True)
    _safe_index(campus_post_audiences, [("scope_type", 1), ("value", 1)])
    _safe_index(campus_tags, "slug", unique=True)
    _safe_index(campus_post_tags, [("post_id", 1), ("tag_slug", 1)], unique=True)
    _safe_index(campus_post_likes, [("post_id", 1), ("user_id", 1)], unique=True)
    _safe_index(campus_post_comments, [("post_id", 1), ("parent_id", 1), ("created_at", 1)])
    _safe_index(campus_post_views, [("post_id", 1), ("user_id", 1)], unique=True)
    _safe_index(campus_saved_posts, [("user_id", 1), ("post_id", 1)], unique=True)
    _safe_index(campus_post_reports, [("status", 1), ("created_at", -1)])
    _INDEXES_ENSURED = True


def ensure_default_tags():
    now = utcnow()
    for name in DEFAULT_TAGS:
        slug = re.sub(r"[^a-z0-9]+", "", name.lower())
        if not slug:
            continue
        campus_tags.update_one(
            {"slug": slug},
            {"$setOnInsert": {"name": name, "slug": slug, "predefined": True, "usage_count": 0, "created_at": now}},
            upsert=True,
        )


def get_settings() -> dict[str, Any]:
    ensure_indexes()
    doc = campus_connect_settings.find_one({"_id": "campus_connect"})
    if not doc:
        doc = {**DEFAULT_SETTINGS, "updated_at": utcnow()}
        try:
            campus_connect_settings.insert_one(doc)
        except DuplicateKeyError:
            doc = campus_connect_settings.find_one({"_id": "campus_connect"}) or doc
    merged = {**DEFAULT_SETTINGS, **doc}
    perms = {}
    stored_perms = doc.get("permissions") or {}
    for role, defaults in DEFAULT_PERMISSIONS.items():
        perms[role] = {**defaults, **(stored_perms.get(role) or {})}
    # Super admin always retains full management
    for k in DEFAULT_PERMISSIONS[SUPER_ADMIN]:
        perms[SUPER_ADMIN][k] = True
    merged["permissions"] = perms
    if not merged.get("categories"):
        merged["categories"] = list(DEFAULT_CATEGORIES)
    return merged


def update_settings(actor: dict, payload: dict) -> dict[str, Any]:
    current = get_settings()
    updates: dict[str, Any] = {}
    bool_keys = (
        "enabled", "student_viewing", "faculty_viewing", "allow_comments",
        "allow_replies", "allow_likes", "allow_sharing", "allow_viewer_lists",
        "allow_mentions", "algorithmic_ranking", "allow_video",
        "archive_expired_announcements",
    )
    for k in bool_keys:
        if k in payload:
            updates[k] = bool(payload[k])
    if "default_sort" in payload and payload["default_sort"] in ("for_you", "latest"):
        updates["default_sort"] = payload["default_sort"]
    if "page_size" in payload:
        try:
            updates["page_size"] = max(5, min(50, int(payload["page_size"])))
        except (TypeError, ValueError):
            pass
    if "max_images_per_post" in payload:
        try:
            updates["max_images_per_post"] = max(1, min(12, int(payload["max_images_per_post"])))
        except (TypeError, ValueError):
            pass
    if "max_file_size_mb" in payload:
        try:
            updates["max_file_size_mb"] = max(1, min(25, int(payload["max_file_size_mb"])))
        except (TypeError, ValueError):
            pass
    if "categories" in payload and isinstance(payload["categories"], list):
        cats = [str(c).strip()[:50] for c in payload["categories"] if str(c).strip()]
        if cats:
            updates["categories"] = list(dict.fromkeys(cats))[:30]
    if "permissions" in payload and isinstance(payload["permissions"], dict):
        if actor.get("role") not in (SUPER_ADMIN, CAMPUS_ADMIN):
            raise PermissionError("Only administrators can modify permissions.")
        new_perms = current["permissions"]
        for role, role_map in payload["permissions"].items():
            if role not in DEFAULT_PERMISSIONS or not isinstance(role_map, dict):
                continue
            if role == SUPER_ADMIN:
                continue
            for cap, val in role_map.items():
                if cap in DEFAULT_PERMISSIONS[role]:
                    new_perms[role][cap] = bool(val)
        updates["permissions"] = new_perms
    updates["updated_at"] = utcnow()
    updates["updated_by"] = actor["_id"]
    campus_connect_settings.update_one({"_id": "campus_connect"}, {"$set": updates}, upsert=True)
    log_action(actor["_id"], "update_campus_connect_settings", "campus_connect", "campus_connect_settings", None, {"keys": list(updates.keys())})
    return get_settings()


def user_permissions(user: dict, settings: dict | None = None) -> dict[str, bool]:
    settings = settings or get_settings()
    role = user.get("role", STUDENT)
    base = dict(settings["permissions"].get(role, DEFAULT_PERMISSIONS[STUDENT]))
    if not settings.get("enabled", True) and role not in (SUPER_ADMIN, CAMPUS_ADMIN):
        base["view_feed"] = False
    if role == STUDENT and not settings.get("student_viewing", True):
        base["view_feed"] = False
    if role == FACULTY_STAFF and not settings.get("faculty_viewing", True):
        base["view_feed"] = False
    if not settings.get("allow_comments", True):
        base["comment"] = False
    if not settings.get("allow_likes", True):
        base["like"] = False
    if not settings.get("allow_sharing", True):
        base["share"] = False
    if not settings.get("allow_viewer_lists", True) and role not in (SUPER_ADMIN, CAMPUS_ADMIN):
        base["view_viewer_list"] = False
    return base


# ─── Rich-text HTML Sanitizer ──────────────────────────────────────────────────

ALLOWED_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s", "strike",
    "h1", "h2", "h3", "ul", "ol", "li", "blockquote",
    "a", "table", "thead", "tbody", "tr", "th", "td",
    "hr", "code", "pre", "span", "div", "mark", "font",
}
VOID_TAGS = {"br", "hr"}
ALLOWED_ALIGN = {"left", "center", "right", "justify"}


class _SafeHTMLSanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.text_parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        t = tag.lower()
        if t in ("script", "style", "iframe", "object", "embed", "svg"):
            self._skip_depth += 1
            return
        if self._skip_depth or t not in ALLOWED_TAGS:
            return
        attr_dict = dict(attrs)
        safe_attrs: list[str] = []
        if t == "a":
            href = (attr_dict.get("href") or "").strip()
            if href.startswith(("http://", "https://", "mailto:", "/")):
                safe_attrs.append(f'href="{html.escape(href, quote=True)}"')
                safe_attrs.append('target="_blank"')
                safe_attrs.append('rel="noopener noreferrer"')
        style = (attr_dict.get("style") or "").lower()
        style_parts: list[str] = []
        m = re.search(r"text-align\s*:\s*(left|center|right|justify)", style)
        if m and m.group(1) in ALLOWED_ALIGN:
            style_parts.append(f"text-align:{m.group(1)}")
        m_fs = re.search(r"font-size\s*:\s*(12px|14px|16px|18px|22px|26px|small|medium|large|x-large)", style)
        if m_fs:
            style_parts.append(f"font-size:{m_fs.group(1)}")
        m_col = re.search(r"(?:^|;)\s*color\s*:\s*(#[0-9a-f]{3,6}|rgb\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\))", style)
        if m_col:
            style_parts.append(f"color:{m_col.group(1)}")
        m_bg = re.search(r"background-color\s*:\s*(#[0-9a-f]{3,6}|rgba?\([^)]+\))", style)
        if m_bg:
            style_parts.append(f"background-color:{m_bg.group(1)}")
        if style_parts:
            safe_attrs.append(f'style="{";".join(style_parts)}"')
        attr_str = (" " + " ".join(safe_attrs)) if safe_attrs else ""
        self.parts.append(f"<{t}{attr_str}>")

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t in ("script", "style", "iframe", "object", "embed", "svg"):
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth or t not in ALLOWED_TAGS or t in VOID_TAGS:
            return
        self.parts.append(f"</{t}>")
        if t in ("p", "div", "li", "h1", "h2", "h3", "blockquote", "tr"):
            self.text_parts.append(" ")

    def handle_data(self, data: str):
        if self._skip_depth:
            return
        self.parts.append(html.escape(data, quote=False))
        self.text_parts.append(data)


def sanitize_rich_html(raw_html: str) -> tuple[str, str]:
    parser = _SafeHTMLSanitizer()
    parser.feed(raw_html or "")
    parser.close()
    cleaned = "".join(parser.parts).strip()
    plain = re.sub(r"\s+", " ", "".join(parser.text_parts)).strip()
    return cleaned, plain


# ─── Academic Hierarchy & Audience Targeting ──────────────────────────────────

def _user_dept_id(user: dict) -> str:
    return str(user.get("department_id")) if user.get("department_id") else ""


def _user_attr(user: dict, *keys: str) -> str:
    for k in keys:
        val = user.get(k)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def build_audience_tree() -> dict[str, Any]:
    depts = list(departments.find({}).sort("name", 1))
    dept_map = {str(d["_id"]): {"id": str(d["_id"]), "code": d.get("code", ""), "name": d.get("name", ""), "programmes": {}} for d in depts}
    active_users = list(users.find({"is_active": True}, {
        "role": 1, "department_id": 1, "programme": 1, "program": 1,
        "year": 1, "academic_year": 1, "class": 1, "class_name": 1,
        "section": 1, "batch": 1, "student_group": 1,
    }))
    role_counts: dict[str, int] = {r: 0 for r in ALL_ROLES}
    dept_user_counts: dict[str, int] = {k: 0 for k in dept_map}

    for u in active_users:
        r = u.get("role", STUDENT)
        if r in role_counts:
            role_counts[r] += 1
        did = _user_dept_id(u)
        if not did or did not in dept_map:
            continue
        dept_user_counts[did] += 1
        prog = _user_attr(u, "programme", "program") or dept_map[did]["name"]
        year = _user_attr(u, "year", "academic_year") or "General"
        cls = _user_attr(u, "class_name", "class") or "Class I"
        sec = _user_attr(u, "section")

        prog_node = dept_map[did]["programmes"].setdefault(prog, {"name": prog, "years": {}, "count": 0})
        prog_node["count"] += 1
        year_node = prog_node["years"].setdefault(year, {"name": year, "classes": {}, "count": 0})
        year_node["count"] += 1
        cls_node = year_node["classes"].setdefault(cls, {"name": cls, "sections": set(), "count": 0})
        cls_node["count"] += 1
        if sec:
            cls_node["sections"].add(sec)

    dept_list = []
    for did, d in dept_map.items():
        progs_out = []
        for p_name, p_node in sorted(d["programmes"].items()):
            years_out = []
            for y_name, y_node in sorted(p_node["years"].items()):
                classes_out = []
                for c_name, c_node in sorted(y_node["classes"].items()):
                    classes_out.append({
                        "name": c_name,
                        "count": c_node["count"],
                        "sections": sorted(c_node["sections"]),
                    })
                years_out.append({"name": y_name, "count": y_node["count"], "classes": classes_out})
            progs_out.append({"name": p_name, "count": p_node["count"], "years": years_out})
        dept_list.append({
            "id": did,
            "code": d["code"],
            "name": d["name"],
            "count": dept_user_counts.get(did, 0),
            "programmes": progs_out,
        })

    return {
        "college": "SDNB Vaishnav College (COREX Campus)",
        "total_users": len(active_users),
        "roles": [{"role": r, "label": ROLE_LABELS.get(r, r), "count": role_counts.get(r, 0)} for r in ALL_ROLES],
        "departments": dept_list,
    }


def normalize_audience_targets(actor: dict, perms: dict[str, bool], audience_type: str, targets: list[dict] | None) -> tuple[str, list[dict]]:
    if audience_type == "all":
        if not perms.get("target_all_campus"):
            raise PermissionError("You do not have permission to publish to Everyone / All Campus.")
        return "all", [{"scope_type": "all", "value": "all", "label": "Everyone (All Campus)"}]

    if not perms.get("target_departments") and not perms.get("target_all_campus"):
        raise PermissionError("You do not have permission to target audiences.")

    cleaned: list[dict] = []
    seen = set()
    actor_dept = _user_dept_id(actor)
    for item in (targets or []):
        if not isinstance(item, dict):
            continue
        scope = str(item.get("scope_type") or "").strip()
        val = str(item.get("value") or "").strip()
        label = str(item.get("label") or val).strip()[:120]
        dept_id = str(item.get("department_id") or "").strip()
        if scope not in ("department", "programme", "year", "class", "section", "role"):
            continue
        if not val:
            continue
        if not perms.get("target_all_campus") and actor.get("role") in (HOD, FACULTY_STAFF):
            # Faculty / HOD without all-campus permission are scoped to their own department
            if scope == "department" and actor_dept and val != actor_dept:
                raise PermissionError("You can only target your own department.")
            if scope in ("programme", "year", "class", "section") and actor_dept and dept_id and dept_id != actor_dept:
                raise PermissionError("You can only target classes within your own department.")
        key = (scope, val, dept_id)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append({"scope_type": scope, "value": val, "label": label, "department_id": dept_id or None})

    if not cleaned:
        if actor_dept:
            dept_doc = departments.find_one({"_id": to_oid(actor_dept)}, {"name": 1})
            cleaned.append({
                "scope_type": "department",
                "value": actor_dept,
                "label": (dept_doc or {}).get("name", "My Department"),
                "department_id": actor_dept,
            })
        else:
            raise ValueError("Select at least one target audience group.")
    return "selected", cleaned


def _user_matches_target(user: dict, target: dict) -> bool:
    scope = target.get("scope_type")
    val = str(target.get("value") or "")
    t_dept = str(target.get("department_id") or "")
    u_dept = _user_dept_id(user)
    if scope == "all":
        return True
    if scope == "role":
        return user.get("role") == val
    if scope == "department":
        return u_dept == val
    if t_dept and u_dept != t_dept:
        return False
    if scope == "programme":
        dept_doc = departments.find_one({"_id": user.get("department_id")}, {"name": 1}) if user.get("department_id") else None
        prog = _user_attr(user, "programme", "program") or (dept_doc or {}).get("name", "")
        return prog == val
    if scope == "year":
        return (_user_attr(user, "year", "academic_year") or "General") == val
    if scope == "class":
        return (_user_attr(user, "class_name", "class") or "Class I") == val
    if scope == "section":
        return _user_attr(user, "section") == val
    return False


def preview_audience_recipients(audience_type: str, targets: list[dict]) -> dict[str, Any]:
    active_users = list(users.find({"is_active": True}, {
        "_id": 1, "role": 1, "department_id": 1, "programme": 1, "program": 1,
        "year": 1, "academic_year": 1, "class": 1, "class_name": 1, "section": 1,
    }))
    if audience_type == "all":
        return {"count": len(active_users), "summary": "Everyone (All Campus)"}
    matched_ids = set()
    for u in active_users:
        if any(_user_matches_target(u, t) for t in targets):
            matched_ids.add(str(u["_id"]))
    return {"count": len(matched_ids), "summary": ", ".join(t.get("label", t.get("value", "")) for t in targets[:6])}


def user_can_view_post(user: dict, post: dict) -> bool:
    if post.get("is_deleted"):
        return False
    uid = str(user["_id"])
    role = user.get("role", STUDENT)
    is_author = str(post.get("author_id")) == uid
    status = post.get("status", "published")

    if status == "draft":
        return is_author
    if status == "scheduled":
        sched = post.get("scheduled_for")
        if isinstance(sched, datetime):
            if sched.tzinfo is None:
                sched = sched.replace(tzinfo=timezone.utc)
            if sched > utcnow() and not is_author and role not in (SUPER_ADMIN, CAMPUS_ADMIN):
                return False
    if status in ("hidden", "removed"):
        return is_author or role in (SUPER_ADMIN, CAMPUS_ADMIN)

    if is_author or role in (SUPER_ADMIN, CAMPUS_ADMIN):
        return True
    if post.get("audience_type", "all") == "all":
        return True
    targets = post.get("audience_targets") or []
    return any(_user_matches_target(user, t) for t in targets)


# ─── Media Upload & Validation ────────────────────────────────────────────────

def save_uploaded_media(actor: dict, file_storage, settings: dict) -> dict[str, Any]:
    if not file_storage or not file_storage.filename:
        raise ValueError("Choose a file to upload.")
    original = secure_filename(Path(file_storage.filename).name)
    ext = Path(original).suffix.lower()
    max_bytes = int(settings.get("max_file_size_mb", 10)) * 1024 * 1024

    kind = None
    spec = None
    if ext in IMAGE_SIGNATURES:
        kind = "image"
        spec = IMAGE_SIGNATURES[ext]
    elif ext in VIDEO_SIGNATURES:
        if not settings.get("allow_video", True):
            raise ValueError("Video uploads are disabled by the administrator.")
        kind = "video"
        spec = VIDEO_SIGNATURES[ext]
    elif ext in DOC_SIGNATURES:
        kind = "document"
        spec = DOC_SIGNATURES[ext]
    else:
        raise ValueError(f"Unsupported file type '{ext}'. Allowed: images, videos, PDF, Office docs, TXT.")

    data = file_storage.stream.read(max_bytes + 1)
    if not data or len(data) > max_bytes:
        raise ValueError(f"File must be under {settings.get('max_file_size_mb', 10)} MB.")
    mime, sig_fn = spec
    if not sig_fn(data):
        raise ValueError("File contents do not match its extension.")

    media_id = ObjectId()
    rel = Path(str(actor["_id"])) / f"{uuid.uuid4().hex}{ext}"
    abs_path = UPLOAD_ROOT / rel
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_bytes(data)

    doc = {
        "_id": media_id,
        "post_id": None,
        "uploader_id": actor["_id"],
        "kind": kind,
        "file_path": rel.as_posix(),
        "original_name": original,
        "mime_type": mime,
        "size_bytes": len(data),
        "order": 0,
        "created_at": utcnow(),
    }
    campus_post_media.insert_one(doc)
    return {
        "id": str(media_id),
        "kind": kind,
        "original_name": original,
        "mime_type": mime,
        "size_bytes": len(data),
        "url": f"/campus-connect/media/{media_id}",
    }


# ─── Post Serialization & Hybrid Feed Ranking ─────────────────────────────────

def _rank_score(post: dict, user: dict) -> float:
    now = utcnow()
    pub = post.get("published_at") or post.get("created_at") or now
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=timezone.utc)
    age_hours = max(0.0, (now - pub).total_seconds() / 3600.0)

    score = 0.0
    if post.get("pinned"):
        score += 120.0
    if post.get("post_type") == "ANNOUNCEMENT":
        score += 20.0 + PRIORITY_WEIGHT.get(post.get("priority", "NORMAL"), 0)

    u_dept = _user_dept_id(user)
    if u_dept and str(post.get("author_department_id") or "") == u_dept:
        score += 14.0
    for t in (post.get("audience_targets") or []):
        if t.get("scope_type") in ("class", "section", "year", "department") and _user_matches_target(user, t):
            score += 16.0
            break
    if post.get("category") in ("Examination", "Academic", "Emergency"):
        score += 12.0
    if post.get("event_id") or post.get("event_details"):
        score += 8.0

    likes = int(post.get("likes_count", 0))
    comments = int(post.get("comments_count", 0))
    engagement = math.log1p(likes + comments * 1.5) * 4.0
    recency = 48.0 / (1.0 + age_hours / 18.0)
    return score + engagement + recency


def enrich_posts(posts: list[dict], viewer: dict, perms: dict[str, bool]) -> list[dict]:
    if not posts:
        return []
    post_ids = [p["_id"] for p in posts]
    author_ids = list({p["author_id"] for p in posts if p.get("author_id")})
    dept_ids = list({p["author_department_id"] for p in posts if p.get("author_department_id")})

    authors = {
        str(u["_id"]): u
        for u in users.find({"_id": {"$in": author_ids}}, {"name": 1, "role": 1, "department_id": 1, "designation": 1})
    } if author_ids else {}
    depts = {
        str(d["_id"]): d.get("name", "")
        for d in departments.find({"_id": {"$in": dept_ids}}, {"name": 1})
    } if dept_ids else {}

    media_by_post: dict[str, list[dict]] = {}
    for m in campus_post_media.find({"post_id": {"$in": post_ids}}).sort("order", 1):
        pid = str(m["post_id"])
        media_by_post.setdefault(pid, []).append({
            "id": str(m["_id"]),
            "kind": m.get("kind", "image"),
            "original_name": m.get("original_name", "attachment"),
            "mime_type": m.get("mime_type", ""),
            "size_bytes": m.get("size_bytes", 0),
            "url": f"/campus-connect/media/{m['_id']}",
        })

    liked_set = {
        str(r["post_id"])
        for r in campus_post_likes.find({"post_id": {"$in": post_ids}, "user_id": viewer["_id"]}, {"post_id": 1})
    }
    saved_set = {
        str(r["post_id"])
        for r in campus_saved_posts.find({"post_id": {"$in": post_ids}, "user_id": viewer["_id"]}, {"post_id": 1})
    }

    out = []
    viewer_id = str(viewer["_id"])
    for p in posts:
        pid = str(p["_id"])
        author = authors.get(str(p.get("author_id")), {})
        a_role = author.get("role", "")
        a_dept_id = str(p.get("author_department_id") or author.get("department_id") or "")
        is_author = str(p.get("author_id")) == viewer_id
        can_mod = perms.get("moderate_posts", False)
        pub_at = p.get("published_at") or p.get("created_at")

        out.append({
            "id": pid,
            "post_type": p.get("post_type", "POST"),
            "title": p.get("title", ""),
            "content_html": p.get("content_html", ""),
            "content_text": p.get("content_text", ""),
            "category": p.get("category", "General"),
            "priority": p.get("priority", "NORMAL"),
            "pinned": bool(p.get("pinned", False)),
            "status": p.get("status", "published"),
            "photo_ratio": p.get("photo_ratio", "original"),
            "tags": p.get("tags", []),
            "audience_type": p.get("audience_type", "all"),
            "audience_targets": p.get("audience_targets", []),
            "audience_count": p.get("audience_count", 0),
            "event_id": str(p["event_id"]) if p.get("event_id") else None,
            "event_details": p.get("event_details"),
            "media": media_by_post.get(pid, []),
            "author": {
                "id": str(p.get("author_id", "")),
                "name": author.get("name", "COREX Member"),
                "designation": author.get("designation") or ROLE_LABELS.get(a_role, "Member"),
                "role": a_role,
                "department": depts.get(a_dept_id, ""),
                "verified": a_role in (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR),
            },
            "likes_count": int(p.get("likes_count", 0)),
            "comments_count": int(p.get("comments_count", 0)),
            "views_count": int(p.get("views_count", 0)),
            "unique_views_count": int(p.get("unique_views_count", 0)),
            "shares_count": int(p.get("shares_count", 0)),
            "liked": pid in liked_set,
            "saved": pid in saved_set,
            "can_edit": (is_author and perms.get("edit_own_post", False)) or can_mod,
            "can_delete": (is_author and perms.get("delete_own_post", False)) or can_mod,
            "can_pin": perms.get("pin_post", False),
            "can_view_viewers": is_author or perms.get("view_viewer_list", False),
            "published_at": pub_at.isoformat() if isinstance(pub_at, datetime) else None,
            "expires_at": p["expires_at"].isoformat() if isinstance(p.get("expires_at"), datetime) else None,
            "scheduled_for": p["scheduled_for"].isoformat() if isinstance(p.get("scheduled_for"), datetime) else None,
        })
    return out


def publish_due_scheduled_posts():
    now = utcnow()
    due = list(campus_posts.find({
        "status": "scheduled",
        "is_deleted": {"$ne": True},
        "scheduled_for": {"$lte": now},
    }).limit(50))
    for p in due:
        res = campus_posts.update_one(
            {"_id": p["_id"], "status": "scheduled"},
            {"$set": {"status": "published", "published_at": now, "updated_at": now}},
        )
        if res.modified_count == 1:
            notify_targeted_users(p)


def notify_targeted_users(post: dict):
    now = utcnow()
    post_id = post["_id"]
    author_id = str(post.get("author_id", ""))
    is_ann = post.get("post_type") == "ANNOUNCEMENT"
    prio = post.get("priority", "NORMAL")
    # Only notify all-campus on Announcements (or urgent/important posts) to avoid notification spam
    if post.get("audience_type") == "all" and not is_ann and prio == "NORMAL":
        return

    title = (
        f"[{prio}] {post.get('title') or 'New Campus Announcement'}"
        if is_ann and prio != "NORMAL"
        else (post.get("title") or "New Campus Connect post")
    )[:120]
    msg = (post.get("content_text") or "")[:140] or "Open Campus Connect to view details."
    target_url = f"/campus-connect/?post={post_id}"

    active_users = users.find({"is_active": True}, {
        "_id": 1, "role": 1, "department_id": 1, "programme": 1, "program": 1,
        "year": 1, "academic_year": 1, "class": 1, "class_name": 1, "section": 1,
    })
    prefs_map = {
        str(pr["user_id"]): pr
        for pr in campus_connect_prefs.find({}, {"user_id": 1, "mute_general": 1})
    }
    count = 0
    for u in active_users:
        if str(u["_id"]) == author_id:
            continue
        if post.get("audience_type") != "all" and not any(_user_matches_target(u, t) for t in (post.get("audience_targets") or [])):
            continue
        pref = prefs_map.get(str(u["_id"]), {})
        if pref.get("mute_general") and prio == "NORMAL":
            continue
        create_notification(u["_id"], title, msg, "campus_connect", reference_id=post_id, target_url=target_url)
        count += 1
        if count >= 500:
            break
    campus_posts.update_one({"_id": post_id}, {"$set": {"notified_at": now}})
