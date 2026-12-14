/**
 * complaints.js — COREX Complaint Workspace
 * Wrapped in a DOMContentLoaded listener + IIFE to avoid global scope pollution.
 */
(function () {
  "use strict";

  function init() {

  // ─── Helpers ────────────────────────────────────────────────────────────────

  /** Return a URLSearchParams built from the current page URL. */
  function currentParams() {
    return new URLSearchParams(window.location.search);
  }

  /** Navigate to the same path with the given URLSearchParams. */
  function navigateWithParams(params) {
    const url = window.location.pathname + "?" + params.toString();
    window.location.assign(url);
  }

  /** Return true when a URLSearchParams key counts as a "filter" param. */
  const NON_FILTER_PARAMS = new Set(["view", "page", "page_size", "sort", "q"]);
  function isFilterParam(key) {
    return !NON_FILTER_PARAMS.has(key);
  }

  // ─── 1. Sidebar toggle (preserved exactly) ──────────────────────────────────

  (function initSidebar() {
    const app = document.querySelector(".cx-app");
    const toggle = document.getElementById("sidebar-toggle");
    const mobileToggle = document.getElementById("sidebar-toggle-mobile");
    const scrim = document.getElementById("sidebar-scrim");
    if (!app || (!toggle && !mobileToggle)) return;

    const setMobileMenu = function (open) {
      app.classList.toggle("sidebar-open", open);
      if (scrim) scrim.classList.toggle("cx-hidden", !open);
    };

    const toggleMenu = function () {
      if (window.matchMedia("(max-width: 900px)").matches) {
        setMobileMenu(!app.classList.contains("sidebar-open"));
      } else {
        app.classList.toggle("sidebar-collapsed");
      }
    };

    if (toggle) toggle.addEventListener("click", toggleMenu);
    if (mobileToggle) mobileToggle.addEventListener("click", toggleMenu);
    if (scrim) scrim.addEventListener("click", function () { setMobileMenu(false); });
    app.querySelectorAll(".cx-nav a").forEach(function (link) {
      link.addEventListener("click", function () { setMobileMenu(false); });
    });
  })();

  // ─── 2. Advanced Filter Drawer ───────────────────────────────────────────────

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
    }

    function closeDrawer() {
      drawer.classList.remove("open");
      if (overlay) overlay.classList.remove("open");
    }

    if (btn) btn.addEventListener("click", openDrawer);
    if (overlay) overlay.addEventListener("click", closeDrawer);
    if (closeBtn) closeBtn.addEventListener("click", closeDrawer);

    if (resetBtn) {
      resetBtn.addEventListener("click", function () {
        drawer.querySelectorAll("[data-filter]").forEach(function (el) {
          if (el.tagName === "SELECT") {
            el.selectedIndex = 0;
          } else {
            el.value = "";
          }
        });
      });
    }

    if (applyBtn) {
      applyBtn.addEventListener("click", function () {
        // Start from the current preserved params
        var params = currentParams();
        // Reset to page 1
        params.set("page", "1");
        // Remove any existing drawer filter params before re-applying
        drawer.querySelectorAll("[data-filter]").forEach(function (el) {
          var name = el.getAttribute("name");
          if (name) params.delete(name);
        });
        // Apply non-empty drawer values
        drawer.querySelectorAll("[data-filter]").forEach(function (el) {
          var name = el.getAttribute("name");
          var value = el.value ? el.value.trim() : "";
          if (name && value) {
            params.set(name, value);
          }
        });
        closeDrawer();
        navigateWithParams(params);
      });
    }

    // Mark the button if any drawer filters are active in the URL
    if (btn) {
      var params = currentParams();
      var drawerFilterNames = new Set();
      drawer.querySelectorAll("[data-filter]").forEach(function (el) {
        var name = el.getAttribute("name");
        if (name) drawerFilterNames.add(name);
      });
      var hasActive = false;
      drawerFilterNames.forEach(function (name) {
        if (params.has(name) && params.get(name) !== "") hasActive = true;
      });
      if (hasActive) btn.classList.add("has-filters");
    }
  })();

  // ─── 3. Filter Chips ─────────────────────────────────────────────────────────

  (function initFilterChips() {
    var container = document.getElementById("cx-filter-chips");
    if (!container) return;

    var params = currentParams();
    params.forEach(function (value, key) {
      if (NON_FILTER_PARAMS.has(key) || !value) return;
      var labelEl = document.querySelector("[data-filter-label=\"" + key + "\"]");
      if (!labelEl) return;

      var chip = document.createElement("span");
      chip.className = "cx-filter-chip";

      var label = document.createElement("span");
      label.className = "cx-filter-chip-text";
      label.textContent = labelEl.textContent.trim() + ": " + value;

      var removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "cx-filter-chip-remove";
      removeBtn.setAttribute("aria-label", "Remove filter: " + key);
      removeBtn.textContent = "×";
      removeBtn.addEventListener("click", function () {
        var updated = currentParams();
        updated.delete(key);
        updated.set("page", "1");
        navigateWithParams(updated);
      });

      chip.appendChild(label);
      chip.appendChild(removeBtn);
      container.appendChild(chip);
    });
  })();

  // ─── 4. Saved Views ──────────────────────────────────────────────────────────

  (function initSavedViews() {
    var btns = document.querySelectorAll(".cx-saved-view-btn");
    if (!btns.length) return;

    var currentParams_ = currentParams();

    btns.forEach(function (btn) {
      var raw = btn.getAttribute("data-params");
      if (!raw) return;

      var viewParams;
      try {
        viewParams = JSON.parse(raw);
      } catch (e) {
        return;
      }

      // Check if this saved view matches the current URL
      var allMatch = true;
      var currentKeys = Array.from(currentParams_.keys()).filter(function (k) { return !NON_FILTER_PARAMS.has(k); });
      var viewKeys = Object.keys(viewParams);

      if (currentKeys.length !== viewKeys.length) {
        allMatch = false;
      } else {
        viewKeys.forEach(function (k) {
          if (currentParams_.get(k) !== String(viewParams[k])) allMatch = false;
        });
      }
      if (allMatch && viewKeys.length > 0) btn.classList.add("active");

      btn.addEventListener("click", function () {
        var params = new URLSearchParams();
        Object.keys(viewParams).forEach(function (k) {
          params.set(k, viewParams[k]);
        });
        window.location.assign("/complaints/?" + params.toString());
      });
    });
  })();

  // ─── 5. Quick Filter Auto-submit ─────────────────────────────────────────────

  (function initQuickFilters() {
    document.querySelectorAll("select.cx-quick-filter").forEach(function (sel) {
      sel.addEventListener("change", function () {
        var form = sel.closest("form");
        if (form) form.submit();
      });
    });
  })();

  // ─── 6. Page Size Selector ───────────────────────────────────────────────────

  (function initPageSize() {
    var sel = document.getElementById("cx-page-size");
    if (!sel) return;
    sel.addEventListener("change", function () {
      var params = currentParams();
      params.set("page_size", sel.value);
      params.set("page", "1");
      navigateWithParams(params);
    });
  })();

  // ─── 7. Debounced Search ──────────────────────────────────────────────────────

  (function initGlobalSearch() {
    var input = document.getElementById("cx-global-search");
    if (!input) return;
    var timer;
    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(function () {
        var params = currentParams();
        var val = input.value.trim();
        if (val) {
          params.set("q", val);
        } else {
          params.delete("q");
        }
        params.set("page", "1");
        navigateWithParams(params);
      }, 400);
    });
  })();

  // ─── 7. Classroom-backed complaint location suggestions ────────────────────

  (function initClassroomLocationSuggestions() {
    var section = document.getElementById("classroom-location-fields");
    if (!section) return;

    var status = document.getElementById("location-suggestion-status");
    var fields = ["building", "floor", "room", "asset"];
    var latestRequest = {};

    function loadSuggestions(field, input, list) {
      latestRequest[field] = (latestRequest[field] || 0) + 1;
      var requestId = latestRequest[field];
      var params = new URLSearchParams({ field: field, q: input.value.trim() });
      ["building", "floor", "room"].forEach(function (name) {
        var relatedInput = section.querySelector('[name="' + name + '"]');
        if (name !== field && relatedInput && relatedInput.value.trim()) {
          params.set(name, relatedInput.value.trim());
        }
      });

      fetch(section.dataset.suggestionsUrl + "?" + params.toString())
        .then(function (response) {
          if (!response.ok) throw new Error("Classroom suggestions are unavailable.");
          return response.json();
        })
        .then(function (data) {
          if (latestRequest[field] !== requestId) return;
          if (!data || !Array.isArray(data.items)) {
            throw new Error("Classroom suggestions returned an invalid response.");
          }
          list.replaceChildren();
          data.items.forEach(function (item) {
            var option = document.createElement("option");
            option.value = item.value;
            if (item.label && item.label !== item.value) option.label = item.label;
            list.appendChild(option);
          });
          status.textContent = data.items.length
            ? "Suggestions come from registered classrooms. Custom values are also accepted."
            : "No matching classroom entry found. You can still enter a custom value.";
        })
        .catch(function () {
          if (latestRequest[field] !== requestId) return;
          status.textContent =
            "Classroom suggestions could not be loaded. You can still enter a custom value.";
        });
    }

    fields.forEach(function (field) {
      var input = section.querySelector('[name="' + field + '"]');
      var list = document.getElementById("complaint-" + field + "-options");
      if (!input || !list) return;

      var timer;
      input.addEventListener("input", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(function () {
          loadSuggestions(field, input, list);
        }, 180);
      });
      input.addEventListener("focus", function () {
        loadSuggestions(field, input, list);
      });
    });
  })();

  // ─── 8. Clear All Filters ────────────────────────────────────────────────────

  (function initClearFilters() {
    var btn = document.getElementById("cx-clear-filters");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var params = currentParams();
      var keysToRemove = [];
      params.forEach(function (_, key) {
        if (key !== "view" && key !== "page_size") keysToRemove.push(key);
      });
      keysToRemove.forEach(function (k) { params.delete(k); });
      navigateWithParams(params);
    });
  })();

  // ─── 9. Category → Subcategory / Assignee Dependency (preserved exactly) ────

  document.querySelectorAll(".category-select").forEach(function (categorySelect) {
    categorySelect.addEventListener("change", function () {
      var option = categorySelect.selectedOptions[0];
      var suggestedAssignee = option && option.dataset.assignee;
      var assigneeSelect = categorySelect.form
        ? categorySelect.form.querySelector(".assignee-select")
        : null;
      if (
        suggestedAssignee &&
        assigneeSelect &&
        assigneeSelect.querySelector("option[value=\"" + suggestedAssignee + "\"]")
      ) {
        assigneeSelect.value = suggestedAssignee;
      }
    });
  });

  // ─── 10. Complaint Form Duplicate Detection (preserved exactly) ───────────────

  (function initComplaintForm() {
    var complaintForm = document.getElementById("complaint-form");
    if (!complaintForm) return;

    var submitButton = document.getElementById("complaint-submit");
    var warning = document.getElementById("duplicate-warning");
    var warningMessage = document.getElementById("duplicate-message");
    var duplicateList = document.getElementById("duplicate-list");
    var confirmCheckbox = document.getElementById("duplicate-confirm-checkbox");
    var duplicateReason = document.getElementById("duplicate-reason");
    var confirmationField = document.getElementById("duplicate-confirmed");

    if (duplicateReason) duplicateReason.required = false;

    var csrfToken = complaintForm.querySelector("[name=\"csrf_token\"]")
      ? complaintForm.querySelector("[name=\"csrf_token\"]").value
      : "";

    function getValues() {
      return Object.fromEntries(new FormData(complaintForm).entries());
    }

    function duplicateSignature(formValues) {
      return JSON.stringify([
        formValues.title,
        formValues.category_id,
        formValues.subcategory,
        formValues.description,
        formValues.building,
        formValues.floor,
        formValues.room,
        formValues.asset,
      ]);
    }

    function submitComplaint() {
      submitButton.disabled = true;
      submitButton.textContent = "Submitting complaint…";
      var idempotencyKeyEl = complaintForm.querySelector("[name=\"idempotency_key\"]");
      fetch(complaintForm.action, {
        method: "POST",
        headers: {
          "X-CSRFToken": csrfToken,
          "Idempotency-Key": idempotencyKeyEl ? idempotencyKeyEl.value : "",
        },
        body: new FormData(complaintForm),
      })
        .then(function (response) {
          if (!response.ok) {
            throw new Error(
              "Complaint submission failed (" + response.status + "). Please try again."
            );
          }
          window.location.assign(response.url || complaintForm.action);
        })
        .catch(function (error) {
          warning.hidden = false;
          warningMessage.textContent =
            error.message || "Complaint submission failed; try again.";
          submitButton.disabled = false;
          submitButton.textContent = "Retry submission";
        });
    }

    complaintForm.addEventListener("submit", function (event) {
      if (complaintForm.dataset.validated === "true") return;
      event.preventDefault();

      var formValues = getValues();
      var signature = duplicateSignature(formValues);

      if (complaintForm.dataset.checkedSignature === signature) {
        if (
          !confirmCheckbox.checked ||
          duplicateReason.value.trim().length < 8
        ) {
          warningMessage.textContent =
            "Confirm the separate issue and provide a brief explanation.";
          return;
        }
        confirmationField.value = "yes";
        complaintForm.dataset.validated = "true";
        submitComplaint();
        return;
      }

      submitButton.disabled = true;
      submitButton.textContent = "Checking similar complaints…";
      warning.hidden = true;
      if (duplicateReason) duplicateReason.required = false;
      complaintForm.dataset.checkedSignature = "";
      if (confirmCheckbox) confirmCheckbox.checked = false;
      if (duplicateReason) duplicateReason.value = "";
      confirmationField.value = "";
      if (duplicateList) duplicateList.replaceChildren();

      fetch(
        complaintForm.dataset.checkUrl ||
          window.CX_CHECK_DUPLICATES_URL ||
          "/complaints/check-duplicates",
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": csrfToken,
          },
          body: JSON.stringify(formValues),
        }
      )
        .then(function (response) {
          return response.json().then(function (result) {
            return { ok: response.ok, result: result };
          });
        })
        .then(function (data) {
          var response_ok = data.ok;
          var result = data.result;
          if (!response_ok) throw new Error(result.error || "Could not check for similar complaints.");

          var hasPossibleMatch =
            (result.matches && result.matches.length > 0) || result.restricted_match;

          if (hasPossibleMatch) {
            complaintForm.dataset.checkedSignature = signature;
            if (duplicateReason) duplicateReason.required = true;
            warning.hidden = false;
            warningMessage.textContent =
              result.restricted_match && result.matches.length === 0
                ? "A possible match exists, but its details are not available in your view."
                : "Review these accessible complaints before continuing. Other restricted results, if any, are not shown.";

            (result.matches || []).forEach(function (match) {
              var item = document.createElement("li");
              var summary = document.createElement("span");
              summary.textContent =
                match.complaint_no +
                " · " +
                match.title +
                " · " +
                match.category +
                " · " +
                match.location +
                " · " +
                match.status.replace(/_/g, " ");
              var viewLink = document.createElement("a");
              viewLink.href =
                "/complaints/?q=" + encodeURIComponent(match.complaint_no);
              viewLink.textContent = " View Existing Complaint";
              item.appendChild(summary);
              item.appendChild(viewLink);
              duplicateList.appendChild(item);
            });

            submitButton.textContent = "Confirm separate issue and submit";
            submitButton.disabled = false;
          } else {
            complaintForm.dataset.validated = "true";
            submitComplaint();
          }
        })
        .catch(function (error) {
          warning.hidden = false;
          warningMessage.textContent =
            error.message || "Duplicate check failed; try again.";
          submitButton.textContent = "Retry duplicate check";
          submitButton.disabled = false;
        });
    });
  })();

  // ─── 11. Location GPS Button (preserved exactly) ─────────────────────────────

  (function initLocationButton() {
    var btn = document.getElementById("location-button");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var status = document.getElementById("location-status");
      if (!navigator.geolocation) {
        if (status) status.textContent = "This browser does not support location.";
        return;
      }
      if (status) status.textContent = "Requesting location…";
      navigator.geolocation.getCurrentPosition(
        function (position) {
          var latEl = document.getElementById("complaint-latitude");
          var lngEl = document.getElementById("complaint-longitude");
          if (latEl) latEl.value = position.coords.latitude;
          if (lngEl) lngEl.value = position.coords.longitude;
          if (status) status.textContent = "Location attached to this complaint.";
        },
        function () {
          if (status)
            status.textContent =
              "Location was not available; the building/room will still be saved.";
        },
        { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 }
      );
    });
  })();

  // ─── 12. Directory Search (preserved exactly) ────────────────────────────────

  (function initDirectorySearch() {
    var directorySearch = document.getElementById("directory-search");
    if (!directorySearch) return;

    var searchResults = document.getElementById("directory-search-results");
    var searchTimer;
    var searchController;

    function renderSearchResults(items, query) {
      searchResults.replaceChildren();
      var heading = document.createElement("span");
      heading.className = "muted";
      heading.textContent = query ? "Matching complaints" : "Recent visible complaints";
      searchResults.appendChild(heading);

      if (!items.length) {
        var empty = document.createElement("span");
        empty.className = "muted";
        empty.textContent =
          "No visible matches found. You can continue to report a new issue.";
        searchResults.appendChild(empty);
        return;
      }

      items.forEach(function (item) {
        var row = document.createElement("div");
        row.className = "quick-result";
        var summary = document.createElement("span");
        summary.textContent =
          item.complaint_no +
          " · " +
          item.title +
          " · " +
          item.category +
          " · " +
          item.location +
          " · " +
          item.status.replace(/_/g, " ");
        var link = document.createElement("a");
        link.href =
          "/complaints/?q=" + encodeURIComponent(item.complaint_no);
        link.textContent = "View complaint";
        row.appendChild(summary);
        row.appendChild(link);
        searchResults.appendChild(row);
      });
    }

    function searchVisibleComplaints() {
      var query = directorySearch.value.trim();
      if (query.length === 1) {
        if (searchController) searchController.abort();
        searchResults.textContent = "Enter at least two characters to search.";
        return;
      }
      if (searchController) searchController.abort();
      searchController = new AbortController();
      searchResults.textContent = "Searching permitted complaints…";

      var searchUrl =
        directorySearch.dataset.searchUrl ||
        window.CX_SEARCH_URL ||
        "/complaints/search";

      fetch(searchUrl + "?q=" + encodeURIComponent(query), {
        signal: searchController.signal,
      })
        .then(function (response) {
          return response.json().then(function (result) {
            return { ok: response.ok, result: result };
          });
        })
        .then(function (data) {
          if (!data.ok)
            throw new Error(data.result.error || "Complaint search failed.");
          renderSearchResults(data.result.items, query);
        })
        .catch(function (error) {
          if (error.name !== "AbortError")
            searchResults.textContent = error.message || "Complaint search failed.";
        });
    }

    directorySearch.addEventListener("focus", searchVisibleComplaints);
    directorySearch.addEventListener("input", function () {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(searchVisibleComplaints, 250);
    });
  })();

  // ─── 13. Photo Preview ────────────────────────────────────────────────────────

  (function initPhotoPreview() {
    var input = document.getElementById("complaint-photos");
    if (!input) return;

    var MAX_PHOTOS = 5;

    // Find or create preview grid
    var grid = document.getElementById("photo-preview-grid");
    if (!grid) {
      grid = document.createElement("div");
      grid.id = "photo-preview-grid";
      grid.className = "cx-photo-preview-grid";
      input.parentNode.insertBefore(grid, input.nextSibling);
    }

    // Track current DataTransfer so we can rebuild the FileList
    var dt = new DataTransfer();

    function rebuildGrid() {
      grid.replaceChildren();

      if (dt.files.length === 0) return;

      var countEl = document.createElement("p");
      countEl.className = "cx-photo-count";
      countEl.textContent =
        dt.files.length + " of " + MAX_PHOTOS + " photo" +
        (MAX_PHOTOS === 1 ? "" : "s") + " selected";
      grid.appendChild(countEl);

      Array.from(dt.files).forEach(function (file, index) {
        var item = document.createElement("div");
        item.className = "cx-photo-thumb";

        var img = document.createElement("img");
        img.src = URL.createObjectURL(file);
        img.alt = file.name;
        img.onload = function () { URL.revokeObjectURL(img.src); };

        var name = document.createElement("span");
        name.className = "cx-photo-name";
        name.textContent = file.name;

        var removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "cx-photo-remove";
        removeBtn.setAttribute("aria-label", "Remove photo: " + file.name);
        removeBtn.textContent = "×";

        (function (i) {
          removeBtn.addEventListener("click", function () {
            var newDt = new DataTransfer();
            Array.from(dt.files).forEach(function (f, fi) {
              if (fi !== i) newDt.items.add(f);
            });
            dt = newDt;
            input.files = dt.files;
            rebuildGrid();
          });
        })(index);

        item.appendChild(img);
        item.appendChild(name);
        item.appendChild(removeBtn);
        grid.appendChild(item);
      });
    }

    input.addEventListener("change", function () {
      var newDt = new DataTransfer();
      // Keep existing files
      Array.from(dt.files).forEach(function (f) { newDt.items.add(f); });
      // Add newly selected files up to the max
      Array.from(input.files).forEach(function (f) {
        if (newDt.files.length < MAX_PHOTOS) newDt.items.add(f);
      });
      dt = newDt;
      input.files = dt.files;
      rebuildGrid();
    });
  })();

  // ─── 14. Work Action Accordion ────────────────────────────────────────────────
  // The <details name="work-action-…"> HTML handles mutual exclusion natively.
  // No additional JS needed.

  // ─── 15. Notification Panel Toggle ───────────────────────────────────────────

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

  // ─── 16. Auto-dismiss Flash Messages ─────────────────────────────────────────

  (function initFlashMessages() {
    document.querySelectorAll(".cx-flash").forEach(function (flash) {
      if (flash.classList.contains("cx-flash-persist")) return;
      setTimeout(function () {
        flash.classList.add("cx-flash-fade");
        setTimeout(function () {
          if (flash.parentNode) flash.parentNode.removeChild(flash);
        }, 400);
      }, 5000);
    });
  })();

  } // end init()

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

})();
