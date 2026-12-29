/**
 * complaints.js — COREX Complaint Workspace
 * Single source of truth for all complaint interactions.
 */
(function () {
  "use strict";

  function init() {

    // ─── Helpers ──────────────────────────────────────────────────────────────

    function currentParams() {
      return new URLSearchParams(window.location.search);
    }

    function navigateWithParams(params) {
      var qs = params.toString();
      window.location.assign(window.location.pathname + (qs ? "?" + qs : ""));
    }

    var NON_FILTER_PARAMS = new Set(["view", "page", "page_size", "sort", "q"]);

    // ─── 1. Sidebar toggle ────────────────────────────────────────────────────

    (function initSidebar() {
      var app = document.querySelector(".cx-app");
      var toggle = document.getElementById("sidebar-toggle");
      var mobileToggle = document.getElementById("sidebar-toggle-mobile");
      var mobileClose = document.getElementById("sidebar-close-mobile");
      var scrim = document.getElementById("sidebar-scrim");
      var main = app && app.querySelector(".cx-main");
      if (!app || (!toggle && !mobileToggle)) return;

      function setMobileMenu(open, restoreFocus) {
        app.classList.toggle("sidebar-open", open);
        if (scrim) scrim.classList.toggle("cx-hidden", !open);
        if (main) main.inert = open;
        if (mobileToggle) mobileToggle.setAttribute("aria-expanded", String(open));
        document.documentElement.classList.toggle("cx-sidebar-open", open);
        document.body.classList.toggle("cx-sidebar-open", open);
        if (open && mobileClose) mobileClose.focus();
        else if (!open && restoreFocus && mobileToggle) mobileToggle.focus();
      }

      function toggleMenu() {
        if (window.matchMedia("(max-width: 900px)").matches) {
          setMobileMenu(!app.classList.contains("sidebar-open"), true);
        } else {
          app.classList.toggle("sidebar-collapsed");
        }
      }

      if (toggle) toggle.addEventListener("click", toggleMenu);
      if (mobileToggle) mobileToggle.addEventListener("click", toggleMenu);
      if (mobileClose) mobileClose.addEventListener("click", function () { setMobileMenu(false, true); });
      if (scrim) scrim.addEventListener("click", function () { setMobileMenu(false, true); });
      app.querySelectorAll(".cx-nav a").forEach(function (link) {
        link.addEventListener("click", function () { setMobileMenu(false, false); });
      });
      document.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && app.classList.contains("sidebar-open")) {
          setMobileMenu(false, true);
        }
      });
      window.addEventListener("resize", function () {
        if (!window.matchMedia("(max-width: 900px)").matches) {
          setMobileMenu(false, false);
        }
      });
    })();

    // ─── 2. Advanced Filter Drawer ────────────────────────────────────────────

    (function initDrawer() {
      var btn = document.getElementById("advanced-filters-btn");
      var drawer = document.getElementById("cx-drawer");
      var overlay = document.getElementById("cx-drawer-overlay");
      var closeBtn = document.getElementById("cx-drawer-close");
      var resetBtn = document.getElementById("cx-drawer-reset");
      var applyBtn = document.getElementById("cx-drawer-apply");
      if (!drawer) return;

      function openDrawer() {
        drawer.classList.add("open");
        if (overlay) overlay.classList.add("open");
        document.body.style.overflow = "hidden";
      }

      function closeDrawer() {
        drawer.classList.remove("open");
        if (overlay) overlay.classList.remove("open");
        document.body.style.overflow = "";
      }

      if (btn) btn.addEventListener("click", openDrawer);
      if (overlay) overlay.addEventListener("click", closeDrawer);
      if (closeBtn) closeBtn.addEventListener("click", closeDrawer);
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && drawer.classList.contains("open")) closeDrawer();
      });

      if (resetBtn) {
        resetBtn.addEventListener("click", function () {
          drawer.querySelectorAll("[data-filter]").forEach(function (el) {
            if (el.type === "checkbox") {
              el.checked = false;
            } else if (el.tagName === "SELECT") {
              el.selectedIndex = 0;
            } else {
              el.value = "";
            }
          });
        });
      }

      if (applyBtn) {
        applyBtn.addEventListener("click", function () {
          var params = currentParams();
          params.set("page", "1");
          drawer.querySelectorAll("[data-filter]").forEach(function (el) {
            var name = el.getAttribute("name");
            if (name) params.delete(name);
          });
          drawer.querySelectorAll("[data-filter]").forEach(function (el) {
            var name = el.getAttribute("name");
            if (!name) return;
            if (el.type === "checkbox") {
              if (el.checked) params.set(name, el.value || "1");
            } else {
              var val = el.value ? el.value.trim() : "";
              if (val) params.set(name, val);
            }
          });
          closeDrawer();
          navigateWithParams(params);
        });
      }
    })();

    // ─── 3. Single-filter Chip Removal (no duplicate chips!) ──────────────────

    (function initChipRemoval() {
      document.querySelectorAll("[data-remove-filter]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          var key = btn.getAttribute("data-remove-filter");
          var params = currentParams();
          params.delete(key);
          params.set("page", "1");
          navigateWithParams(params);
        });
      });
    })();

    // ─── 4. Saved Views ───────────────────────────────────────────────────────

    (function initSavedViews() {
      var btns = document.querySelectorAll(".cx-saved-view-btn");
      if (!btns.length) return;

      var cur = currentParams();

      btns.forEach(function (btn) {
        var raw = btn.getAttribute("data-params");
        if (!raw) return;
        var viewParams;
        try { viewParams = JSON.parse(raw); } catch (e) { return; }

        var activeFilterKeys = Array.from(cur.keys()).filter(function (k) {
          return !NON_FILTER_PARAMS.has(k) && cur.get(k);
        });
        var expectedFilterKeys = Object.keys(viewParams).filter(function (k) {
          return k !== "view";
        });
        var isMatch = activeFilterKeys.length === expectedFilterKeys.length &&
          expectedFilterKeys.every(function (k) {
            return cur.get(k) === String(viewParams[k]);
          });
        if (cur.get("view") === viewParams.view && isMatch) {
          btn.classList.add("active");
        }

        btn.addEventListener("click", function () {
          var next = new URLSearchParams();
          Object.keys(viewParams).forEach(function (k) { next.set(k, viewParams[k]); });
          navigateWithParams(next);
        });
      });
    })();

    // ─── Visible Complaint Search ────────────────────────────────────────────

    (function initDirectorySearch() {
      var input = document.getElementById("directory-search");
      var results = document.getElementById("directory-search-results");
      if (!input || !results) return;

      var timer;
      var controller;

      function render(items, query) {
        results.replaceChildren();
        var heading = document.createElement("span");
        heading.className = "cx-muted";
        heading.textContent = query ? "Matching complaints" : "Recent visible complaints";
        results.appendChild(heading);

        if (!items.length) {
          var empty = document.createElement("span");
          empty.className = "cx-muted";
          empty.textContent = "No visible matches found.";
          results.appendChild(empty);
          return;
        }

        items.forEach(function (item) {
          var row = document.createElement("div");
          row.className = "quick-result";
          var summary = document.createElement("span");
          summary.textContent = [
            item.complaint_no,
            item.title,
            item.category,
            item.location,
            (item.status || "OPEN").replace(/_/g, " ")
          ].join(" · ");
          var link = document.createElement("a");
          link.href = "{{ url_for('complaints.list_complaints') }}?q=" + encodeURIComponent(item.complaint_no);
          link.textContent = "View complaint";
          row.append(summary, link);
          results.appendChild(row);
        });
      }

      function search() {
        var query = input.value.trim();
        if (query.length === 1) {
          if (controller) controller.abort();
          results.textContent = "Enter at least two characters to search.";
          return;
        }

        if (controller) controller.abort();
        controller = new AbortController();
        results.textContent = "Searching permitted complaints…";
        fetch("{{ url_for('complaints.search_directory') }}?q=" + encodeURIComponent(query), {
          signal: controller.signal
        }).then(function (response) {
          return response.json().then(function (data) {
            if (!response.ok) throw new Error(data.error || "Complaint search failed.");
            return data;
          });
        }).then(function (data) {
          render(data.items || [], query);
        }).catch(function (error) {
          if (error.name !== "AbortError") {
            results.textContent = error.message || "Complaint search failed.";
          }
        });
      }

      input.addEventListener("focus", search);
      input.addEventListener("input", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(search, 250);
      });
    })();

    // ─── 5. Quick Filter Auto-submit ──────────────────────────────────────────

    document.querySelectorAll("select.cx-quick-filter").forEach(function (sel) {
      sel.addEventListener("change", function () {
        var form = sel.closest("form");
        if (form) form.submit();
      });
    });

    // ─── 6. Debounced Global Search ───────────────────────────────────────────

    (function initGlobalSearch() {
      var input = document.getElementById("cx-global-search");
      if (!input) return;
      var timer;
      input.addEventListener("input", function () {
        clearTimeout(timer);
        timer = setTimeout(function () {
          var params = currentParams();
          var val = input.value.trim();
          if (val) params.set("q", val); else params.delete("q");
          if (!params.get("view")) params.set("view", "table");
          params.set("page", "1");
          navigateWithParams(params);
        }, 450);
      });
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter") {
          e.preventDefault();
          clearTimeout(timer);
          var params = currentParams();
          var val = input.value.trim();
          if (val) params.set("q", val); else params.delete("q");
          if (!params.get("view")) params.set("view", "table");
          params.set("page", "1");
          navigateWithParams(params);
        }
      });
    })();

    // ─── 7. Clickable Table Rows ──────────────────────────────────────────────

    document.querySelectorAll("tr[data-href]").forEach(function (row) {
      row.addEventListener("click", function (e) {
        if (e.target.closest("a, button, input, select, form")) return;
        window.location.assign(row.getAttribute("data-href"));
      });
    });

    // ─── 8. Board Status Filter Tabs ──────────────────────────────────────────

    (function initBoardTabs() {
      var tabBar = document.getElementById("cmp-board-tabs");
      var board = document.getElementById("cmp-board");
      if (!tabBar || !board) return;

      var tabs = tabBar.querySelectorAll("[data-board-filter]");
      var cols = board.querySelectorAll("[data-board-col]");

      function applyFilter(status) {
        tabs.forEach(function (t) {
          t.classList.toggle("active", t.getAttribute("data-board-filter") === status);
        });
        if (status === "ALL") {
          board.classList.remove("single-col");
          cols.forEach(function (c) { c.classList.remove("is-hidden"); });
        } else {
          board.classList.add("single-col");
          cols.forEach(function (c) {
            c.classList.toggle("is-hidden", c.getAttribute("data-board-col") !== status);
          });
        }
      }

      tabs.forEach(function (tab) {
        tab.addEventListener("click", function () {
          applyFilter(tab.getAttribute("data-board-filter"));
        });
      });

      // On mobile phones, default to the first non-empty status or OPEN so it's immediately clean!
      if (window.matchMedia("(max-width: 768px)").matches) {
        var firstNonEmpty = null;
        cols.forEach(function (c) {
          if (!firstNonEmpty && c.querySelector(".cmp-board-card")) {
            firstNonEmpty = c.getAttribute("data-board-col");
          }
        });
        if (firstNonEmpty) applyFilter(firstNonEmpty);
      }
    })();

    // ─── 9. Copy Ticket ID ────────────────────────────────────────────────────

    document.querySelectorAll("[data-copy-text]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var text = btn.getAttribute("data-copy-text");
        if (!navigator.clipboard) return;
        navigator.clipboard.writeText(text).then(function () {
          var prev = btn.textContent;
          btn.textContent = "Copied!";
          setTimeout(function () { btn.textContent = prev; }, 1400);
        });
      });
    });

    // ─── 10. Graceful Broken Photo Fallback ───────────────────────────────────

    document.querySelectorAll(".cmp-photo-tile img").forEach(function (img) {
      function markBroken() {
        var tile = img.closest(".cmp-photo-tile");
        if (tile) tile.classList.add("is-broken");
      }
      img.addEventListener("error", markBroken);
      if (img.complete && img.naturalWidth === 0) markBroken();
    });

    // ─── 11. Priority Card Selector (Raise Complaint) ─────────────────────────

    (function initPriorityCards() {
      var row = document.getElementById("priority-row");
      if (!row) return;
      var radios = row.querySelectorAll('input[type="radio"]');
      function sync() {
        row.querySelectorAll(".rc-priority-opt").forEach(function (lbl) {
          lbl.classList.remove("selected-low", "selected-medium", "selected-high", "selected-critical");
        });
        radios.forEach(function (r) {
          if (r.checked) {
            var lbl = document.getElementById("prio-label-" + r.value.toLowerCase());
            if (lbl) lbl.classList.add("selected-" + r.value.toLowerCase());
          }
        });
      }
      radios.forEach(function (r) { r.addEventListener("change", sync); });
      sync();
    })();

    // ─── 12. Classroom Location Suggestions + Asset "Other" Dropdown ──────────

    (function initClassroomLocationAndAsset() {
      var section = document.getElementById("classroom-location-fields");
      if (!section) return;

      var status = document.getElementById("location-suggestion-status");
      var assetSelect = document.getElementById("complaint-asset-select");
      var assetOtherWrap = document.getElementById("complaint-asset-other-wrap");
      var assetOtherInput = document.getElementById("complaint-asset-other");
      var assetHidden = document.getElementById("complaint-asset");
      var defaultAssets = [];

      if (assetSelect) {
        Array.from(assetSelect.options).forEach(function (opt) {
          if (opt.value && opt.value !== "__OTHER__") defaultAssets.push(opt.value);
        });
      }

      function syncAssetValue() {
        if (!assetSelect || !assetHidden) return;
        if (assetSelect.value === "__OTHER__") {
          if (assetOtherWrap) assetOtherWrap.hidden = false;
          var custom = assetOtherInput ? assetOtherInput.value.trim() : "";
          assetHidden.value = custom || "Other";
        } else {
          if (assetOtherWrap) assetOtherWrap.hidden = true;
          assetHidden.value = assetSelect.value || "";
        }
      }

      if (assetSelect) {
        assetSelect.addEventListener("change", function () {
          syncAssetValue();
          if (assetSelect.value === "__OTHER__" && assetOtherInput) {
            assetOtherInput.focus();
          }
        });
      }
      if (assetOtherInput) {
        assetOtherInput.addEventListener("input", syncAssetValue);
      }
      syncAssetValue();

      function mergeAssetOptions(items) {
        if (!assetSelect) return;
        var prev = assetSelect.value;
        var seen = new Set();
        var merged = [];

        items.forEach(function (item) {
          var v = (item && item.value ? item.value : "").trim();
          if (v && !seen.has(v.toLowerCase())) {
            seen.add(v.toLowerCase());
            merged.push(v);
          }
        });
        defaultAssets.forEach(function (v) {
          if (!seen.has(v.toLowerCase())) {
            seen.add(v.toLowerCase());
            merged.push(v);
          }
        });

        assetSelect.replaceChildren();
        var noneOpt = document.createElement("option");
        noneOpt.value = "";
        noneOpt.textContent = "None / Not applicable";
        assetSelect.appendChild(noneOpt);

        merged.forEach(function (v) {
          var opt = document.createElement("option");
          opt.value = v;
          opt.textContent = v;
          assetSelect.appendChild(opt);
        });

        var otherOpt = document.createElement("option");
        otherOpt.value = "__OTHER__";
        otherOpt.textContent = "Other (specify…)";
        assetSelect.appendChild(otherOpt);

        if (prev && Array.from(assetSelect.options).some(function (o) { return o.value === prev; })) {
          assetSelect.value = prev;
        }
        syncAssetValue();
      }

      var latestRequest = {};
      function loadSuggestions(field, queryText) {
        latestRequest[field] = (latestRequest[field] || 0) + 1;
        var requestId = latestRequest[field];
        var params = new URLSearchParams({ field: field, q: queryText || "" });
        ["building", "floor", "room"].forEach(function (name) {
          var rel = section.querySelector('[name="' + name + '"]');
          if (name !== field && rel && rel.value.trim()) params.set(name, rel.value.trim());
        });

        fetch(section.dataset.suggestionsUrl + "?" + params.toString())
          .then(function (r) { if (!r.ok) throw new Error(); return r.json(); })
          .then(function (data) {
            if (latestRequest[field] !== requestId || !data || !Array.isArray(data.items)) return;
            if (field === "asset") {
              mergeAssetOptions(data.items);
              return;
            }
            var list = document.getElementById("complaint-" + field + "-options");
            if (!list) return;
            list.replaceChildren();
            data.items.forEach(function (item) {
              var opt = document.createElement("option");
              opt.value = item.value;
              if (item.label && item.label !== item.value) opt.label = item.label;
              list.appendChild(opt);
            });
            if (status) {
              status.textContent = data.items.length
                ? "Suggestions come from registered classrooms. Custom values and \"Other\" are accepted."
                : "No matching classroom entry found. You can enter a custom value.";
            }
          })
          .catch(function () {
            if (latestRequest[field] !== requestId) return;
            if (status) status.textContent = "Custom location values and \"Other\" assets are accepted.";
          });
      }

      ["building", "floor", "room"].forEach(function (field) {
        var input = section.querySelector('[name="' + field + '"]');
        if (!input) return;
        var timer;
        input.addEventListener("input", function () {
          clearTimeout(timer);
          timer = setTimeout(function () {
            loadSuggestions(field, input.value.trim());
            if (field === "room") loadSuggestions("asset", "");
          }, 180);
        });
        input.addEventListener("focus", function () {
          loadSuggestions(field, input.value.trim());
        });
      });

      if (assetSelect) {
        assetSelect.addEventListener("focus", function () {
          loadSuggestions("asset", "");
        });
      }
    })();

    // ─── 13. Category → Auto-select Suggested Assignee ────────────────────────

    document.querySelectorAll(".category-select").forEach(function (categorySelect) {
      categorySelect.addEventListener("change", function () {
        var option = categorySelect.selectedOptions[0];
        var suggested = option && option.dataset.assignee;
        var assigneeSelect = categorySelect.form
          ? categorySelect.form.querySelector(".assignee-select")
          : null;
        if (suggested && assigneeSelect && assigneeSelect.querySelector('option[value="' + suggested + '"]')) {
          assigneeSelect.value = suggested;
        }
      });
    });

    // ─── 14. GPS Location Button ──────────────────────────────────────────────

    (function initLocationButton() {
      var btn = document.getElementById("location-button");
      if (!btn) return;
      btn.addEventListener("click", function () {
        var status = document.getElementById("location-status");
        if (!navigator.geolocation) {
          if (status) status.textContent = "Location is not supported by this browser.";
          return;
        }
        if (status) status.textContent = "Getting location…";
        navigator.geolocation.getCurrentPosition(
          function (pos) {
            var lat = document.getElementById("complaint-latitude");
            var lng = document.getElementById("complaint-longitude");
            if (lat) lat.value = pos.coords.latitude;
            if (lng) lng.value = pos.coords.longitude;
            if (status) status.textContent = "📍 Location captured (±" + Math.round(pos.coords.accuracy) + "m)";
          },
          function () {
            if (status) status.textContent = "Could not get location. Building/room above is sufficient.";
          },
          { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 }
        );
      });
    })();

    // ─── 15. Photo Previews (single handler!) ─────────────────────────────────

    (function initPhotoPreview() {
      var input = document.getElementById("complaint-photos");
      var grid = document.getElementById("photo-preview-grid");
      var countLabel = document.getElementById("photo-count-label");
      if (!input || !grid) return;

      var MAX = 5;
      var dt = new DataTransfer();

      function render() {
        grid.replaceChildren();
        var files = Array.from(dt.files);
        if (countLabel) {
          countLabel.textContent = files.length ? files.length + " of " + MAX + " photos selected" : "";
        }
        files.forEach(function (file, i) {
          var wrap = document.createElement("div");
          wrap.className = "rc-preview-item";

          var img = document.createElement("img");
          img.src = URL.createObjectURL(file);
          img.alt = file.name;
          img.onload = function () { URL.revokeObjectURL(img.src); };

          var rm = document.createElement("button");
          rm.className = "rc-preview-remove";
          rm.type = "button";
          rm.textContent = "×";
          rm.setAttribute("aria-label", "Remove photo " + file.name);
          rm.addEventListener("click", function () {
            var next = new DataTransfer();
            Array.from(dt.files).forEach(function (f, j) { if (j !== i) next.items.add(f); });
            dt = next;
            input.files = dt.files;
            render();
          });

          wrap.appendChild(img);
          wrap.appendChild(rm);
          grid.appendChild(wrap);
        });
      }

      input.addEventListener("change", function () {
        var next = new DataTransfer();
        Array.from(dt.files).forEach(function (f) { next.items.add(f); });
        Array.from(input.files).forEach(function (f) {
          if (next.files.length < MAX) next.items.add(f);
        });
        dt = next;
        input.files = dt.files;
        render();
      });
    })();

    // ─── 16. Complaint Form Duplicate Check & Submit (single handler!) ────────

    (function initComplaintForm() {
      var form = document.getElementById("complaint-form");
      if (!form) return;

      var submitBtn = document.getElementById("complaint-submit");
      var warning = document.getElementById("duplicate-warning");
      var warnMsg = document.getElementById("duplicate-message");
      var dupList = document.getElementById("duplicate-list");
      var confirmChk = document.getElementById("duplicate-confirm-checkbox");
      var dupReason = document.getElementById("duplicate-reason");
      var confirmedField = document.getElementById("duplicate-confirmed");
      var csrfEl = form.querySelector('[name="csrf_token"]');
      var csrf = csrfEl ? csrfEl.value : "";

      if (dupReason) dupReason.required = false;

      function getValues() {
        return Object.fromEntries(new FormData(form).entries());
      }

      function signature(v) {
        return JSON.stringify([v.title, v.category_id, v.subcategory, v.description, v.building, v.floor, v.room, v.asset]);
      }

      function showLoading(stage) {
        if (typeof window._showSubmitLoading === "function") window._showSubmitLoading(stage);
      }

      function hideLoading() {
        if (typeof window._hideSubmitLoading === "function") window._hideSubmitLoading();
      }

      function doSubmit() {
        submitBtn.disabled = true;
        submitBtn.textContent = "Submitting…";
        showLoading("upload");
        var keyEl = form.querySelector('[name="idempotency_key"]');
        setTimeout(function () { showLoading("submit"); }, 200);
        fetch(form.action, {
          method: "POST",
          headers: {
            "X-CSRFToken": csrf,
            "Idempotency-Key": keyEl ? keyEl.value : ""
          },
          body: new FormData(form)
        })
          .then(function (resp) {
            if (!resp.ok) throw new Error("Submission failed (" + resp.status + "). Please try again.");
            window.location.assign(resp.url || form.action);
          })
          .catch(function (err) {
            hideLoading();
            if (warning) warning.hidden = false;
            if (warnMsg) warnMsg.textContent = err.message || "Submission failed. Please try again.";
            submitBtn.disabled = false;
            submitBtn.textContent = "Retry submission";
          });
      }

      form.addEventListener("submit", function (e) {
        if (form.dataset.validated === "true") return;
        e.preventDefault();

        // Ensure hidden asset input matches current UI state before checking duplicates
        var assetSelect = document.getElementById("complaint-asset-select");
        var assetOther = document.getElementById("complaint-asset-other");
        var assetHidden = document.getElementById("complaint-asset");
        if (assetSelect && assetHidden) {
          assetHidden.value = assetSelect.value === "__OTHER__"
            ? ((assetOther && assetOther.value.trim()) || "Other")
            : (assetSelect.value || "");
        }

        var v = getValues();
        var sig = signature(v);

        if (form.dataset.checkedSignature === sig) {
          if (!confirmChk.checked || dupReason.value.trim().length < 8) {
            warnMsg.textContent = "Please confirm it is a separate issue and provide a brief explanation (at least 8 characters).";
            return;
          }
          confirmedField.value = "yes";
          form.dataset.validated = "true";
          doSubmit();
          return;
        }

        submitBtn.disabled = true;
        submitBtn.textContent = "Checking…";
        showLoading("check");
        if (warning) warning.hidden = true;
        if (dupReason) dupReason.required = false;
        form.dataset.checkedSignature = "";
        if (confirmChk) confirmChk.checked = false;
        if (dupReason) dupReason.value = "";
        if (confirmedField) confirmedField.value = "";
        if (dupList) dupList.replaceChildren();

        fetch(form.dataset.checkUrl || "/complaints/check-duplicates", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
          body: JSON.stringify(v)
        })
          .then(function (resp) {
            return resp.json().then(function (res) { return { ok: resp.ok, res: res }; });
          })
          .then(function (data) {
            if (!data.ok) throw new Error(data.res.error || "Could not check for duplicates.");
            var res = data.res;
            var hasMatch = (res.matches && res.matches.length > 0) || res.restricted_match;
            if (hasMatch) {
              hideLoading();
              form.dataset.checkedSignature = sig;
              if (dupReason) dupReason.required = true;
              if (warning) warning.hidden = false;
              if (warnMsg) {
                warnMsg.textContent = res.restricted_match && (!res.matches || !res.matches.length)
                  ? "A possible match exists, but its details are restricted."
                  : "Review these similar complaints before continuing:";
              }
              (res.matches || []).forEach(function (m) {
                var li = document.createElement("li");
                var a = document.createElement("a");
                a.href = "/complaints/?q=" + encodeURIComponent(m.complaint_no);
                a.target = "_blank";
                a.rel = "noopener";
                a.textContent = m.complaint_no + " · " + m.title + " · " + m.location + " · " + m.status.replace(/_/g, " ");
                li.appendChild(a);
                dupList.appendChild(li);
              });
              submitBtn.textContent = "Confirm and submit";
              submitBtn.disabled = false;
            } else {
              form.dataset.validated = "true";
              doSubmit();
            }
          })
          .catch(function (err) {
            hideLoading();
            if (warning) warning.hidden = false;
            if (warnMsg) warnMsg.textContent = err.message || "Duplicate check failed. Please try again.";
            submitBtn.textContent = "Retry check";
            submitBtn.disabled = false;
          });
      });
    })();

    // ─── 17. Notification Panel Toggle ────────────────────────────────────────

    (function initNotifPanel() {
      var toggleBtn = document.getElementById("notif-toggle");
      var panel = document.getElementById("notif-panel");
      if (!toggleBtn || !panel) return;

      toggleBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        panel.classList.toggle("open");
      });
      document.addEventListener("click", function (e) {
        if (!panel.contains(e.target) && !toggleBtn.contains(e.target)) {
          panel.classList.remove("open");
        }
      });
    })();

    // ─── 18. Auto-dismiss Flash Messages ──────────────────────────────────────

    document.querySelectorAll(".cx-flash").forEach(function (flash) {
      if (flash.classList.contains("cx-flash-persist")) return;
      setTimeout(function () {
        flash.classList.add("cx-flash-fade");
        setTimeout(function () {
          if (flash.parentNode) flash.parentNode.removeChild(flash);
        }, 400);
      }, 5000);
    });

  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
