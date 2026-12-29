"""Campus Connect — Flask Blueprint & API Endpoints."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from bson import ObjectId
from flask import Blueprint, abort, g, jsonify, render_template, request, send_file
from pymongo.errors import DuplicateKeyError

from database import (
    campus_connect_prefs,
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
    roles_required,
)

from . import services

campus_connect_bp = Blueprint("campus_connect", __name__, url_prefix="/campus-connect")

ALL_ROLES = services.ALL_ROLES


def _oid_or_400(val):
    try:
        res = to_oid(val)
    except ValueError:
        abort(400)
    if res is None:
        abort(400)
    return res


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not str(raw).strip():
        return None
    s = str(raw).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _clean_tags(raw_tags) -> list[str]:
    if not isinstance(raw_tags, list):
        return []
    out = []
    seen = set()
    for t in raw_tags:
        clean = re.sub(r"[^A-Za-z0-9_]", "", str(t or "").lstrip("#").strip())[:40]
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)
    return out[:15]


@campus_connect_bp.route("/")
@roles_required(*ALL_ROLES)
def index():
    user = g.current_user
    settings = services.get_settings()
    services.ensure_default_tags()
    perms = services.user_permissions(user, settings)
    if not perms.get("view_feed"):
        abort(403)
    dept_doc = departments.find_one({"_id": user.get("department_id")}, {"name": 1}) if user.get("department_id") else None
    return render_template(
        "modules/campus_connect.html",
        user=user,
        user_department=(dept_doc or {}).get("name", ""),
        role_label=services.ROLE_LABELS.get(user.get("role", ""), user.get("role", "")),
        perms=perms,
        settings={k: v for k, v in settings.items() if k != "permissions"},
        all_roles=services.ALL_ROLES,
        role_labels=services.ROLE_LABELS,
        role_permissions=settings["permissions"],
        report_reasons=services.REPORT_REASONS,
        initial_post_id=request.args.get("post", "").strip(),
        initial_view=request.args.get("view", "feed").strip(),
    )


# ─── Feed & Search ────────────────────────────────────────────────────────────

@campus_connect_bp.route("/api/feed", methods=["GET"])
@roles_required(*ALL_ROLES)
def get_feed():
    user = g.current_user
    settings = services.get_settings()
    perms = services.user_permissions(user, settings)
    if not perms.get("view_feed"):
        return jsonify({"error": "Campus Connect is currently disabled for your account."}), 403

    services.publish_due_scheduled_posts()
    now = services.utcnow()
    tab = request.args.get("tab", "for_you").strip().lower()
    category = request.args.get("category", "").strip()
    tag = request.args.get("tag", "").strip().lstrip("#")
    q = request.args.get("q", "").strip()[:120]
    dept_filter = request.args.get("department_id", "").strip()
    post_type = request.args.get("post_type", "").strip().upper()
    date_from = _parse_iso_dt(request.args.get("date_from"))
    date_to = _parse_iso_dt(request.args.get("date_to"))

    try:
        page = max(1, int(request.args.get("page", 1)))
        page_size = max(5, min(30, int(request.args.get("page_size", settings.get("page_size", 12)))))
    except ValueError:
        page, page_size = 1, 12

    query: dict = {
        "status": "published",
        "is_deleted": {"$ne": True},
    }
    if settings.get("archive_expired_announcements", True):
        query["$or"] = [
            {"expires_at": None},
            {"expires_at": {"$exists": False}},
            {"expires_at": {"$gt": now}},
        ]

    if tab == "announcements":
        query["post_type"] = "ANNOUNCEMENT"
    elif tab == "events":
        query["$and"] = query.get("$and", []) + [
            {"$or": [{"category": "Events"}, {"event_id": {"$ne": None}}, {"event_details": {"$ne": None}}]}
        ]
    elif tab == "academic":
        query["category"] = {"$in": ["Academic", "Examination", "Workshop"]}
    elif tab == "department" and user.get("department_id"):
        query["$and"] = query.get("$and", []) + [
            {"$or": [
                {"author_department_id": user["department_id"]},
                {"audience_targets.value": str(user["department_id"])},
                {"audience_targets.department_id": str(user["department_id"])},
            ]}
        ]
    elif tab == "class" and user.get("department_id"):
        query["$and"] = query.get("$and", []) + [
            {"$or": [
                {"audience_targets.scope_type": {"$in": ["class", "section", "year"]}},
                {"author_department_id": user["department_id"]},
            ]}
        ]

    if category:
        query["category"] = category
    if post_type in ("POST", "ANNOUNCEMENT"):
        query["post_type"] = post_type
    if tag:
        query["tags"] = {"$regex": f"^{re.escape(tag)}$", "$options": "i"}
    if dept_filter:
        query["author_department_id"] = _oid_or_400(dept_filter)
    if date_from or date_to:
        pub_range = {}
        if date_from:
            pub_range["$gte"] = date_from
        if date_to:
            pub_range["$lte"] = date_to
        query["published_at"] = pub_range
    if q:
        pat = {"$regex": re.escape(q), "$options": "i"}
        matched_authors = [u["_id"] for u in users.find({"name": pat}, {"_id": 1}).limit(50)]
        query["$and"] = query.get("$and", []) + [
            {"$or": [
                {"title": pat},
                {"content_text": pat},
                {"category": pat},
                {"tags": pat},
                {"event_details.name": pat},
                {"author_id": {"$in": matched_authors}},
            ]}
        ]

    candidates = list(campus_posts.find(query).sort([("pinned", -1), ("published_at", -1)]).limit(300))
    visible = [p for p in candidates if services.user_can_view_post(user, p)]

    use_ranking = settings.get("algorithmic_ranking", True) and tab not in ("latest",)
    if use_ranking:
        visible.sort(key=lambda p: (bool(p.get("pinned")), services._rank_score(p, user)), reverse=True)
    else:
        visible.sort(key=lambda p: (bool(p.get("pinned")), p.get("published_at") or p.get("created_at") or now), reverse=True)

    total = len(visible)
    start = (page - 1) * page_size
    page_items = visible[start:start + page_size]

    return jsonify({
        "items": services.enrich_posts(page_items, user, perms),
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": start + page_size < total,
    })


@campus_connect_bp.route("/api/highlights", methods=["GET"])
@roles_required(*ALL_ROLES)
def get_highlights():
    """Sidebar highlights: pinned/important announcements + upcoming approved events."""
    user = g.current_user
    settings = services.get_settings()
    perms = services.user_permissions(user, settings)
    if not perms.get("view_feed"):
        abort(403)
    now = services.utcnow()
    ann_candidates = list(campus_posts.find({
        "status": "published",
        "is_deleted": {"$ne": True},
        "post_type": "ANNOUNCEMENT",
        "$or": [{"expires_at": None}, {"expires_at": {"$exists": False}}, {"expires_at": {"$gt": now}}],
    }).sort([("pinned", -1), ("published_at", -1)]).limit(30))
    announcements = [p for p in ann_candidates if services.user_can_view_post(user, p)][:5]

    upcoming_events = []
    for ev in events.find({"status": "approved", "end_at": {"$gt": now}}, {"title": 1, "start_at": 1, "venue_code": 1}).sort("start_at", 1).limit(5):
        upcoming_events.append({
            "id": str(ev["_id"]),
            "title": ev.get("title", ""),
            "start_at": ev["start_at"].isoformat() if ev.get("start_at") else None,
            "venue": ev.get("venue_code") or "Campus",
            "url": f"/events/{ev['_id']}",
        })
    tags = list(campus_tags.find({}, {"name": 1, "slug": 1, "usage_count": 1}).sort("usage_count", -1).limit(16))
    return jsonify({
        "announcements": services.enrich_posts(announcements, user, perms),
        "upcoming_events": upcoming_events,
        "tags": [{"name": t["name"], "slug": t["slug"], "count": t.get("usage_count", 0)} for t in tags],
    })


# ─── Post CRUD, Drafts, Pinning & Archiving ───────────────────────────────────

@campus_connect_bp.route("/api/posts", methods=["POST"])
@roles_required(*ALL_ROLES)
def create_post():
    user = g.current_user
    settings = services.get_settings()
    perms = services.user_permissions(user, settings)
    data = request.get_json(silent=True) or {}

    post_type = str(data.get("post_type") or "POST").strip().upper()
    if post_type not in ("POST", "ANNOUNCEMENT"):
        return jsonify({"error": "Invalid post type."}), 400
    if post_type == "ANNOUNCEMENT":
        if not perms.get("create_announcement"):
            return jsonify({"error": "You do not have permission to create announcements."}), 403
    elif not perms.get("create_post"):
        return jsonify({"error": "You do not have permission to create posts."}), 403

    category = str(data.get("category") or "General").strip()[:50]
    if category == "Events" and not perms.get("create_event_post") and not perms.get("create_post"):
        return jsonify({"error": "You do not have permission to publish event posts."}), 403

    title = str(data.get("title") or "").strip()[:180]
    if post_type == "ANNOUNCEMENT" and len(title) < 3:
        return jsonify({"error": "Announcements require a title (at least 3 characters)."}), 400

    content_html, content_text = services.sanitize_rich_html(str(data.get("content_html") or ""))
    if not content_text and not data.get("media_ids"):
        return jsonify({"error": "Add post content or at least one attachment."}), 400

    priority = str(data.get("priority") or "NORMAL").strip().upper()
    if priority not in services.PRIORITIES:
        priority = "NORMAL"
    photo_ratio = str(data.get("photo_ratio") or "original").strip()
    if photo_ratio not in services.PHOTO_RATIOS:
        photo_ratio = "original"

    requested_status = str(data.get("status") or "published").strip().lower()
    if requested_status not in ("published", "draft", "scheduled"):
        requested_status = "published"
    scheduled_for = _parse_iso_dt(data.get("scheduled_for"))
    if requested_status == "scheduled":
        if not perms.get("schedule_post"):
            return jsonify({"error": "You do not have permission to schedule posts."}), 403
        if not scheduled_for or scheduled_for <= services.utcnow():
            return jsonify({"error": "Choose a future date and time for scheduled posts."}), 400

    expires_at = _parse_iso_dt(data.get("expires_at"))
    pinned = bool(data.get("pinned", False)) and perms.get("pin_post", False)

    try:
        audience_type, audience_targets = services.normalize_audience_targets(
            user, perms, str(data.get("audience_type") or "selected"), data.get("audience_targets")
        )
    except (PermissionError, ValueError) as exc:
        code = 403 if isinstance(exc, PermissionError) else 400
        return jsonify({"error": str(exc)}), code

    tags = _clean_tags(data.get("tags"))
    media_ids = []
    for mid in (data.get("media_ids") or []):
        try:
            media_ids.append(to_oid(mid))
        except ValueError:
            pass

    event_id = None
    if data.get("event_id"):
        try:
            ev_oid = to_oid(data["event_id"])
            if events.find_one({"_id": ev_oid}, {"_id": 1}):
                event_id = ev_oid
        except ValueError:
            pass

    event_details = None
    if isinstance(data.get("event_details"), dict) and any(str(v or "").strip() for v in data["event_details"].values()):
        ed = data["event_details"]
        event_details = {
            "name": str(ed.get("name") or "")[:140].strip(),
            "date": str(ed.get("date") or "")[:40].strip(),
            "start_time": str(ed.get("start_time") or "")[:20].strip(),
            "end_time": str(ed.get("end_time") or "")[:20].strip(),
            "venue": str(ed.get("venue") or "")[:120].strip(),
            "registration_link": str(ed.get("registration_link") or "")[:300].strip(),
            "contact": str(ed.get("contact") or "")[:120].strip(),
        }

    preview = services.preview_audience_recipients(audience_type, audience_targets)
    now = services.utcnow()
    post_id = ObjectId()
    post_doc = {
        "_id": post_id,
        "author_id": user["_id"],
        "author_department_id": user.get("department_id"),
        "post_type": post_type,
        "title": title,
        "content_html": content_html,
        "content_text": content_text,
        "category": category,
        "priority": priority,
        "pinned": pinned,
        "status": requested_status,
        "photo_ratio": photo_ratio,
        "tags": tags,
        "audience_type": audience_type,
        "audience_targets": audience_targets,
        "audience_count": preview["count"],
        "event_id": event_id,
        "event_details": event_details,
        "likes_count": 0,
        "comments_count": 0,
        "views_count": 0,
        "unique_views_count": 0,
        "shares_count": 0,
        "is_deleted": False,
        "scheduled_for": scheduled_for,
        "expires_at": expires_at,
        "published_at": now if requested_status == "published" else None,
        "created_at": now,
        "updated_at": now,
    }
    campus_posts.insert_one(post_doc)

    # Link media, audience rows & tag counts
    for idx, m_oid in enumerate(media_ids):
        campus_post_media.update_one(
            {"_id": m_oid, "uploader_id": user["_id"], "post_id": None},
            {"$set": {"post_id": post_id, "order": idx}},
        )
    for t in audience_targets:
        campus_post_audiences.update_one(
            {"post_id": post_id, "scope_type": t["scope_type"], "value": t["value"]},
            {"$set": {"label": t.get("label", ""), "department_id": t.get("department_id")}},
            upsert=True,
        )
    for tag_name in tags:
        slug = tag_name.lower()
        campus_tags.update_one(
            {"slug": slug},
            {"$setOnInsert": {"name": tag_name, "slug": slug, "predefined": False, "created_at": now}, "$inc": {"usage_count": 1}},
            upsert=True,
        )
        campus_post_tags.update_one({"post_id": post_id, "tag_slug": slug}, {"$set": {"name": tag_name}}, upsert=True)

    log_action(user["_id"], "create_campus_post", "campus_connect", "campus_posts", post_id, {"post_type": post_type, "status": requested_status})
    if requested_status == "published":
        services.notify_targeted_users(post_doc)

    enriched = services.enrich_posts([post_doc], user, perms)[0]
    return jsonify({"post": enriched}), 201


@campus_connect_bp.route("/api/posts/<post_id>", methods=["GET", "PUT", "DELETE"])
@roles_required(*ALL_ROLES)
def post_detail(post_id):
    user = g.current_user
    settings = services.get_settings()
    perms = services.user_permissions(user, settings)
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found or restricted."}), 404

    if request.method == "GET":
        return jsonify({"post": services.enrich_posts([post], user, perms)[0]})

    is_author = str(post.get("author_id")) == str(user["_id"])
    can_mod = perms.get("moderate_posts", False)

    if request.method == "DELETE":
        if not ((is_author and perms.get("delete_own_post")) or can_mod):
            return jsonify({"error": "Permission denied."}), 403
        campus_posts.update_one({"_id": pid}, {"$set": {"is_deleted": True, "updated_at": services.utcnow()}})
        log_action(user["_id"], "delete_campus_post", "campus_connect", "campus_posts", pid)
        return jsonify({"deleted": True})

    # PUT update
    if not ((is_author and perms.get("edit_own_post")) or can_mod):
        return jsonify({"error": "Permission denied."}), 403
    data = request.get_json(silent=True) or {}
    updates: dict = {"updated_at": services.utcnow()}
    if "title" in data:
        updates["title"] = str(data["title"] or "").strip()[:180]
    if "content_html" in data:
        ch, ct = services.sanitize_rich_html(str(data["content_html"] or ""))
        updates["content_html"] = ch
        updates["content_text"] = ct
    if "category" in data:
        updates["category"] = str(data["category"] or "General").strip()[:50]
    if "priority" in data and str(data["priority"]).upper() in services.PRIORITIES:
        updates["priority"] = str(data["priority"]).upper()
    if "photo_ratio" in data and data["photo_ratio"] in services.PHOTO_RATIOS:
        updates["photo_ratio"] = data["photo_ratio"]
    if "tags" in data:
        updates["tags"] = _clean_tags(data["tags"])
    if "pinned" in data and perms.get("pin_post"):
        updates["pinned"] = bool(data["pinned"])
    if "status" in data and data["status"] in ("published", "draft", "archived"):
        updates["status"] = data["status"]
        if data["status"] == "published" and not post.get("published_at"):
            updates["published_at"] = services.utcnow()
    campus_posts.update_one({"_id": pid}, {"$set": updates})
    updated = campus_posts.find_one({"_id": pid})
    log_action(user["_id"], "edit_campus_post", "campus_connect", "campus_posts", pid)
    return jsonify({"post": services.enrich_posts([updated], user, perms)[0]})


@campus_connect_bp.route("/api/posts/<post_id>/pin", methods=["POST"])
@roles_required(*ALL_ROLES)
def toggle_pin(post_id):
    user = g.current_user
    perms = services.user_permissions(user)
    if not perms.get("pin_post"):
        return jsonify({"error": "Permission denied."}), 403
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid, "is_deleted": {"$ne": True}})
    if not post:
        abort(404)
    next_pin = not bool(post.get("pinned", False))
    campus_posts.update_one({"_id": pid}, {"$set": {"pinned": next_pin, "updated_at": services.utcnow()}})
    log_action(user["_id"], "pin_campus_post" if next_pin else "unpin_campus_post", "campus_connect", "campus_posts", pid)
    return jsonify({"pinned": next_pin})


# ─── Media Upload & Secure Serving ────────────────────────────────────────────

@campus_connect_bp.route("/api/media", methods=["POST"])
@roles_required(*ALL_ROLES)
def upload_media():
    user = g.current_user
    settings = services.get_settings()
    perms = services.user_permissions(user, settings)
    if not perms.get("upload_attachments") and not perms.get("create_post"):
        return jsonify({"error": "You do not have permission to upload attachments."}), 403
    file = request.files.get("file")
    try:
        item = services.save_uploaded_media(user, file, settings)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"media": item}), 201


@campus_connect_bp.route("/media/<media_id>")
@roles_required(*ALL_ROLES)
def serve_media(media_id):
    mid = _oid_or_400(media_id)
    media = campus_post_media.find_one({"_id": mid})
    if not media:
        abort(404)
    user = g.current_user
    if media.get("post_id"):
        post = campus_posts.find_one({"_id": media["post_id"]})
        if not post or not services.user_can_view_post(user, post):
            abort(404)
    elif str(media.get("uploader_id")) != str(user["_id"]):
        abort(404)

    root = services.UPLOAD_ROOT.resolve()
    path = (root / media.get("file_path", "")).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        abort(404)
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype=media.get("mime_type"), conditional=True)


# ─── Likes, Comments, Views, Bookmarks & Sharing ──────────────────────────────

@campus_connect_bp.route("/api/posts/<post_id>/like", methods=["POST"])
@roles_required(*ALL_ROLES)
def toggle_like(post_id):
    user = g.current_user
    perms = services.user_permissions(user)
    if not perms.get("like"):
        return jsonify({"error": "Likes are disabled."}), 403
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404

    existing = campus_post_likes.find_one({"post_id": pid, "user_id": user["_id"]})
    if existing:
        campus_post_likes.delete_one({"_id": existing["_id"]})
        liked = False
    else:
        try:
            campus_post_likes.insert_one({"post_id": pid, "user_id": user["_id"], "created_at": services.utcnow()})
            liked = True
        except DuplicateKeyError:
            liked = True
    count = campus_post_likes.count_documents({"post_id": pid})
    campus_posts.update_one({"_id": pid}, {"$set": {"likes_count": count}})
    return jsonify({"liked": liked, "likes_count": count})


@campus_connect_bp.route("/api/posts/<post_id>/likes", methods=["GET"])
@roles_required(*ALL_ROLES)
def get_likes(post_id):
    user = g.current_user
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404
    rows = list(campus_post_likes.find({"post_id": pid}).sort("created_at", -1).limit(100))
    uids = [r["user_id"] for r in rows]
    people = {str(u["_id"]): u for u in users.find({"_id": {"$in": uids}}, {"name": 1, "role": 1, "department_id": 1})} if uids else {}
    depts = {str(d["_id"]): d.get("name", "") for d in departments.find({}, {"name": 1})}
    items = []
    for r in rows:
        u = people.get(str(r["user_id"]), {})
        items.append({
            "id": str(r["user_id"]),
            "name": u.get("name", "Member"),
            "role": services.ROLE_LABELS.get(u.get("role", ""), "Member"),
            "department": depts.get(str(u.get("department_id") or ""), ""),
        })
    return jsonify({"items": items, "total": post.get("likes_count", len(items))})


@campus_connect_bp.route("/api/posts/<post_id>/comments", methods=["GET", "POST"])
@roles_required(*ALL_ROLES)
def comments_endpoint(post_id):
    user = g.current_user
    settings = services.get_settings()
    perms = services.user_permissions(user, settings)
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404

    if request.method == "GET":
        rows = list(campus_post_comments.find({"post_id": pid, "is_deleted": {"$ne": True}}).sort("created_at", 1).limit(200))
        uids = list({r["author_id"] for r in rows})
        people = {str(u["_id"]): u for u in users.find({"_id": {"$in": uids}}, {"name": 1, "role": 1})} if uids else {}
        viewer_id = str(user["_id"])
        can_mod = perms.get("moderate_posts", False)
        items = []
        for r in rows:
            u = people.get(str(r["author_id"]), {})
            items.append({
                "id": str(r["_id"]),
                "parent_id": str(r["parent_id"]) if r.get("parent_id") else None,
                "author_name": u.get("name", "Member"),
                "author_role": services.ROLE_LABELS.get(u.get("role", ""), "Member"),
                "text": r.get("text", ""),
                "can_delete": str(r["author_id"]) == viewer_id or can_mod,
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            })
        return jsonify({"items": items})

    if not perms.get("comment"):
        return jsonify({"error": "Commenting is disabled."}), 403
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()[:1000]
    if not text:
        return jsonify({"error": "Comment cannot be empty."}), 400
    parent_id = None
    if data.get("parent_id"):
        if not settings.get("allow_replies", True):
            return jsonify({"error": "Replies are disabled."}), 403
        parent_id = _oid_or_400(data["parent_id"])
        parent = campus_post_comments.find_one({"_id": parent_id, "post_id": pid, "is_deleted": {"$ne": True}})
        if not parent:
            return jsonify({"error": "Parent comment not found."}), 404
        # Keep nesting depth at 2 (comment -> reply)
        if parent.get("parent_id"):
            parent_id = parent["parent_id"]

    now = services.utcnow()
    cid = ObjectId()
    campus_post_comments.insert_one({
        "_id": cid,
        "post_id": pid,
        "parent_id": parent_id,
        "author_id": user["_id"],
        "text": text,
        "is_deleted": False,
        "created_at": now,
        "updated_at": now,
    })
    count = campus_post_comments.count_documents({"post_id": pid, "is_deleted": {"$ne": True}})
    campus_posts.update_one({"_id": pid}, {"$set": {"comments_count": count}})

    if str(post.get("author_id")) != str(user["_id"]):
        create_notification(
            post["author_id"],
            "New comment on your post",
            f"{user.get('name', 'Someone')} commented: {text[:80]}",
            "campus_connect",
            reference_id=pid,
            target_url=f"/campus-connect/?post={pid}",
        )
    return jsonify({
        "comment": {
            "id": str(cid),
            "parent_id": str(parent_id) if parent_id else None,
            "author_name": user.get("name", "Member"),
            "author_role": services.ROLE_LABELS.get(user.get("role", ""), "Member"),
            "text": text,
            "can_delete": True,
            "created_at": now.isoformat(),
        },
        "comments_count": count,
    }), 201


@campus_connect_bp.route("/api/comments/<comment_id>", methods=["DELETE"])
@roles_required(*ALL_ROLES)
def delete_comment(comment_id):
    user = g.current_user
    perms = services.user_permissions(user)
    cid = _oid_or_400(comment_id)
    c = campus_post_comments.find_one({"_id": cid})
    if not c or c.get("is_deleted"):
        abort(404)
    if str(c["author_id"]) != str(user["_id"]) and not perms.get("moderate_posts"):
        return jsonify({"error": "Permission denied."}), 403
    campus_post_comments.update_one({"_id": cid}, {"$set": {"is_deleted": True, "updated_at": services.utcnow()}})
    count = campus_post_comments.count_documents({"post_id": c["post_id"], "is_deleted": {"$ne": True}})
    campus_posts.update_one({"_id": c["post_id"]}, {"$set": {"comments_count": count}})
    return jsonify({"deleted": True, "comments_count": count})


@campus_connect_bp.route("/api/posts/<post_id>/view", methods=["POST"])
@roles_required(*ALL_ROLES)
def record_view(post_id):
    user = g.current_user
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404

    now = services.utcnow()
    existing = campus_post_views.find_one({"post_id": pid, "user_id": user["_id"]})
    if not existing:
        try:
            campus_post_views.insert_one({
                "post_id": pid,
                "user_id": user["_id"],
                "view_count": 1,
                "first_viewed_at": now,
                "last_viewed_at": now,
            })
            campus_posts.update_one({"_id": pid}, {"$inc": {"views_count": 1, "unique_views_count": 1}})
        except DuplicateKeyError:
            pass
    else:
        # Throttle repeat view increments to at most once every 30 minutes per user
        last = existing.get("last_viewed_at")
        if isinstance(last, datetime):
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if (now - last).total_seconds() >= 1800:
                campus_post_views.update_one(
                    {"_id": existing["_id"]},
                    {"$inc": {"view_count": 1}, "$set": {"last_viewed_at": now}},
                )
                campus_posts.update_one({"_id": pid}, {"$inc": {"views_count": 1}})
    updated = campus_posts.find_one({"_id": pid}, {"views_count": 1, "unique_views_count": 1}) or {}
    return jsonify({
        "views_count": updated.get("views_count", 0),
        "unique_views_count": updated.get("unique_views_count", 0),
    })


@campus_connect_bp.route("/api/posts/<post_id>/viewers", methods=["GET"])
@roles_required(*ALL_ROLES)
def get_viewers(post_id):
    user = g.current_user
    perms = services.user_permissions(user)
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404
    is_author = str(post.get("author_id")) == str(user["_id"])
    if not is_author and not perms.get("view_viewer_list"):
        return jsonify({"error": "You do not have permission to view the viewer list."}), 403

    rows = list(campus_post_views.find({"post_id": pid}).sort("last_viewed_at", -1).limit(250))
    uids = [r["user_id"] for r in rows]
    people = {str(u["_id"]): u for u in users.find({"_id": {"$in": uids}}, {"name": 1, "role": 1, "department_id": 1, "year": 1, "section": 1})} if uids else {}
    depts = {str(d["_id"]): d.get("name", "") for d in departments.find({}, {"name": 1})}
    items = []
    for r in rows:
        u = people.get(str(r["user_id"]), {})
        items.append({
            "id": str(r["user_id"]),
            "name": u.get("name", "Member"),
            "designation": services.ROLE_LABELS.get(u.get("role", ""), "Member"),
            "department": depts.get(str(u.get("department_id") or ""), ""),
            "viewed_at": r["last_viewed_at"].isoformat() if r.get("last_viewed_at") else None,
        })
    return jsonify({
        "items": items,
        "views_count": post.get("views_count", 0),
        "unique_views_count": post.get("unique_views_count", len(items)),
    })


@campus_connect_bp.route("/api/posts/<post_id>/save", methods=["POST"])
@roles_required(*ALL_ROLES)
def toggle_save(post_id):
    user = g.current_user
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404
    existing = campus_saved_posts.find_one({"user_id": user["_id"], "post_id": pid})
    if existing:
        campus_saved_posts.delete_one({"_id": existing["_id"]})
        saved = False
    else:
        try:
            campus_saved_posts.insert_one({"user_id": user["_id"], "post_id": pid, "created_at": services.utcnow()})
            saved = True
        except DuplicateKeyError:
            saved = True
    return jsonify({"saved": saved})


@campus_connect_bp.route("/api/posts/<post_id>/share", methods=["POST"])
@roles_required(*ALL_ROLES)
def record_share(post_id):
    user = g.current_user
    perms = services.user_permissions(user)
    if not perms.get("share"):
        return jsonify({"error": "Sharing is disabled."}), 403
    pid = _oid_or_400(post_id)
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404
    campus_posts.update_one({"_id": pid}, {"$inc": {"shares_count": 1}})
    return jsonify({"ok": True})


# ─── Audience, Saved, My Posts, Events, Tags & Notifications ──────────────────

@campus_connect_bp.route("/api/audience/tree", methods=["GET"])
@roles_required(*ALL_ROLES)
def audience_tree():
    return jsonify(services.build_audience_tree())


@campus_connect_bp.route("/api/audience/preview", methods=["POST"])
@roles_required(*ALL_ROLES)
def audience_preview():
    user = g.current_user
    perms = services.user_permissions(user)
    data = request.get_json(silent=True) or {}
    try:
        a_type, targets = services.normalize_audience_targets(
            user, perms, str(data.get("audience_type") or "selected"), data.get("audience_targets")
        )
    except (PermissionError, ValueError) as exc:
        code = 403 if isinstance(exc, PermissionError) else 400
        return jsonify({"error": str(exc)}), code
    return jsonify(services.preview_audience_recipients(a_type, targets))


@campus_connect_bp.route("/api/saved", methods=["GET"])
@roles_required(*ALL_ROLES)
def saved_posts():
    user = g.current_user
    perms = services.user_permissions(user)
    saved_rows = list(campus_saved_posts.find({"user_id": user["_id"]}).sort("created_at", -1).limit(100))
    pids = [r["post_id"] for r in saved_rows]
    docs = {p["_id"]: p for p in campus_posts.find({"_id": {"$in": pids}, "is_deleted": {"$ne": True}})} if pids else {}
    ordered = [docs[pid] for pid in pids if pid in docs and services.user_can_view_post(user, docs[pid])]
    return jsonify({"items": services.enrich_posts(ordered, user, perms)})


@campus_connect_bp.route("/api/my-posts", methods=["GET"])
@roles_required(*ALL_ROLES)
def my_posts():
    user = g.current_user
    perms = services.user_permissions(user)
    status_filter = request.args.get("status", "").strip().lower()
    query: dict = {"author_id": user["_id"], "is_deleted": {"$ne": True}}
    if status_filter in ("published", "draft", "scheduled", "archived"):
        query["status"] = status_filter
    rows = list(campus_posts.find(query).sort("created_at", -1).limit(100))
    return jsonify({"items": services.enrich_posts(rows, user, perms)})


@campus_connect_bp.route("/api/events", methods=["GET"])
@roles_required(*ALL_ROLES)
def approved_events():
    now = services.utcnow()
    rows = list(events.find({"status": "approved", "end_at": {"$gt": now}}, {"title": 1, "start_at": 1, "end_at": 1, "venue_code": 1}).sort("start_at", 1).limit(30))
    return jsonify({
        "items": [{
            "id": str(e["_id"]),
            "title": e.get("title", ""),
            "date": e["start_at"].date().isoformat() if e.get("start_at") else "",
            "start_time": e["start_at"].strftime("%H:%M") if e.get("start_at") else "",
            "end_time": e["end_at"].strftime("%H:%M") if e.get("end_at") else "",
            "venue": e.get("venue_code") or "Campus",
        } for e in rows]
    })


@campus_connect_bp.route("/api/tags", methods=["GET", "POST"])
@roles_required(*ALL_ROLES)
def tags_endpoint():
    services.ensure_default_tags()
    if request.method == "GET":
        rows = list(campus_tags.find({}, {"name": 1, "slug": 1, "predefined": 1, "usage_count": 1}).sort([("predefined", -1), ("usage_count", -1)]).limit(60))
        return jsonify({"items": [{"name": r["name"], "slug": r["slug"], "predefined": bool(r.get("predefined")), "count": r.get("usage_count", 0)} for r in rows]})
    user = g.current_user
    if user.get("role") not in (SUPER_ADMIN, CAMPUS_ADMIN):
        return jsonify({"error": "Admin access required."}), 403
    data = request.get_json(silent=True) or {}
    name = re.sub(r"[^A-Za-z0-9_]", "", str(data.get("name") or "").lstrip("#").strip())[:40]
    if not name:
        return jsonify({"error": "Enter a valid tag name."}), 400
    slug = name.lower()
    campus_tags.update_one(
        {"slug": slug},
        {"$set": {"name": name, "slug": slug, "predefined": True}, "$setOnInsert": {"usage_count": 0, "created_at": services.utcnow()}},
        upsert=True,
    )
    return jsonify({"tag": {"name": name, "slug": slug, "predefined": True}}), 201


@campus_connect_bp.route("/api/notifications", methods=["GET"])
@roles_required(*ALL_ROLES)
def cc_notifications():
    user = g.current_user
    rows = list(notifications.find({"recipient_id": user["_id"], "module": "campus_connect"}).sort("created_at", -1).limit(40))
    unread = sum(1 for r in rows if not r.get("is_read"))
    return jsonify({
        "unread_count": unread,
        "items": [{
            "id": str(r["_id"]),
            "title": r.get("title", ""),
            "message": r.get("message", ""),
            "post_id": str(r["reference_id"]) if r.get("reference_id") else None,
            "is_read": bool(r.get("is_read")),
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
        } for r in rows],
    })


@campus_connect_bp.route("/api/notifications/read-all", methods=["POST"])
@roles_required(*ALL_ROLES)
def cc_notifications_read_all():
    notifications.update_many(
        {"recipient_id": g.current_user["_id"], "module": "campus_connect", "is_read": False},
        {"$set": {"is_read": True}},
    )
    return jsonify({"ok": True})


@campus_connect_bp.route("/api/notifications/<notif_id>/read", methods=["POST"])
@roles_required(*ALL_ROLES)
def cc_notification_read(notif_id):
    nid = _oid_or_400(notif_id)
    notifications.update_one(
        {"_id": nid, "recipient_id": g.current_user["_id"], "module": "campus_connect"},
        {"$set": {"is_read": True}},
    )
    return jsonify({"ok": True})


# ─── Reporting & Moderation ───────────────────────────────────────────────────

@campus_connect_bp.route("/api/reports", methods=["GET", "POST"])
@roles_required(*ALL_ROLES)
def reports_endpoint():
    user = g.current_user
    perms = services.user_permissions(user)

    if request.method == "GET":
        if not perms.get("moderate_posts"):
            return jsonify({"error": "Moderation permission required."}), 403
        rows = list(campus_post_reports.find({}).sort("created_at", -1).limit(100))
        pids = [r["post_id"] for r in rows if r.get("post_id")]
        uids = [r["reporter_id"] for r in rows if r.get("reporter_id")]
        posts_map = {str(p["_id"]): p for p in campus_posts.find({"_id": {"$in": pids}}, {"title": 1, "content_text": 1, "status": 1})} if pids else {}
        users_map = {str(u["_id"]): u.get("name", "Member") for u in users.find({"_id": {"$in": uids}}, {"name": 1})} if uids else {}
        return jsonify({
            "items": [{
                "id": str(r["_id"]),
                "post_id": str(r["post_id"]) if r.get("post_id") else None,
                "post_title": posts_map.get(str(r.get("post_id")), {}).get("title") or posts_map.get(str(r.get("post_id")), {}).get("content_text", "")[:80] or "Post",
                "post_status": posts_map.get(str(r.get("post_id")), {}).get("status", "published"),
                "reason": r.get("reason", "Other"),
                "details": r.get("details", ""),
                "reporter_name": users_map.get(str(r.get("reporter_id")), "Member"),
                "status": r.get("status", "pending"),
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            } for r in rows]
        })

    data = request.get_json(silent=True) or {}
    pid = _oid_or_400(data.get("post_id"))
    post = campus_posts.find_one({"_id": pid})
    if not post or not services.user_can_view_post(user, post):
        return jsonify({"error": "Post not found."}), 404
    reason = str(data.get("reason") or "Other").strip()
    if reason not in services.REPORT_REASONS:
        reason = "Other"
    details = str(data.get("details") or "").strip()[:500]
    rid = ObjectId()
    campus_post_reports.insert_one({
        "_id": rid,
        "post_id": pid,
        "comment_id": to_oid(data["comment_id"]) if data.get("comment_id") else None,
        "reporter_id": user["_id"],
        "reason": reason,
        "details": details,
        "status": "pending",
        "created_at": services.utcnow(),
    })
    log_action(user["_id"], "report_campus_post", "campus_connect", "campus_post_reports", rid, {"reason": reason})
    return jsonify({"id": str(rid)}), 201


@campus_connect_bp.route("/api/reports/<report_id>/moderate", methods=["POST"])
@roles_required(*ALL_ROLES)
def moderate_report(report_id):
    user = g.current_user
    perms = services.user_permissions(user)
    if not perms.get("moderate_posts"):
        return jsonify({"error": "Moderation permission required."}), 403
    rid = _oid_or_400(report_id)
    rep = campus_post_reports.find_one({"_id": rid})
    if not rep:
        abort(404)
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    if action not in ("dismiss", "hide", "remove", "restore"):
        return jsonify({"error": "Invalid moderation action."}), 400
    now = services.utcnow()
    if action == "dismiss":
        campus_post_reports.update_one({"_id": rid}, {"$set": {"status": "dismissed", "moderator_id": user["_id"], "moderated_at": now}})
    elif action == "hide":
        campus_posts.update_one({"_id": rep["post_id"]}, {"$set": {"status": "hidden", "updated_at": now}})
        campus_post_reports.update_one({"_id": rid}, {"$set": {"status": "hidden", "moderator_id": user["_id"], "moderated_at": now}})
    elif action == "remove":
        campus_posts.update_one({"_id": rep["post_id"]}, {"$set": {"status": "removed", "is_deleted": True, "updated_at": now}})
        campus_post_reports.update_one({"_id": rid}, {"$set": {"status": "removed", "moderator_id": user["_id"], "moderated_at": now}})
    elif action == "restore":
        campus_posts.update_one({"_id": rep["post_id"]}, {"$set": {"status": "published", "is_deleted": False, "updated_at": now}})
        campus_post_reports.update_one({"_id": rid}, {"$set": {"status": "restored", "moderator_id": user["_id"], "moderated_at": now}})
    log_action(user["_id"], f"moderate_campus_post_{action}", "campus_connect", "campus_post_reports", rid)
    return jsonify({"status": action})


# ─── Settings & Permissions (Admin / Super Admin) ────────────────────────────

@campus_connect_bp.route("/api/settings", methods=["GET", "PUT"])
@roles_required(SUPER_ADMIN, CAMPUS_ADMIN)
def settings_endpoint():
    user = g.current_user
    perms = services.user_permissions(user)
    if not perms.get("manage_settings"):
        return jsonify({"error": "Settings permission required."}), 403
    if request.method == "GET":
        return jsonify({"settings": services.get_settings()})
    data = request.get_json(silent=True) or {}
    updated = services.update_settings(user, data)
    return jsonify({"settings": updated})
