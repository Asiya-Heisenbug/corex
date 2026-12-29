from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from database import connect_comments, connect_posts, saved_posts, to_oid
from services.audit import log_action
from services.permissions import (
    CAMPUS_ADMIN, EVENT_COORDINATOR, FACULTY_STAFF, HOD, SUPER_ADMIN, login_required,
)

connect_bp = Blueprint("connect", __name__, url_prefix="/connect")
IST = ZoneInfo("Asia/Kolkata")
ANNOUNCERS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD, FACULTY_STAFF, EVENT_COORDINATOR)
MODERATORS = (SUPER_ADMIN, CAMPUS_ADMIN, HOD)
CHANNELS = (
    ("announcements", "Announcements"),
    ("campus", "Campus Feed"),
    ("department", "Department"),
    ("clubs", "Clubs & Activities"),
)


def _fmt(v):
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(IST).strftime("%d-%m-%Y, %I:%M %p")


@connect_bp.route("/", methods=["GET"])
@login_required
def feed():
    user = g.current_user
    channel = request.args.get("channel", "all").strip()
    saved_ids = {s["post_id"] for s in saved_posts.find({"user_id": user["_id"]}, {"post_id": 1})}

    query = {"status": "active"}
    if channel == "saved":
        query["_id"] = {"$in": list(saved_ids)} if saved_ids else {"$in": []}
    elif channel in dict(CHANNELS):
        query["channel"] = channel
        if channel == "department" and user.get("department_id"):
            query["department_id"] = user["department_id"]

    rows = list(connect_posts.find(query).sort([("is_pinned", -1), ("created_at", -1)]).limit(50))
    post_ids = [r["_id"] for r in rows]
    comments_by_post = {}
    if post_ids:
        for c in connect_comments.find({"post_id": {"$in": post_ids}}).sort("created_at", 1):
            comments_by_post.setdefault(c["post_id"], []).append({
                "author": c.get("author_name", "User"),
                "role": c.get("author_role", "").replace("_", " ").title(),
                "body": c.get("body", ""),
                "when": _fmt(c["created_at"]),
            })

    posts = []
    for p in rows:
        likes = p.get("likes") or []
        posts.append({
            "id": str(p["_id"]),
            "title": p.get("title", ""),
            "body": p.get("body", ""),
            "channel": p.get("channel", "campus"),
            "channel_label": dict(CHANNELS).get(p.get("channel", "campus"), "Campus"),
            "author": p.get("author_name", "Member"),
            "author_role": p.get("author_role", "").replace("_", " ").title(),
            "when": _fmt(p["created_at"]),
            "is_pinned": bool(p.get("is_pinned", False)),
            "likes_count": len(likes),
            "liked": user["_id"] in likes,
            "saved": p["_id"] in saved_ids,
            "comments": comments_by_post.get(p["_id"], []),
            "can_moderate": user["role"] in MODERATORS or p.get("author_id") == user["_id"],
        })

    return render_template(
        "modules/connect.html",
        posts=posts,
        channels=CHANNELS,
        active_channel=channel,
        saved_count=len(saved_ids),
        can_announce=user["role"] in ANNOUNCERS,
        can_create_post=user["role"] in ANNOUNCERS,
        can_pin=user["role"] in MODERATORS,
    )


@connect_bp.route("/post", methods=["POST"])
@login_required
def create_post():
    user = g.current_user
    if user["role"] not in ANNOUNCERS:
        abort(403)
    title = request.form.get("title", "").strip()[:140]
    body = request.form.get("body", "").strip()[:1200]
    channel = request.form.get("channel", "campus").strip()
    if channel not in dict(CHANNELS):
        channel = "campus"
    if channel == "announcements" and user["role"] not in ANNOUNCERS:
        flash("Only faculty, coordinators, and administrators can post official announcements.")
        return redirect(url_for("connect.feed"))
    if len(title) < 2 or len(body) < 3:
        flash("Post title and message are required.")
        return redirect(url_for("connect.feed"))

    now = datetime.now(timezone.utc)
    res = connect_posts.insert_one({
        "author_id": user["_id"],
        "author_name": user.get("name") or user.get("email"),
        "author_role": user.get("role", ""),
        "department_id": user.get("department_id") if channel == "department" else None,
        "channel": channel,
        "title": title,
        "body": body,
        "likes": [],
        "is_pinned": False,
        "status": "active",
        "created_at": now,
    })
    log_action(user["_id"], "create_connect_post", "connect", "connect_posts", res.inserted_id)
    flash("Posted to Campus Connect.")
    return redirect(url_for("connect.feed", channel=channel))


