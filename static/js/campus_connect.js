/**
 * campus_connect.js — COREX Campus Connect Social & Announcement Platform
 */
(function () {
  "use strict";

  const root = document.getElementById("campusConnectApp");
  if (!root) return;

  const BOOT = JSON.parse(document.getElementById("ccBootstrapData").textContent || "{}");
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const $ = (s, ctx = document) => ctx.querySelector(s);
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  let activeNav = root.dataset.initialView || "feed";
  let feedTab = "for_you";
  let feedCategory = "";
  let feedTag = "";
  let feedSearch = "";
  let feedPage = 1;
  let feedItems = [];
  let uploadedMedia = [];
  let audienceTreeData = null;
  let selectedTargets = [];
  let approvedEvents = [];

  async function api(url, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    if (!(opts.body instanceof FormData) && opts.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (csrfToken) headers["X-CSRFToken"] = csrfToken;
    const res = await fetch(url, {
      method: opts.method || "GET",
      headers,
      credentials: "same-origin",
      body: opts.body instanceof FormData ? opts.body : opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  function timeAgo(iso) {
    if (!iso) return "";
    const diff = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (diff < 60) return "Just now";
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  function initials(name) {
    return (String(name || "CM").split(/\s+/).map(w => w[0] || "").join("").slice(0, 2) || "CM").toUpperCase();
  }

  // ─── Post Card Renderer ──────────────────────────────────────────────────

  function renderPostCard(p) {
    const images = (p.media || []).filter(m => m.kind === "image");
    const docs = (p.media || []).filter(m => m.kind !== "image");
    const ratioCls = `ratio-${(p.photo_ratio || "original").replace(":", "-")}`;
    const countCls = `count-${Math.min(4, images.length)}`;
    const visibleImgs = images.slice(0, 4);
    const extraCount = images.length - 4;

    const audLabel = p.audience_type === "all"
      ? "Everyone · All Campus"
      : (p.audience_targets || []).map(t => t.label || t.value).slice(0, 2).join(", ") + ((p.audience_targets || []).length > 2 ? ` +${p.audience_targets.length - 2}` : "");

    const prioCls = p.priority && p.priority !== "NORMAL" ? p.priority.toLowerCase() : "";

    return `
    <article class="cc-post ${p.pinned ? "is-pinned" : ""}" data-post-id="${esc(p.id)}">
      <header class="cc-post-head">
        <div class="cc-author">
          <span class="cc-avatar">${esc(initials(p.author?.name))}</span>
          <div class="cc-author-meta">
            <div class="cc-author-name">
              <span>${esc(p.author?.name)}</span>
              ${p.author?.verified ? '<span class="cc-verified" title="Official / Verified">✓</span>' : ""}
            </div>
            <div class="cc-author-sub">${esc(p.author?.designation)}${p.author?.department ? " · " + esc(p.author.department) : ""}</div>
          </div>
        </div>
        <div class="cc-post-menu-wrap">
          <span class="cc-time">${esc(timeAgo(p.published_at))}</span>
          <button type="button" class="cc-icon-btn" style="width:30px;height:30px" data-menu-toggle="${esc(p.id)}" aria-label="Post options">⋯</button>
          <div class="cc-menu-pop" id="ccMenu-${esc(p.id)}" hidden>
            ${p.can_pin ? `<button type="button" data-pin-post="${esc(p.id)}">${p.pinned ? "Unpin post" : "Pin to top"}</button>` : ""}
            ${p.can_edit ? `<button type="button" data-edit-post="${esc(p.id)}">Edit post</button>` : ""}
            ${p.can_delete ? `<button type="button" class="danger" data-delete-post="${esc(p.id)}">Delete post</button>` : ""}
            <button type="button" data-copy-link="${esc(p.id)}">Copy link</button>
            <button type="button" class="danger" data-report-post="${esc(p.id)}">Report content</button>
          </div>
        </div>
      </header>

      <div class="cc-post-badges">
        ${p.pinned ? '<span class="cc-badge pinned">📌 Pinned</span>' : ""}
        ${p.post_type === "ANNOUNCEMENT" ? '<span class="cc-badge ann">Official Announcement</span>' : ""}
        ${prioCls ? `<span class="cc-badge ${prioCls}">${esc(p.priority)}</span>` : ""}
        <span class="cc-badge">${esc(p.category)}</span>
        <span class="cc-badge" title="Target audience">🎯 ${esc(audLabel || "Campus")}</span>
      </div>

      <div class="cc-post-body">
        ${p.title ? `<h3 class="cc-post-title">${esc(p.title)}</h3>` : ""}
        <div class="cc-richtext">${p.content_html || esc(p.content_text)}</div>
        ${(p.tags || []).length ? `<div class="cc-tags">${p.tags.map(t => `<button type="button" class="cc-tag" data-tag-click="${esc(t)}">#${esc(t)}</button>`).join("")}</div>` : ""}
      </div>

      ${p.event_details ? `
      <div class="cc-event-box">
        <strong>📅 ${esc(p.event_details.name || p.title || "Campus Event")}</strong>
        <small>${esc(p.event_details.date || "")} ${esc(p.event_details.start_time || "")}${p.event_details.end_time ? "–" + esc(p.event_details.end_time) : ""}${p.event_details.venue ? " · " + esc(p.event_details.venue) : ""}</small>
        ${p.event_details.registration_link ? `<a href="${esc(p.event_details.registration_link)}" target="_blank" rel="noopener">Register / Event Details ↗</a>` : ""}
      </div>` : (p.event_id ? `<div class="cc-event-box"><strong>📅 Linked COREX Event</strong><a href="/events/${esc(p.event_id)}">Open event page &amp; registration ↗</a></div>` : "")}

      ${images.length ? `
      <div class="cc-gallery ${countCls} ${ratioCls}">
        ${visibleImgs.map((m, idx) => `
          <a class="cc-media-tile" data-lightbox="${esc(m.url)}">
            <img src="${esc(m.url)}" alt="${esc(m.original_name)}" loading="lazy">
            ${idx === 3 && extraCount > 0 ? `<span class="cc-media-more">+${extraCount}</span>` : ""}
          </a>`).join("")}
      </div>` : ""}

      ${docs.length ? `
      <div class="cc-docs">
        ${docs.map(d => `<a class="cc-doc-link" href="${esc(d.url)}" target="_blank" rel="noopener"><span>📄 ${esc(d.original_name)}</span><span>Download ↓</span></a>`).join("")}
      </div>` : ""}

      <div class="cc-post-stats">
        <button type="button" data-open-likes="${esc(p.id)}"><span data-like-count="${esc(p.id)}">${p.likes_count}</span> Likes</button>
        <div style="display:flex;gap:12px">
          <button type="button" data-open-comments="${esc(p.id)}"><span data-comment-count="${esc(p.id)}">${p.comments_count}</span> Comments</button>
          ${p.can_view_viewers
            ? `<button type="button" data-open-viewers="${esc(p.id)}"><span data-view-count="${esc(p.id)}">${p.views_count}</span> Views</button>`
            : `<span><span data-view-count="${esc(p.id)}">${p.views_count}</span> Views</span>`}
        </div>
      </div>

      <div class="cc-actions-bar">
        ${BOOT.perms.like ? `
        <button type="button" class="cc-act-btn ${p.liked ? "liked" : ""}" data-like-btn="${esc(p.id)}">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"></path></svg>
          <span>Like</span>
        </button>` : ""}
        <button type="button" class="cc-act-btn" data-open-comments="${esc(p.id)}">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path></svg>
          <span>Comment</span>
        </button>
        ${BOOT.perms.share ? `
        <button type="button" class="cc-act-btn" data-share-btn="${esc(p.id)}">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="18" cy="5" r="3"></circle><circle cx="6" cy="12" r="3"></circle><circle cx="18" cy="19" r="3"></circle><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line></svg>
          <span>Share</span>
        </button>` : ""}
        <button type="button" class="cc-act-btn ${p.saved ? "saved" : ""}" data-save-btn="${esc(p.id)}">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"></path></svg>
          <span>${p.saved ? "Saved" : "Save"}</span>
        </button>
      </div>
    </article>`;
  }

  // ─── Unique View Tracker ──────────────────────────────────────────────────

  const seenSession = new Set();
  const viewObserver = "IntersectionObserver" in window ? new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      const pid = entry.target.dataset.postId;
      if (!pid || seenSession.has(pid)) return;
      seenSession.add(pid);
      viewObserver.unobserve(entry.target);
      api(`/campus-connect/api/posts/${pid}/view`, { method: "POST" }).then(res => {
        const el = $(`[data-view-count="${pid}"]`);
        if (el && typeof res.views_count === "number") el.textContent = res.views_count;
      }).catch(() => {});
    });
  }, { threshold: 0.45 }) : null;

  // ─── Feed & Navigation Views ──────────────────────────────────────────────

  async function loadFeed(reset = true) {
    if (reset) {
      feedPage = 1;
      feedItems = [];
      $("#ccFeedList").innerHTML = '<div class="cc-card" style="text-align:center;color:var(--muted)">Loading feed…</div>';
    }
    const params = new URLSearchParams({ tab: feedTab, page: feedPage, page_size: BOOT.settings.page_size || 12 });
    if (feedCategory) params.set("category", feedCategory);
    if (feedTag) params.set("tag", feedTag);
    if (feedSearch) params.set("q", feedSearch);

    try {
      const data = await api(`/campus-connect/api/feed?${params.toString()}`);
      feedItems = reset ? data.items : [...feedItems, ...data.items];
      const list = $("#ccFeedList");
      if (!feedItems.length) {
        list.innerHTML = '<div class="cc-card" style="text-align:center;padding:36px;color:var(--muted)"><strong>No posts found</strong><p style="margin:6px 0 0">Try switching filters or check back later for updates.</p></div>';
      } else {
        list.innerHTML = feedItems.map(renderPostCard).join("");
        if (viewObserver) {
          list.querySelectorAll(".cc-post[data-post-id]").forEach(el => viewObserver.observe(el));
        }
      }
      $("#ccLoadMoreBtn").hidden = !data.has_more;
    } catch (err) {
      $("#ccFeedList").innerHTML = `<div class="cc-card" style="color:var(--danger)">${esc(err.message)}</div>`;
    }
  }

  async function loadHighlights() {
    try {
      const data = await api("/campus-connect/api/highlights");
      const annBox = $("#ccPinnedAnnList");
      if (annBox) {
        annBox.innerHTML = data.announcements.length
          ? data.announcements.map(a => `<button type="button" style="text-align:left;padding:9px 11px;border-radius:11px;border:1px solid var(--border);background:var(--surface-subtle);cursor:pointer;color:var(--ink)" data-jump-post="${esc(a.id)}"><strong style="display:block;font-size:13px">${esc(a.title || "Announcement")}</strong><small style="color:var(--muted)">${esc(a.author?.name)} · ${esc(timeAgo(a.published_at))}</small></button>`).join("")
          : '<span style="color:var(--muted)">No active announcements.</span>';
      }
      const evBox = $("#ccUpcomingEventsList");
      if (evBox) {
        evBox.innerHTML = data.upcoming_events.length
          ? data.upcoming_events.map(e => `<a href="${esc(e.url)}" style="display:block;padding:9px 11px;border-radius:11px;border:1px solid var(--border);background:var(--surface-subtle);color:var(--ink);text-decoration:none"><strong style="display:block;font-size:13px">${esc(e.title)}</strong><small style="color:var(--muted)">${esc(timeAgo(e.start_at))} · ${esc(e.venue)}</small></a>`).join("")
          : '<span style="color:var(--muted)">No upcoming events.</span>';
      }
      const tagBox = $("#ccPopularTags");
      if (tagBox) {
        tagBox.innerHTML = data.tags.map(t => `<button type="button" class="cc-tag" data-tag-click="${esc(t.name)}">#${esc(t.name)}</button>`).join("");
      }
    } catch (_) {}
  }

  async function switchNav(nav) {
    activeNav = nav;
    document.querySelectorAll("#ccNavTabs [data-nav]").forEach(b => b.classList.toggle("on", b.dataset.nav === nav));
    const main = $("#ccMainView");

    if (nav === "feed" || nav === "announcements" || nav === "events") {
      location.hash = nav;
      if (nav === "announcements") feedTab = "announcements";
      else if (nav === "events") feedTab = "events";
      else if (feedTab === "announcements" || feedTab === "events") feedTab = "for_you";
      // Ensure feed layout is present
      if (!$("#ccFeedList")) {
        location.assign(`/campus-connect/?view=${nav}`);
        return;
      }
      document.querySelectorAll("#ccFeedFilters [data-filter]").forEach(c => c.classList.toggle("on", c.dataset.filter === feedTab));
      await loadFeed(true);
      await loadHighlights();
      return;
    }

    if (nav === "saved") {
      main.innerHTML = '<div class="cc-card"><h3>Saved Posts</h3><div id="ccSubList">Loading…</div></div>';
      const data = await api("/campus-connect/api/saved");
      $("#ccSubList").innerHTML = data.items.length
        ? `<div style="display:grid;gap:14px">${data.items.map(renderPostCard).join("")}</div>`
        : '<p style="color:var(--muted)">You have no saved posts yet.</p>';
      return;
    }

    if (nav === "my-posts") {
      main.innerHTML = '<div class="cc-card"><h3>My Posts &amp; Analytics</h3><div id="ccSubList">Loading…</div></div>';
      const data = await api("/campus-connect/api/my-posts");
      $("#ccSubList").innerHTML = data.items.length
        ? data.items.map(p => `
          <div style="border:1px solid var(--border);border-radius:14px;padding:14px;margin-bottom:10px;display:grid;gap:6px;background:var(--surface-subtle)">
            <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">
              <strong>${esc(p.title || p.content_text.slice(0, 70) || "Untitled")}</strong>
              <span class="cc-badge">${esc(p.status.toUpperCase())}</span>
            </div>
            <small style="color:var(--muted)">${esc(p.post_type)} · ${esc(p.category)} · Reach: ${p.audience_count} · Views: ${p.views_count} (${p.unique_views_count} unique) · Likes: ${p.likes_count} · Comments: ${p.comments_count}</small>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              ${p.status === "draft" ? `<button type="button" class="cc-btn sm" data-pub-draft="${esc(p.id)}">Publish now</button>` : ""}
              <button type="button" class="cc-btn ghost sm" data-edit-post="${esc(p.id)}">Edit</button>
              <button type="button" class="cc-btn danger sm" data-delete-post="${esc(p.id)}">Delete</button>
            </div>
          </div>`).join("")
        : '<p style="color:var(--muted)">You haven\'t created any posts yet.</p>';
      return;
    }

    if (nav === "notifications") {
      main.innerHTML = '<div class="cc-card"><h3>Notifications <button type="button" class="cc-btn ghost sm" id="ccMarkAllRead">Mark all read</button></h3><div id="ccSubList">Loading…</div></div>';
      const data = await api("/campus-connect/api/notifications");
      updateNotifBadge(data.unread_count);
      $("#ccSubList").innerHTML = data.items.length
        ? data.items.map(n => `
          <div style="padding:11px;border-radius:12px;border:1px solid var(--border);margin-bottom:8px;background:${n.is_read ? "var(--surface-subtle)" : "var(--gold-soft)"};display:flex;justify-content:space-between;gap:10px;align-items:center">
            <div><strong style="display:block;font-size:13.5px">${esc(n.title)}</strong><small style="color:var(--muted)">${esc(n.message)} · ${esc(timeAgo(n.created_at))}</small></div>
            ${n.post_id ? `<button type="button" class="cc-btn ghost sm" data-jump-post="${esc(n.post_id)}" data-read-notif="${esc(n.id)}">View</button>` : ""}
          </div>`).join("")
        : '<p style="color:var(--muted)">No notifications yet.</p>';
      $("#ccMarkAllRead").onclick = async () => { await api("/campus-connect/api/notifications/read-all", { method: "POST" }); switchNav("notifications"); };
      return;
    }

    if (nav === "moderation") {
      main.innerHTML = '<div class="cc-card"><h3>Moderation Queue</h3><div id="ccSubList">Loading…</div></div>';
      const data = await api("/campus-connect/api/reports");
      $("#ccSubList").innerHTML = data.items.length
        ? data.items.map(r => `
          <div style="padding:13px;border-radius:13px;border:1px solid var(--border);margin-bottom:10px;background:var(--surface-subtle);display:grid;gap:6px">
            <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><strong>${esc(r.post_title)}</strong><span class="cc-badge">${esc(r.status)}</span></div>
            <small style="color:var(--muted)">Reason: ${esc(r.reason)} · Reported by ${esc(r.reporter_name)} · ${esc(timeAgo(r.created_at))}</small>
            ${r.details ? `<p style="margin:0;font-size:13px">${esc(r.details)}</p>` : ""}
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <button type="button" class="cc-btn ghost sm" data-mod-id="${esc(r.id)}" data-mod-act="dismiss">Dismiss</button>
              <button type="button" class="cc-btn ghost sm" data-mod-id="${esc(r.id)}" data-mod-act="hide">Hide post</button>
              <button type="button" class="cc-btn danger sm" data-mod-id="${esc(r.id)}" data-mod-act="remove">Remove post</button>
              <button type="button" class="cc-btn sm" data-mod-id="${esc(r.id)}" data-mod-act="restore">Restore</button>
            </div>
          </div>`).join("")
        : '<p style="color:var(--muted)">No reported content.</p>';
      return;
    }

    if (nav === "settings") {
      main.innerHTML = '<div class="cc-card"><h3>Campus Connect Settings &amp; Role Permissions</h3><div id="ccSubList">Loading…</div></div>';
      const { settings } = await api("/campus-connect/api/settings");
      const permRoles = BOOT.all_roles || [];
      const permKeys = ["view_feed", "create_post", "create_announcement", "create_event_post", "target_all_campus", "target_departments", "schedule_post", "upload_attachments", "like", "comment", "pin_post", "moderate_posts", "view_viewer_list"];
      $("#ccSubList").innerHTML = `
        <form id="ccSettingsForm" style="display:grid;gap:14px">
          <div class="cc-grid-2">
            <label class="cc-chip"><input type="checkbox" name="enabled" ${settings.enabled ? "checked" : ""}> Campus Connect Enabled</label>
            <label class="cc-chip"><input type="checkbox" name="student_viewing" ${settings.student_viewing ? "checked" : ""}> Student Viewing</label>
            <label class="cc-chip"><input type="checkbox" name="allow_comments" ${settings.allow_comments ? "checked" : ""}> Allow Comments</label>
            <label class="cc-chip"><input type="checkbox" name="allow_likes" ${settings.allow_likes ? "checked" : ""}> Allow Likes</label>
            <label class="cc-chip"><input type="checkbox" name="allow_viewer_lists" ${settings.allow_viewer_lists ? "checked" : ""}> Allow Viewer Lists</label>
            <label class="cc-chip"><input type="checkbox" name="algorithmic_ranking" ${settings.algorithmic_ranking ? "checked" : ""}> Hybrid Feed Ranking</label>
          </div>
          <div class="cc-field"><label>Categories (comma-separated)</label><input name="categories" value="${esc((settings.categories || []).join(", "))}"></div>
          <div style="overflow-x:auto">
            <table style="width:100%;border-collapse:collapse;font-size:12px">
              <thead><tr><th style="text-align:left;padding:6px">Role</th>${permKeys.map(k => `<th style="padding:6px">${esc(k.replace(/_/g, " "))}</th>`).join("")}</tr></thead>
              <tbody>
                ${permRoles.map(r => `<tr>
                  <td style="padding:6px;font-weight:600">${esc(BOOT.role_labels[r] || r)}</td>
                  ${permKeys.map(k => `<td style="text-align:center;padding:6px"><input type="checkbox" data-perm-role="${esc(r)}" data-perm-key="${esc(k)}" ${settings.permissions?.[r]?.[k] ? "checked" : ""} ${r === "super_admin" ? "disabled" : ""}></td>`).join("")}
                </tr>`).join("")}
              </tbody>
            </table>
          </div>
          <div style="display:flex;gap:10px;align-items:center">
            <button type="submit" class="cc-btn">Save Settings</button>
            <span id="ccSettingsMsg" style="font-size:13px;color:var(--ok)"></span>
          </div>
        </form>`;
      $("#ccSettingsForm").onsubmit = async e => {
        e.preventDefault();
        const f = e.target;
        const permissions = {};
        permRoles.forEach(r => {
          if (r === "super_admin") return;
          permissions[r] = {};
          f.querySelectorAll(`[data-perm-role="${r}"]`).forEach(chk => {
            permissions[r][chk.dataset.permKey] = chk.checked;
          });
        });
        await api("/campus-connect/api/settings", {
          method: "PUT",
          body: {
            enabled: f.enabled.checked,
            student_viewing: f.student_viewing.checked,
            allow_comments: f.allow_comments.checked,
            allow_likes: f.allow_likes.checked,
            allow_viewer_lists: f.allow_viewer_lists.checked,
            algorithmic_ranking: f.algorithmic_ranking.checked,
            categories: f.categories.value.split(",").map(s => s.trim()).filter(Boolean),
            permissions,
          },
        });
        $("#ccSettingsMsg").textContent = "Settings saved!";
      };
    }
  }

  // ─── Rich Text Editor (Word-style) ─────────────────────────────────────────
  let savedSelectionRange = null;

  function saveEditorSelection() {
    const sel = window.getSelection();
    const editor = $("#ccRteEditor");
    if (sel && sel.rangeCount > 0 && editor && editor.contains(sel.anchorNode)) {
      savedSelectionRange = sel.getRangeAt(0).cloneRange();
    }
  }

  function restoreEditorSelection() {
    const editor = $("#ccRteEditor");
    if (!editor) return;
    editor.focus();
    if (savedSelectionRange) {
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(savedSelectionRange);
    }
  }

  function updateRteWordCount() {
    const editor = $("#ccRteEditor");
    const out = $("#ccRteWordCount");
    if (!editor || !out) return;
    const text = (editor.innerText || "").replace(/\u00a0/g, " ").trim();
    const words = text ? text.split(/\s+/).filter(Boolean).length : 0;
    const chars = text.length;
    out.textContent = `${words} word${words === 1 ? "" : "s"} · ${chars} char${chars === 1 ? "" : "s"}`;
  }

  function syncRteToolbarState() {
    const editor = $("#ccRteEditor");
    const toolbar = $("#ccRteToolbar");
    if (!editor || !toolbar) return;
    const sel = window.getSelection();
    if (!sel || !sel.rangeCount || !editor.contains(sel.anchorNode)) return;

    toolbar.querySelectorAll("button[data-cmd]").forEach(btn => {
      try {
        btn.classList.toggle("is-active", document.queryCommandState(btn.dataset.cmd));
      } catch {
        btn.classList.remove("is-active");
      }
    });

    const blockSel = $("#ccRteBlockSelect");
    if (blockSel) {
      try {
        const val = (document.queryCommandValue("formatBlock") || "P").replace(/[<>]/g, "").toUpperCase();
        if (["P", "H1", "H2", "H3", "BLOCKQUOTE"].includes(val)) {
          blockSel.value = val;
        }
      } catch {}
    }

    const sizeSel = $("#ccRteSizeSelect");
    if (sizeSel) {
      try {
        const sz = document.queryCommandValue("fontSize");
        if (["2", "3", "4", "5"].includes(String(sz))) {
          sizeSel.value = String(sz);
        }
      } catch {}
    }
  }

  // Keep text selection alive when clicking toolbar buttons
  $("#ccRteToolbar")?.addEventListener("mousedown", e => {
    if (e.target.closest("button")) {
      saveEditorSelection();
      e.preventDefault();
    }
  });

  $("#ccRteToolbar")?.addEventListener("click", e => {
    const btn = e.target.closest("button");
    if (!btn) return;
    const editor = $("#ccRteEditor");
    restoreEditorSelection();
    if (btn.dataset.cmd) {
      document.execCommand(btn.dataset.cmd, false, null);
    } else if (btn.dataset.block) {
      document.execCommand("formatBlock", false, btn.dataset.block);
    } else if (btn.dataset.action === "highlight") {
      const curr = (document.queryCommandValue("hiliteColor") || document.queryCommandValue("backColor") || "").toLowerCase();
      const isLit = curr && curr !== "transparent" && curr !== "rgba(0, 0, 0, 0)";
      document.execCommand("hiliteColor", false, isLit ? "transparent" : "rgba(158, 126, 82, 0.28)");
    } else if (btn.dataset.action === "link") {
      saveEditorSelection();
      if ($("#ccRteTableBar")) $("#ccRteTableBar").hidden = true;
      const bar = $("#ccRteLinkBar");
      const input = $("#ccRteLinkUrl");
      if (bar && input) {
        bar.hidden = false;
        input.value = "https://";
        input.focus();
        input.select();
      }
    } else if (btn.dataset.action === "code") {
      const sel = window.getSelection().toString();
      document.execCommand("insertHTML", false, `<code>${esc(sel || "code")}</code>`);
    } else if (btn.dataset.action === "table") {
      saveEditorSelection();
      if ($("#ccRteLinkBar")) $("#ccRteLinkBar").hidden = true;
      const tbar = $("#ccRteTableBar");
      if (tbar) {
        tbar.hidden = !tbar.hidden;
        const activeTbl = getActiveEditorTable();
        if ($("#ccRteTableCtx")) $("#ccRteTableCtx").hidden = !activeTbl;
      }
    }
    syncRteToolbarState();
    updateRteWordCount();
  });

  function getActiveEditorTable() {
    const sel = window.getSelection();
    const editor = $("#ccRteEditor");
    if (!sel || !sel.rangeCount || !editor) return null;
    let node = sel.anchorNode;
    if (node && node.nodeType === 3) node = node.parentElement;
    return node && editor.contains(node) ? node.closest("table") : null;
  }

  $("#ccRteTableApply")?.addEventListener("click", () => {
    const rows = Math.max(1, Math.min(15, Number($("#ccRteTableRows")?.value || 3)));
    const cols = Math.max(1, Math.min(8, Number($("#ccRteTableCols")?.value || 3)));
    const withHead = !!$("#ccRteTableHeader")?.checked;
    let html = "<table>";
    if (withHead) {
      html += "<thead><tr>" + Array.from({ length: cols }, (_, c) => `<th>Header ${c + 1}</th>`).join("") + "</tr></thead>";
    }
    html += "<tbody>";
    const bodyRows = withHead ? Math.max(1, rows - 1) : rows;
    for (let r = 0; r < bodyRows; r++) {
      html += "<tr>" + Array.from({ length: cols }, () => "<td>&nbsp;</td>").join("") + "</tr>";
    }
    html += "</tbody></table><p><br></p>";
    if ($("#ccRteTableBar")) $("#ccRteTableBar").hidden = true;
    restoreEditorSelection();
    document.execCommand("insertHTML", false, html);
    updateRteWordCount();
  });

  $("#ccRteTableAddRow")?.addEventListener("click", () => {
    const tbl = getActiveEditorTable();
    if (!tbl) return;
    const tbody = tbl.tBodies[0] || tbl;
    const colCount = tbl.rows[0]?.cells.length || 2;
    const tr = tbody.insertRow(-1);
    for (let i = 0; i < colCount; i++) {
      const td = tr.insertCell(-1);
      td.innerHTML = "&nbsp;";
    }
    updateRteWordCount();
  });

  $("#ccRteTableAddCol")?.addEventListener("click", () => {
    const tbl = getActiveEditorTable();
    if (!tbl) return;
    Array.from(tbl.rows).forEach((row, idx) => {
      if (row.parentElement.tagName === "THEAD") {
        const th = document.createElement("th");
        th.textContent = `Header ${row.cells.length + 1}`;
        row.appendChild(th);
      } else {
        const td = row.insertCell(-1);
        td.innerHTML = "&nbsp;";
      }
    });
    updateRteWordCount();
  });

  $("#ccRteTableDel")?.addEventListener("click", () => {
    const tbl = getActiveEditorTable();
    if (tbl) tbl.remove();
    if ($("#ccRteTableCtx")) $("#ccRteTableCtx").hidden = true;
    updateRteWordCount();
  });

  $("#ccRteTableCancel")?.addEventListener("click", () => {
    if ($("#ccRteTableBar")) $("#ccRteTableBar").hidden = true;
    restoreEditorSelection();
  });

  $("#ccRteEditor")?.addEventListener("keydown", e => {
    if (e.key === "Tab") {
      const sel = window.getSelection();
      const node = sel?.anchorNode?.nodeType === 3 ? sel.anchorNode.parentElement : sel?.anchorNode;
      if (node && node.closest("li")) {
        e.preventDefault();
        document.execCommand(e.shiftKey ? "outdent" : "indent", false, null);
      }
    }
  });

  $("#ccRteBlockSelect")?.addEventListener("change", e => {
    restoreEditorSelection();
    document.execCommand("formatBlock", false, e.target.value);
    syncRteToolbarState();
    updateRteWordCount();
  });

  $("#ccRteSizeSelect")?.addEventListener("change", e => {
    restoreEditorSelection();
    document.execCommand("fontSize", false, e.target.value);
    syncRteToolbarState();
  });

  $("#ccRteLinkApply")?.addEventListener("click", () => {
    const bar = $("#ccRteLinkBar");
    const input = $("#ccRteLinkUrl");
    const url = (input?.value || "").trim();
    if (bar) bar.hidden = true;
    restoreEditorSelection();
    if (url && /^https?:\/\//i.test(url)) {
      document.execCommand("createLink", false, url);
    } else if (url) {
      toast("Enter a valid http:// or https:// URL", "error");
    }
    syncRteToolbarState();
  });

  $("#ccRteLinkCancel")?.addEventListener("click", () => {
    const bar = $("#ccRteLinkBar");
    if (bar) bar.hidden = true;
    restoreEditorSelection();
  });

  $("#ccRteLinkUrl")?.addEventListener("keydown", e => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("#ccRteLinkApply")?.click();
    } else if (e.key === "Escape") {
      e.preventDefault();
      $("#ccRteLinkCancel")?.click();
    }
  });

  $("#ccRteEditor")?.addEventListener("input", () => {
    updateRteWordCount();
    syncRteToolbarState();
  });
  $("#ccRteEditor")?.addEventListener("keyup", syncRteToolbarState);
  $("#ccRteEditor")?.addEventListener("mouseup", syncRteToolbarState);
  document.addEventListener("selectionchange", syncRteToolbarState);

  // ─── Media Upload ─────────────────────────────────────────────────────────

  async function handleFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const prog = $("#ccUploadProgress");
    for (const file of files) {
      prog.textContent = `Uploading ${file.name}…`;
      const fd = new FormData();
      fd.append("file", file);
      try {
        const res = await api("/campus-connect/api/media", { method: "POST", body: fd });
        uploadedMedia.push(res.media);
      } catch (err) {
        $("#ccComposerMsg").textContent = err.message;
      }
    }
    prog.textContent = "";
    renderUploadPreviews();
  }

  function renderUploadPreviews() {
    const grid = $("#ccUploadGrid"), docs = $("#ccUploadDocs");
    if (!grid || !docs) return;
    const imgs = uploadedMedia.filter(m => m.kind === "image");
    const others = uploadedMedia.filter(m => m.kind !== "image");
    grid.innerHTML = imgs.map((m, i) => `
      <div class="cc-upload-thumb">
        <img src="${esc(m.url)}" alt="${esc(m.original_name)}">
        <div class="cc-upload-controls">
          ${i > 0 ? `<button type="button" data-move-media="${esc(m.id)}" data-dir="-1" title="Move left">‹</button>` : ""}
          <button type="button" data-rm-media="${esc(m.id)}" title="Remove">×</button>
        </div>
      </div>`).join("");
    docs.innerHTML = others.map(m => `
      <div class="cc-doc-link">
        <span>📎 ${esc(m.original_name)}</span>
        <button type="button" class="cc-btn danger sm" data-rm-media="${esc(m.id)}">Remove</button>
      </div>`).join("");
  }

  const dz = $("#ccDropzone"), fi = $("#ccFileInput");
  if (dz && fi) {
    dz.onclick = () => fi.click();
    fi.onchange = () => handleFiles(fi.files);
    dz.ondragover = e => { e.preventDefault(); dz.classList.add("dragover"); };
    dz.ondragleave = () => dz.classList.remove("dragover");
    dz.ondrop = e => { e.preventDefault(); dz.classList.remove("dragover"); handleFiles(e.dataTransfer.files); };
  }

  // ─── Hierarchical Audience Tree ───────────────────────────────────────────

  async function loadAudienceTree() {
    if (!audienceTreeData) audienceTreeData = await api("/campus-connect/api/audience/tree");
    renderAudienceTree();
    updateAudiencePreview();
  }

  function renderAudienceTree() {
    const box = $("#ccAudienceTree");
    if (!box || !audienceTreeData) return;
    const q = ($("#ccAudSearch")?.value || "").trim().toLowerCase();
    const isSel = (scope, val, deptId = "") => selectedTargets.some(t => t.scope_type === scope && t.value === val && (t.department_id || "") === deptId);

    let html = `<div style="font-size:12px;font-weight:700;color:var(--muted);margin-bottom:4px">ROLES</div>`;
    audienceTreeData.roles.forEach(r => {
      if (q && !r.label.toLowerCase().includes(q)) return;
      html += `<label class="cc-tree-row"><input type="checkbox" data-aud-chk data-scope="role" data-val="${esc(r.role)}" data-label="${esc(r.label)}" ${isSel("role", r.role) ? "checked" : ""}> <span>${esc(r.label)}</span> <small style="color:var(--muted);margin-left:auto">${r.count}</small></label>`;
    });

    html += `<div style="font-size:12px;font-weight:700;color:var(--muted);margin:8px 0 4px">DEPARTMENTS &amp; CLASSES</div>`;
    audienceTreeData.departments.forEach(d => {
      const matchDept = !q || d.name.toLowerCase().includes(q) || d.code.toLowerCase().includes(q);
      if (!matchDept && !d.programmes.some(p => p.name.toLowerCase().includes(q))) return;
      html += `
      <div class="cc-tree-dept">
        <div class="cc-tree-row">
          ${d.programmes.length ? `<button type="button" class="cc-tree-toggle" data-tree-exp>+</button>` : '<span style="width:20px"></span>'}
          <input type="checkbox" data-aud-chk data-scope="department" data-val="${esc(d.id)}" data-label="${esc(d.name)}" ${isSel("department", d.id) ? "checked" : ""}>
          <span><strong>${esc(d.name)}</strong></span>
          <small style="color:var(--muted);margin-left:auto">${d.count}</small>
        </div>
        <div class="cc-tree-node" hidden>
          ${d.programmes.map(p => `
            <div>
              <div class="cc-tree-row">
                ${p.years.length ? `<button type="button" class="cc-tree-toggle" data-tree-exp>+</button>` : '<span style="width:20px"></span>'}
                <input type="checkbox" data-aud-chk data-scope="programme" data-val="${esc(p.name)}" data-dept="${esc(d.id)}" data-label="${esc(d.name)} · ${esc(p.name)}" ${isSel("programme", p.name, d.id) ? "checked" : ""}>
                <span>${esc(p.name)}</span>
              </div>
              <div class="cc-tree-node" hidden>
                ${p.years.map(y => `
                  <div>
                    <div class="cc-tree-row">
                      ${y.classes.length ? `<button type="button" class="cc-tree-toggle" data-tree-exp>+</button>` : '<span style="width:20px"></span>'}
                      <input type="checkbox" data-aud-chk data-scope="year" data-val="${esc(y.name)}" data-dept="${esc(d.id)}" data-label="${esc(d.code || d.name)} · Year ${esc(y.name)}" ${isSel("year", y.name, d.id) ? "checked" : ""}>
                      <span>Year ${esc(y.name)}</span>
                    </div>
                    <div class="cc-tree-node" hidden>
                      ${y.classes.map(c => `
                        <label class="cc-tree-row">
                          <input type="checkbox" data-aud-chk data-scope="class" data-val="${esc(c.name)}" data-dept="${esc(d.id)}" data-label="${esc(d.code || d.name)} · ${esc(c.name)}" ${isSel("class", c.name, d.id) ? "checked" : ""}>
                          <span>${esc(c.name)} ${c.sections.length ? `(${c.sections.join(", ")})` : ""}</span>
                        </label>`).join("")}
                    </div>
                  </div>`).join("")}
              </div>
            </div>`).join("")}
        </div>
      </div>`;
    });
    box.innerHTML = html;
  }

  async function updateAudiencePreview() {
    const type = document.querySelector('input[name="ccAudType"]:checked')?.value || "selected";
    $("#ccAudienceBox").hidden = type === "all";
    $("#ccAudChips").innerHTML = selectedTargets.map((t, i) => `<span class="cc-tag">${esc(t.label)} <button type="button" style="border:0;background:none;cursor:pointer" data-rm-aud="${i}">×</button></span>`).join("");
    try {
      const res = await api("/campus-connect/api/audience/preview", {
        method: "POST",
        body: { audience_type: type, audience_targets: selectedTargets },
      });
      $("#ccAudienceEstimate").textContent = `Selected audience: ${res.count} users`;
    } catch (err) {
      $("#ccAudienceEstimate").textContent = err.message;
    }
  }

  // ─── Composer Open & Submit ───────────────────────────────────────────────

  function clearComposerErrors() {
    const msg = $("#ccComposerMsg");
    if (msg) { msg.textContent = ""; msg.hidden = true; }
    document.querySelectorAll("#ccComposerForm .cc-field-error").forEach(el => el.classList.remove("cc-field-error"));
    document.querySelectorAll("#ccComposerForm .cc-field-err-hint").forEach(el => el.remove());
  }

  function showComposerFieldError(targetEl, message) {
    const msg = $("#ccComposerMsg");
    if (msg) {
      msg.textContent = message;
      msg.hidden = false;
    }
    if (targetEl) {
      targetEl.classList.add("cc-field-error");
      const hint = document.createElement("div");
      hint.className = "cc-field-err-hint";
      hint.textContent = message;
      targetEl.insertAdjacentElement("afterend", hint);
      targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
      if (typeof targetEl.focus === "function") targetEl.focus({ preventScroll: true });
    } else if (msg) {
      msg.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  async function openComposer(mode = "POST", editPost = null) {
    clearComposerErrors();
    $("#ccEditPostId").value = editPost ? editPost.id : "";
    $("#ccComposerTitle").textContent = editPost ? "Edit Post" : (mode === "ANNOUNCEMENT" ? "New Announcement" : "Create Post");
    if ($("#ccPostType").querySelector(`option[value="${mode}"]`)) $("#ccPostType").value = mode;
    $("#ccAnnouncementOpts").hidden = $("#ccPostType").value !== "ANNOUNCEMENT";
    $("#ccPostTitle").value = editPost ? (editPost.title || "") : "";
    $("#ccPostCategory").value = editPost ? (editPost.category || "General") : "General";
    $("#ccRteEditor").innerHTML = editPost ? (editPost.content_html || "") : "";
    if ($("#ccRteLinkBar")) $("#ccRteLinkBar").hidden = true;
    if ($("#ccRteTableBar")) $("#ccRteTableBar").hidden = true;
    if ($("#ccRteBlockSelect")) $("#ccRteBlockSelect").value = "P";
    if ($("#ccRteSizeSelect")) $("#ccRteSizeSelect").value = "3";
    savedSelectionRange = null;
    updateRteWordCount();
    $("#ccTagInput").value = editPost ? (editPost.tags || []).join(", ") : "";
    if ($("#ccPhotoRatio")) $("#ccPhotoRatio").value = editPost ? (editPost.photo_ratio || "original") : "original";
    uploadedMedia = editPost ? [...(editPost.media || [])] : [];
    renderUploadPreviews();

    if (!approvedEvents.length) {
      api("/campus-connect/api/events").then(d => {
        approvedEvents = d.items || [];
        const sel = $("#ccEventLinkSelect");
        if (sel) sel.innerHTML = '<option value="">None</option>' + approvedEvents.map(e => `<option value="${esc(e.id)}">${esc(e.title)} (${esc(e.date)})</option>`).join("");
      }).catch(() => {});
    }

    $("#ccComposerModal").showModal();
    await loadAudienceTree();
  }

  async function submitPost(status) {
    clearComposerErrors();
    const editId = $("#ccEditPostId").value;
    const postType = $("#ccPostType").value;
    const title = $("#ccPostTitle").value.trim();
    const editorEl = $("#ccRteEditor");
    const plainText = (editorEl?.innerText || "").replace(/\u00a0/g, " ").trim();
    const audType = document.querySelector('input[name="ccAudType"]:checked')?.value || "selected";
    const schedVal = $("#ccScheduleAt")?.value || null;

    if (postType === "ANNOUNCEMENT" && !title) {
      showComposerFieldError($("#ccPostTitle"), "Please enter a title for your announcement.");
      return;
    }
    if (!plainText && uploadedMedia.length === 0) {
      showComposerFieldError(editorEl?.closest(".cc-rte-wrap") || editorEl, "Please write some content or attach media before publishing.");
      return;
    }
    if (status === "published" && audType === "selected" && selectedTargets.length === 0) {
      showComposerFieldError($("#ccAudienceBox"), "Please select at least one target audience (department, year, or role).");
      return;
    }

    const payload = {
      post_type: postType,
      category: $("#ccPostCategory").value,
      title,
      content_html: editorEl.innerHTML,
      priority: $("#ccPostPriority")?.value || "NORMAL",
      pinned: $("#ccPostPinned")?.checked || false,
      expires_at: $("#ccPostExpires")?.value || null,
      scheduled_for: schedVal,
      photo_ratio: $("#ccPhotoRatio")?.value || "original",
      tags: $("#ccTagInput").value.split(",").map(s => s.trim()).filter(Boolean),
      media_ids: uploadedMedia.map(m => m.id),
      event_id: $("#ccEventLinkSelect")?.value || null,
      audience_type: audType,
      audience_targets: selectedTargets,
      status: schedVal && status === "published" ? "scheduled" : status,
    };

    const overlay = $("#ccPublishOverlay");
    const grid = $("#ccPubGrid");
    const tick = $("#ccPubTick");
    const pubTitle = $("#ccPubTitle");
    const pubSub = $("#ccPubSub");
    const isDraft = payload.status === "draft";
    const isSched = payload.status === "scheduled";

    if (overlay && grid && tick) {
      overlay.classList.remove("is-leaving");
      grid.hidden = false;
      tick.hidden = true;
      pubTitle.textContent = isDraft ? "Saving draft…" : (isSched ? "Scheduling post…" : "Publishing your post…");
      pubSub.textContent = isDraft ? "Keeping your work safe" : "Delivering to your selected campus audience";
      overlay.hidden = false;
    }

    try {
      if (editId) {
        await api(`/campus-connect/api/posts/${editId}`, { method: "PUT", body: payload });
      } else {
        await api("/campus-connect/api/posts", { method: "POST", body: payload });
      }

      if (overlay && grid && tick) {
        grid.hidden = true;
        tick.hidden = false;
        pubTitle.textContent = isDraft ? "Draft saved!" : (isSched ? "Post scheduled!" : "Posted to Campus Connect!");
        pubSub.textContent = "Returning to your feed…";
        await new Promise(r => setTimeout(r, 1250));
        overlay.classList.add("is-leaving");
        setTimeout(() => { overlay.hidden = true; }, 320);
      }

      $("#ccComposerModal").close();
      if (activeNav === "my-posts") await switchNav("my-posts");
      else await loadFeed(true);
      await loadHighlights();
    } catch (err) {
      if (overlay) overlay.hidden = true;
      const em = err.message || "Could not publish post.";
      const low = em.toLowerCase();
      if (low.includes("title")) showComposerFieldError($("#ccPostTitle"), em);
      else if (low.includes("audience") || low.includes("target")) showComposerFieldError($("#ccAudienceBox"), em);
      else if (low.includes("schedule")) showComposerFieldError($("#ccScheduleAt"), em);
      else if (low.includes("content") || low.includes("body")) showComposerFieldError(editorEl?.closest(".cc-rte-wrap"), em);
      else showComposerFieldError(null, em);
    }
  }

  // ─── Event Delegation ─────────────────────────────────────────────────────

  document.addEventListener("click", async e => {
    const t = e.target;

    // Close open post menus when clicking elsewhere
    if (!t.closest(".cc-post-menu-wrap")) {
      document.querySelectorAll(".cc-menu-pop").forEach(m => { m.hidden = true; });
    }

    const menuBtn = t.closest("[data-menu-toggle]");
    if (menuBtn) {
      const pop = $(`#ccMenu-${menuBtn.dataset.menuToggle}`);
      if (pop) pop.hidden = !pop.hidden;
      return;
    }

    const navBtn = t.closest("#ccNavTabs [data-nav]");
    if (navBtn) { switchNav(navBtn.dataset.nav); return; }

    const filterBtn = t.closest("#ccFeedFilters [data-filter]");
    if (filterBtn) {
      feedTab = filterBtn.dataset.filter;
      document.querySelectorAll("#ccFeedFilters [data-filter]").forEach(c => c.classList.toggle("on", c === filterBtn));
      loadFeed(true);
      return;
    }

    const tagBtn = t.closest("[data-tag-click]");
    if (tagBtn) {
      feedTag = tagBtn.dataset.tagClick;
      $("#ccActiveTagLabel").textContent = `#${feedTag}`;
      $("#ccActiveTagBanner").hidden = false;
      if (activeNav !== "feed") switchNav("feed"); else loadFeed(true);
      return;
    }

    const lb = t.closest("[data-lightbox]");
    if (lb) {
      $("#ccLightboxImg").src = lb.dataset.lightbox;
      $("#ccLightbox").hidden = false;
      return;
    }

    // Optimistic Like
    const likeBtn = t.closest("[data-like-btn]");
    if (likeBtn) {
      const pid = likeBtn.dataset.likeBtn;
      const cntEl = $(`[data-like-count="${pid}"]`);
      const wasLiked = likeBtn.classList.contains("liked");
      const prevCnt = Number(cntEl?.textContent || 0);
      likeBtn.classList.toggle("liked", !wasLiked);
      if (cntEl) cntEl.textContent = Math.max(0, prevCnt + (wasLiked ? -1 : 1));
      try {
        const res = await api(`/campus-connect/api/posts/${pid}/like`, { method: "POST" });
        likeBtn.classList.toggle("liked", res.liked);
        if (cntEl) cntEl.textContent = res.likes_count;
      } catch (_) {
        likeBtn.classList.toggle("liked", wasLiked);
        if (cntEl) cntEl.textContent = prevCnt;
      }
      return;
    }

    // Optimistic Save
    const saveBtn = t.closest("[data-save-btn]");
    if (saveBtn) {
      const pid = saveBtn.dataset.saveBtn;
      const wasSaved = saveBtn.classList.contains("saved");
      saveBtn.classList.toggle("saved", !wasSaved);
      saveBtn.querySelector("span").textContent = !wasSaved ? "Saved" : "Save";
      try {
        const res = await api(`/campus-connect/api/posts/${pid}/save`, { method: "POST" });
        saveBtn.classList.toggle("saved", res.saved);
        saveBtn.querySelector("span").textContent = res.saved ? "Saved" : "Save";
      } catch (_) {
        saveBtn.classList.toggle("saved", wasSaved);
        saveBtn.querySelector("span").textContent = wasSaved ? "Saved" : "Save";
      }
      return;
    }

    // Share / Copy link
    const shareBtn = t.closest("[data-share-btn], [data-copy-link]");
    if (shareBtn) {
      const pid = shareBtn.dataset.shareBtn || shareBtn.dataset.copyLink;
      const url = `${location.origin}/campus-connect/?post=${pid}`;
      navigator.clipboard?.writeText(url);
      api(`/campus-connect/api/posts/${pid}/share`, { method: "POST" }).catch(() => {});
      alert("Post link copied to clipboard!");
      return;
    }

    // Comments Sheet
    const cBtn = t.closest("[data-open-comments]");
    if (cBtn) {
      const pid = cBtn.dataset.openComments;
      $("#ccSheetTitle").textContent = "Comments";
      $("#ccSheetBody").innerHTML = '<div style="color:var(--muted)">Loading comments…</div>';
      $("#ccSheetModal").showModal();
      const renderComments = async () => {
        const data = await api(`/campus-connect/api/posts/${pid}/comments`);
        const roots = data.items.filter(c => !c.parent_id);
        const replies = {};
        data.items.filter(c => c.parent_id).forEach(r => { (replies[r.parent_id] ||= []).push(r); });
        const itemHtml = (c, isReply = false) => `
          <div class="cc-comment-item ${isReply ? "cc-comment-reply" : ""}">
            <div style="display:flex;justify-content:space-between;gap:8px">
              <strong style="font-size:13px">${esc(c.author_name)} <small style="font-weight:400;color:var(--muted)">· ${esc(c.author_role)}</small></strong>
              <span style="font-size:11px;color:var(--muted)">${esc(timeAgo(c.created_at))}</span>
            </div>
            <p style="margin:0;font-size:13.5px">${esc(c.text)}</p>
            <div style="display:flex;gap:10px;font-size:11.5px">
              ${!isReply && BOOT.perms.comment ? `<button type="button" style="border:0;background:none;color:var(--ink);font-weight:600;cursor:pointer;padding:0" data-reply-to="${esc(c.id)}" data-reply-name="${esc(c.author_name)}">Reply</button>` : ""}
              ${c.can_delete ? `<button type="button" style="border:0;background:none;color:var(--danger);cursor:pointer;padding:0" data-del-comment="${esc(c.id)}">Delete</button>` : ""}
            </div>
          </div>`;
        $("#ccSheetBody").innerHTML = `
          <div style="display:grid;gap:8px;max-height:360px;overflow-y:auto">
            ${roots.length ? roots.map(c => itemHtml(c) + (replies[c.id] || []).map(r => itemHtml(r, true)).join("")).join("") : '<p style="color:var(--muted)">No comments yet. Be the first to comment.</p>'}
          </div>
          ${BOOT.perms.comment ? `
          <form id="ccCommentForm" style="display:grid;gap:8px;margin-top:8px">
            <input type="hidden" id="ccReplyParentId">
            <div id="ccReplyBanner" hidden style="font-size:12px;color:var(--muted)">Replying to <strong id="ccReplyName"></strong> <button type="button" id="ccCancelReply" style="border:0;background:none;cursor:pointer">×</button></div>
            <div style="display:flex;gap:8px"><input id="ccCommentInput" placeholder="Write a comment…" maxlength="1000" required style="flex:1"><button type="submit" class="cc-btn">Post</button></div>
          </form>` : ""}`;
        $("#ccSheetBody").querySelectorAll("[data-reply-to]").forEach(b => b.onclick = () => {
          $("#ccReplyParentId").value = b.dataset.replyTo;
          $("#ccReplyName").textContent = b.dataset.replyName;
          $("#ccReplyBanner").hidden = false;
          $("#ccCommentInput").focus();
        });
        $("#ccCancelReply")?.addEventListener("click", () => { $("#ccReplyParentId").value = ""; $("#ccReplyBanner").hidden = true; });
        $("#ccSheetBody").querySelectorAll("[data-del-comment]").forEach(b => b.onclick = async () => {
          const r = await api(`/campus-connect/api/comments/${b.dataset.delComment}`, { method: "DELETE" });
          const ccEl = $(`[data-comment-count="${pid}"]`); if (ccEl) ccEl.textContent = r.comments_count;
          renderComments();
        });
        $("#ccCommentForm")?.addEventListener("submit", async ev => {
          ev.preventDefault();
          const res = await api(`/campus-connect/api/posts/${pid}/comments`, {
            method: "POST",
            body: { text: $("#ccCommentInput").value.trim(), parent_id: $("#ccReplyParentId").value || null },
          });
          const ccEl = $(`[data-comment-count="${pid}"]`); if (ccEl) ccEl.textContent = res.comments_count;
          renderComments();
        });
      };
      renderComments();
      return;
    }

    // Likes List
    const lBtn = t.closest("[data-open-likes]");
    if (lBtn) {
      $("#ccSheetTitle").textContent = "Likes";
      $("#ccSheetBody").innerHTML = "Loading…";
      $("#ccSheetModal").showModal();
      const data = await api(`/campus-connect/api/posts/${lBtn.dataset.openLikes}/likes`);
      $("#ccSheetBody").innerHTML = data.items.length
        ? data.items.map(u => `<div style="display:flex;align-items:center;gap:10px;padding:6px 0"><span class="cc-avatar" style="width:34px;height:34px;font-size:12px">${esc(initials(u.name))}</span><div><strong style="font-size:13.5px;display:block">${esc(u.name)}</strong><small style="color:var(--muted)">${esc(u.role)}${u.department ? " · " + esc(u.department) : ""}</small></div></div>`).join("")
        : '<p style="color:var(--muted)">No likes yet.</p>';
      return;
    }

    // Viewers List (Read Receipts)
    const vBtn = t.closest("[data-open-viewers]");
    if (vBtn) {
      $("#ccSheetTitle").textContent = "Post Viewers";
      $("#ccSheetBody").innerHTML = "Loading…";
      $("#ccSheetModal").showModal();
      try {
        const data = await api(`/campus-connect/api/posts/${vBtn.dataset.openViewers}/viewers`);
        $("#ccSheetBody").innerHTML = `<div style="font-size:13px;font-weight:700;margin-bottom:6px">Post Views: ${data.views_count} (${data.unique_views_count} unique)</div>` +
          (data.items.length ? data.items.map(u => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--border)"><div><strong style="font-size:13.5px;display:block">${esc(u.name)}</strong><small style="color:var(--muted)">${esc(u.designation)}${u.department ? " · " + esc(u.department) : ""}</small></div><small style="color:var(--muted)">${esc(timeAgo(u.viewed_at))}</small></div>`).join("") : '<p style="color:var(--muted)">No views recorded yet.</p>');
      } catch (err) {
        $("#ccSheetBody").innerHTML = `<p style="color:var(--danger)">${esc(err.message)}</p>`;
      }
      return;
    }

    // Report Post
    const rBtn = t.closest("[data-report-post]");
    if (rBtn) {
      const pid = rBtn.dataset.reportPost;
      $("#ccSheetTitle").textContent = "Report Content";
      $("#ccSheetBody").innerHTML = `
        <form id="ccReportForm" style="display:grid;gap:12px">
          <div class="cc-field"><label>Reason</label><select name="reason">${(BOOT.report_reasons || []).map(r => `<option>${esc(r)}</option>`).join("")}</select></div>
          <div class="cc-field"><label>Details (optional)</label><textarea name="details" rows="3" maxlength="500"></textarea></div>
          <button type="submit" class="cc-btn danger">Submit Report</button>
        </form>`;
      $("#ccSheetModal").showModal();
      $("#ccReportForm").onsubmit = async ev => {
        ev.preventDefault();
        await api("/campus-connect/api/reports", { method: "POST", body: { post_id: pid, reason: ev.target.reason.value, details: ev.target.details.value } });
        $("#ccSheetModal").close();
        alert("Report submitted for administrator review.");
      };
      return;
    }

    // Pin / Delete / Edit / Draft Publish / Moderation
    const pinBtn = t.closest("[data-pin-post]");
    if (pinBtn) { await api(`/campus-connect/api/posts/${pinBtn.dataset.pinPost}/pin`, { method: "POST" }); loadFeed(true); loadHighlights(); return; }

    const delBtn = t.closest("[data-delete-post]");
    if (delBtn) {
      if (!confirm("Delete this post?")) return;
      await api(`/campus-connect/api/posts/${delBtn.dataset.deletePost}`, { method: "DELETE" });
      if (activeNav === "my-posts") switchNav("my-posts"); else loadFeed(true);
      return;
    }

    const editBtn = t.closest("[data-edit-post]");
    if (editBtn) {
      const data = await api(`/campus-connect/api/posts/${editBtn.dataset.editPost}`);
      openComposer(data.post.post_type, data.post);
      return;
    }

    const pubDraft = t.closest("[data-pub-draft]");
    if (pubDraft) {
      await api(`/campus-connect/api/posts/${pubDraft.dataset.pubDraft}`, { method: "PUT", body: { status: "published" } });
      switchNav("my-posts");
      return;
    }

    const modBtn = t.closest("[data-mod-id]");
    if (modBtn) {
      await api(`/campus-connect/api/reports/${modBtn.dataset.modId}/moderate`, { method: "POST", body: { action: modBtn.dataset.modAct } });
      switchNav("moderation");
      return;
    }

    const jumpBtn = t.closest("[data-jump-post]");
    if (jumpBtn) {
      if (jumpBtn.dataset.readNotif) api(`/campus-connect/api/notifications/${jumpBtn.dataset.readNotif}/read`, { method: "POST" }).catch(() => {});
      const data = await api(`/campus-connect/api/posts/${jumpBtn.dataset.jumpPost}`);
      $("#ccSheetTitle").textContent = data.post.title || "Post";
      $("#ccSheetBody").innerHTML = renderPostCard(data.post);
      $("#ccSheetModal").showModal();
      return;
    }

    // Audience Tree expand/collapse & checkbox selection
    const expBtn = t.closest("[data-tree-exp]");
    if (expBtn) {
      const child = expBtn.closest("div").nextElementSibling;
      if (child) {
        child.hidden = !child.hidden;
        expBtn.textContent = child.hidden ? "+" : "−";
      }
      return;
    }

    const rmAud = t.closest("[data-rm-aud]");
    if (rmAud) {
      selectedTargets.splice(Number(rmAud.dataset.rmAud), 1);
      renderAudienceTree(); updateAudiencePreview();
      return;
    }

    const rmMedia = t.closest("[data-rm-media]");
    if (rmMedia) {
      uploadedMedia = uploadedMedia.filter(m => m.id !== rmMedia.dataset.rmMedia);
      renderUploadPreviews();
      return;
    }
    const mvMedia = t.closest("[data-move-media]");
    if (mvMedia) {
      const idx = uploadedMedia.findIndex(m => m.id === mvMedia.dataset.moveMedia);
      if (idx > 0) {
        [uploadedMedia[idx - 1], uploadedMedia[idx]] = [uploadedMedia[idx], uploadedMedia[idx - 1]];
        renderUploadPreviews();
      }
    }
  });

  document.addEventListener("change", e => {
    const chk = e.target.closest("[data-aud-chk]");
    if (!chk) return;
    const item = {
      scope_type: chk.dataset.scope,
      value: chk.dataset.val,
      department_id: chk.dataset.dept || "",
      label: chk.dataset.label,
    };
    if (chk.checked) {
      if (!selectedTargets.some(t => t.scope_type === item.scope_type && t.value === item.value && (t.department_id || "") === item.department_id)) {
        selectedTargets.push(item);
      }
    } else {
      selectedTargets = selectedTargets.filter(t => !(t.scope_type === item.scope_type && t.value === item.value && (t.department_id || "") === item.department_id));
    }
    updateAudiencePreview();
  });

  // ─── Wire Controls ────────────────────────────────────────────────────────

  $("#ccNewPostBtn")?.addEventListener("click", () => openComposer("POST"));
  $("#ccNewAnnBtn")?.addEventListener("click", () => openComposer("ANNOUNCEMENT"));
  $("#ccComposerClose")?.addEventListener("click", () => $("#ccComposerModal").close());
  $("#ccComposerCancel")?.addEventListener("click", () => $("#ccComposerModal").close());
  $("#ccPostType")?.addEventListener("change", () => {
    $("#ccAnnouncementOpts").hidden = $("#ccPostType").value !== "ANNOUNCEMENT";
  });
  $("#ccComposerForm")?.addEventListener("submit", e => { e.preventDefault(); submitPost("published"); });
  $("#ccSaveDraftBtn")?.addEventListener("click", () => submitPost("draft"));

  $("#ccPreviewPostBtn")?.addEventListener("click", () => {
    const fakePost = {
      id: "preview",
      post_type: $("#ccPostType").value,
      title: $("#ccPostTitle").value.trim(),
      content_html: $("#ccRteEditor").innerHTML,
      content_text: $("#ccRteEditor").innerText,
      category: $("#ccPostCategory").value,
      priority: $("#ccPostPriority")?.value || "NORMAL",
      pinned: $("#ccPostPinned")?.checked || false,
      photo_ratio: $("#ccPhotoRatio")?.value || "original",
      tags: $("#ccTagInput").value.split(",").map(s => s.trim()).filter(Boolean),
      audience_type: document.querySelector('input[name="ccAudType"]:checked')?.value || "selected",
      audience_targets: selectedTargets,
      media: uploadedMedia,
      author: { name: "You (Preview)", designation: BOOT.role_labels[BOOT.role] || "Author", verified: true },
      likes_count: 0, comments_count: 0, views_count: 0, published_at: new Date().toISOString(),
    };
    $("#ccPreviewBody").innerHTML = `<div id="ccPreviewFrame" style="margin:0 auto;max-width:680px">${renderPostCard(fakePost)}</div>`;
    $("#ccPreviewModal").showModal();
  });
  $("#ccPreviewDesktop")?.addEventListener("click", () => { $("#ccPreviewFrame").style.maxWidth = "680px"; });
  $("#ccPreviewMobile")?.addEventListener("click", () => { $("#ccPreviewFrame").style.maxWidth = "375px"; });
  $("#ccPreviewClose")?.addEventListener("click", () => $("#ccPreviewModal").close());

  $("#ccSheetClose")?.addEventListener("click", () => $("#ccSheetModal").close());
  $("#ccLightboxClose")?.addEventListener("click", () => { $("#ccLightbox").hidden = true; });
  $("#ccLightbox")?.addEventListener("click", e => { if (e.target === $("#ccLightbox")) $("#ccLightbox").hidden = true; });

  $("#ccNotifBtn")?.addEventListener("click", () => switchNav("notifications"));
  $("#ccLoadMoreBtn")?.addEventListener("click", () => { feedPage += 1; loadFeed(false); });
  $("#ccCategoryFilter")?.addEventListener("change", e => { feedCategory = e.target.value; loadFeed(true); });
  $("#ccClearTagBtn")?.addEventListener("click", () => { feedTag = ""; $("#ccActiveTagBanner").hidden = true; loadFeed(true); });

  let searchTimer;
  $("#ccSearchInput")?.addEventListener("input", e => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { feedSearch = e.target.value.trim(); loadFeed(true); }, 350);
  });

  document.querySelectorAll('input[name="ccAudType"]').forEach(r => r.addEventListener("change", updateAudiencePreview));
  $("#ccAudSearch")?.addEventListener("input", renderAudienceTree);
  $("#ccAudExpandAll")?.addEventListener("click", () => {
    $("#ccAudienceTree").querySelectorAll(".cc-tree-node").forEach(n => { n.hidden = false; });
    $("#ccAudienceTree").querySelectorAll("[data-tree-exp]").forEach(b => { b.textContent = "−"; });
  });
  $("#ccAudCollapseAll")?.addEventListener("click", () => {
    $("#ccAudienceTree").querySelectorAll(".cc-tree-node").forEach(n => { n.hidden = true; });
    $("#ccAudienceTree").querySelectorAll("[data-tree-exp]").forEach(b => { b.textContent = "+"; });
  });
  $("#ccAudClear")?.addEventListener("click", () => { selectedTargets = []; renderAudienceTree(); updateAudiencePreview(); });

  function updateNotifBadge(n) {
    const el = $("#ccNotifCount");
    if (!el) return;
    el.hidden = !n;
    el.textContent = String(n || 0);
  }

  // Boot
  (async function boot() {
    const splash = $("#ccSplash");
    const splashStart = performance.now();
    const dismissSplash = () => {
      if (!splash || splash.classList.contains("is-leaving")) return;
      const elapsed = performance.now() - splashStart;
      const wait = Math.max(0, 5000 - elapsed);
      setTimeout(() => {
        splash.classList.add("is-leaving");
        setTimeout(() => splash.remove(), 420);
      }, wait);
    };
    setTimeout(dismissSplash, 5500);

    api("/campus-connect/api/notifications").then(d => updateNotifBadge(d.unread_count)).catch(() => {});
    if (root.dataset.initialPost) {
      api(`/campus-connect/api/posts/${root.dataset.initialPost}`).then(d => {
        $("#ccSheetTitle").textContent = d.post.title || "Post";
        $("#ccSheetBody").innerHTML = renderPostCard(d.post);
        $("#ccSheetModal").showModal();
      }).catch(() => {});
    }
    try {
      await switchNav(activeNav || "feed");
    } finally {
      dismissSplash();
    }
  })();
})();