@connect_bp.route("/<post_id>/like", methods=["POST"])
@login_required
def toggle_like(post_id):
    user = g.current_user
    try:
        oid = to_oid(post_id)
    except ValueError:
        abort(404)
    post = connect_posts.find_one({"_id": oid, "status": "active"})
    if post is None:
        abort(404)
    if user["_id"] in (post.get("likes") or []):
        connect_posts.update_one({"_id": oid}, {"$pull": {"likes": user["_id"]}})
    else:
        connect_posts.update_one({"_id": oid}, {"$addToSet": {"likes": user["_id"]}})
    return redirect(request.referrer or url_for("connect.feed"))


@connect_bp.route("/<post_id>/save", methods=["POST"])
@login_required
def toggle_save(post_id):
    user = g.current_user
    try:
        oid = to_oid(post_id)
    except ValueError:
        abort(404)
    if connect_posts.find_one({"_id": oid, "status": "active"}, {"_id": 1}) is None:
        abort(404)
    existing = saved_posts.find_one({"user_id": user["_id"], "post_id": oid})
    if existing:
        saved_posts.delete_one({"_id": existing["_id"]})
        flash("Removed from saved posts.")
    else:
        saved_posts.insert_one({"user_id": user["_id"], "post_id": oid, "saved_at": datetime.now(timezone.utc)})
        flash("Saved to your bookmarks.")
    return redirect(request.referrer or url_for("connect.feed"))


@connect_bp.route("/<post_id>/comment", methods=["POST"])
@login_required
def add_comment(post_id):
    user = g.current_user
    try:
        oid = to_oid(post_id)
    except ValueError:
        abort(404)
    if connect_posts.find_one({"_id": oid, "status": "active"}, {"_id": 1}) is None:
        abort(404)
    body = request.form.get("body", "").strip()[:500]
    if not body:
        flash("Comment cannot be empty.")
        return redirect(request.referrer or url_for("connect.feed"))
    connect_comments.insert_one({
        "post_id": oid,
        "author_id": user["_id"],
        "author_name": user.get("name") or user.get("email"),
        "author_role": user.get("role", ""),
        "body": body,
        "created_at": datetime.now(timezone.utc),
    })
    return redirect(request.referrer or url_for("connect.feed"))


@connect_bp.route("/<post_id>/pin", methods=["POST"])
@login_required
def toggle_pin(post_id):
    user = g.current_user
    if user["role"] not in MODERATORS:
        abort(403)
    try:
        oid = to_oid(post_id)
    except ValueError:
        abort(404)
    post = connect_posts.find_one({"_id": oid})
    if post is None:
        abort(404)
    connect_posts.update_one({"_id": oid}, {"$set": {"is_pinned": not bool(post.get("is_pinned"))}})
    return redirect(request.referrer or url_for("connect.feed"))


@connect_bp.route("/<post_id>/delete", methods=["POST"])
@login_required
def delete_post(post_id):
    user = g.current_user
    try:
        oid = to_oid(post_id)
    except ValueError:
        abort(404)
    post = connect_posts.find_one({"_id": oid})
    if post is None:
        abort(404)
    if user["role"] not in MODERATORS and post.get("author_id") != user["_id"]:
        abort(403)
    connect_posts.update_one({"_id": oid}, {"$set": {"status": "hidden"}})
    saved_posts.delete_many({"post_id": oid})
    log_action(user["_id"], "delete_connect_post", "connect", "connect_posts", oid)
    flash("Post removed.")
    return redirect(url_for("connect.feed"))
