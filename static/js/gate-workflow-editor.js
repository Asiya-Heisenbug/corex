(() => {
  const root = document.querySelector("[data-workflow-editor]");
  if (!root) return;

  const stageInfo = {
    FACULTY: {
      label: "Faculty Approval",
      short: "Faculty",
      description: "Review by the student's assigned faculty approver.",
      role: "Faculty",
      assignment: "Resolved from the student's assigned faculty account or an active department/category assignment."
    },
    HOD: {
      label: "HOD Approval",
      short: "HOD",
      description: "Department-level review by the Head of Department.",
      role: "Head of Department",
      assignment: "Uses an active department/category assignment, the department's HOD, or an active HOD in that department."
    },
    CAMPUS_ADMIN: {
      label: "Campus Admin Approval",
      short: "Campus Admin",
      description: "Final administrative approval before a pass becomes approved.",
      role: "Campus administrator",
      assignment: "Uses an active department/category assignment or an active Campus Admin/Super Admin."
    }
  };

  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const summaryNode = document.getElementById("gp-workflow-assignment-data");
  const workflowNode = document.getElementById("gp-workflow-initial-data");
  const assignmentSummary = summaryNode ? JSON.parse(summaryNode.textContent || "{}") : {};
  const initialWorkflow = workflowNode ? JSON.parse(workflowNode.textContent || "[]") : [];
  let workflow = initialWorkflow.slice();
  let history = [workflow.slice()];
  let historyIndex = 0;
  let selected = workflow[0] || "START";
  let zoom = 1;
  let panMode = false;
  let dragState = null;
  let pendingRemoval = -1;

  const library = root.querySelector("[data-workflow-library]");
  const flow = root.querySelector("[data-workflow-flow]");
  const config = root.querySelector("[data-workflow-config]");
  const validation = root.querySelector("[data-workflow-validation]");
  const viewport = root.querySelector("[data-workflow-viewport]");
  const content = root.querySelector("[data-workflow-content]");
  const zoomLabel = root.querySelector("[data-workflow-zoom]");
  const undoButton = root.querySelector('[data-action="undo"]');
  const redoButton = root.querySelector('[data-action="redo"]');
  const publishButton = root.querySelector('[data-action="publish"]');
  const removeDialog = root.querySelector("[data-remove-dialog]");
  const publishDialog = root.querySelector("[data-publish-dialog]");
  const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[char]));
  const sameWorkflow = (left, right) =>
    left.length === right.length && left.every((level, index) => level === right[index]);
  const isDirty = () => !sameWorkflow(workflow, initialWorkflow);
  const updateHistoryButtons = () => {
    undoButton.disabled = historyIndex <= 0;
    redoButton.disabled = historyIndex >= history.length - 1;
    publishButton.disabled = !isDirty();
  };

  function commit(next) {
    if (sameWorkflow(next, workflow)) return;
    workflow = next.slice();
    history = history.slice(0, historyIndex + 1);
    history.push(workflow.slice());
    historyIndex = history.length - 1;
    render();
  }

  function renderLibrary() {
    library.innerHTML = Object.keys(stageInfo).map((level) => {
      const info = stageInfo[level];
      const included = workflow.includes(level);
      return `<article class="gp-workflow-library-item" draggable="${!included}" data-drag-stage="${level}">
        <strong>${escapeHtml(info.label)}</strong>
        <span>${escapeHtml(info.description)}</span>
        <span class="gp-workflow-drag-hint">${included ? "Already in this workflow" : "Drag this card onto the canvas"}</span>
        <button type="button" data-action="add-stage" data-stage="${level}" ${included ? "disabled" : ""}>
          ${included ? "Added" : "Add to workflow"}
        </button>
      </article>`;
    }).join("");
  }

  function connector(label) {
    return `<div class="gp-workflow-connector" aria-label="${escapeHtml(label)}"><span>${escapeHtml(label)}</span></div>`;
  }

  function renderFlow() {
    const pieces = [
      `<button type="button" class="gp-workflow-endpoint gp-workflow-endpoint-button is-start${selected === "START" ? " is-selected" : ""}" data-select-start aria-label="Select workflow start">REQUEST SUBMITTED</button>`,
      connector("Request enters configured approval sequence")
    ];
    if (!workflow.length) {
      pieces.push('<div class="gp-admin-empty">Add a supported approval stage to build the sequence.</div>');
    }
    workflow.forEach((level, index) => {
      const info = stageInfo[level];
      const summary = assignmentSummary[level] || {};
      const selectedClass = selected === level ? " is-selected" : "";
      const position = index + 1;
      pieces.push(`<div class="gp-workflow-node-row" data-drop-index="${index}">
        <article class="gp-workflow-node${selectedClass}" draggable="true" data-stage-node="${level}" data-stage-index="${index}">
          <div class="gp-workflow-node-head">
            <span class="gp-workflow-node-icon" aria-hidden="true">${escapeHtml(info.short.slice(0, 2).toUpperCase())}</span>
            <div>
              <div class="gp-workflow-node-title">${escapeHtml(info.label)}</div>
              <div class="gp-workflow-node-description">${escapeHtml(info.description)}</div>
            </div>
          </div>
          <div class="gp-workflow-node-drag-hint" aria-hidden="true">DRAG TO REORDER · ARROW BUTTONS ALSO WORK</div>
          <div class="gp-workflow-node-meta"><span>Step ${position} · Approver:</span> ${escapeHtml(info.role)}</div>
          <div class="gp-workflow-node-meta"><span>Active assignments:</span> ${Number(summary.assignment_count || 0)} · <span>Eligible accounts:</span> ${Number(summary.eligible_user_count || 0)}</div>
          <div class="gp-workflow-decisions" aria-label="Supported outcomes">
            <span class="gp-workflow-decision is-approve">APPROVE → ${index === workflow.length - 1 ? "PASS APPROVED" : "NEXT STAGE"}</span>
            <span class="gp-workflow-decision is-reject">REJECT → REQUEST REJECTED</span>
          </div>
          <div class="gp-workflow-node-controls" aria-label="Stage controls">
            <button type="button" data-action="select-stage" data-stage="${level}" aria-pressed="${selected === level}">Configure</button>
            <button type="button" data-action="move-up" data-index="${index}" aria-label="Move ${escapeHtml(info.label)} earlier" ${index === 0 ? "disabled" : ""}>↑</button>
            <button type="button" data-action="move-down" data-index="${index}" aria-label="Move ${escapeHtml(info.label)} later" ${index === workflow.length - 1 ? "disabled" : ""}>↓</button>
            <button type="button" data-action="remove-stage" data-index="${index}" aria-label="Remove ${escapeHtml(info.label)}">Remove</button>
          </div>
        </article>
        <div class="gp-workflow-reject-branch" aria-label="Reject ends the request">Reject → Rejected</div>
      </div>`);
      pieces.push(connector(index === workflow.length - 1 ? "Approve → final approval" : "Approve → next stage"));
    });
    if (workflow.length) {
      pieces.push(`<button type="button" class="gp-workflow-endpoint gp-workflow-endpoint-button${selected === "APPROVED" ? " is-selected" : ""}" data-select-outcome="APPROVED" aria-label="Select successful approval outcome">PASS APPROVED</button>`);
    }
    pieces.push(`<button type="button" class="gp-workflow-endpoint gp-workflow-endpoint-button is-rejected${selected === "REJECTED" ? " is-selected" : ""}" data-select-outcome="REJECTED" aria-label="Select rejection outcome" style="margin-top:12px">
      REQUEST REJECTED <span class="gp-admin-muted" style="font-size:9px;font-weight:500;margin-left:6px">terminal outcome</span>
    </button>`);

    flow.innerHTML = pieces.join("");
    flow.dataset.dropIndex = String(workflow.length);
    content.style.transform = `scale(${zoom})`;
    content.style.width = `${100 / zoom}%`;
  }

  function renderConfig() {
    if (selected === "START") {
      config.innerHTML = `<h3>Request submission</h3><p>The workflow begins after the student submits a valid request.</p>
        <div class="gp-config-note">Approval decisions are recorded against each request. Submission does not create an exit or return movement.</div>`;
      return;
    }
    if (selected === "APPROVED") {
      config.innerHTML = `<h3>Pass approved</h3><p>All configured approval stages have approved the request.</p>
        <div class="gp-config-note">The student can access the exit QR when the approved time window is active. No gate movement has been recorded yet.</div>`;
      return;
    }
    if (selected === "REJECTED") {
      config.innerHTML = `<h3>Request rejected</h3><p>Rejection at any approval stage ends the request.</p>
        <div class="gp-config-note">The backend records the decision and required rejection note, then notifies relevant parties. Rejection does not create an exit or return movement.</div>`;
      return;
    }
    const info = stageInfo[selected];
    if (!info) {
      config.innerHTML = `<h3>Workflow</h3><p>Select a workflow stage or outcome to inspect its behavior.</p>`;
      return;
    }
    const index = workflow.indexOf(selected);
    const summary = assignmentSummary[selected] || {};
    const position = index + 1;
    config.innerHTML = `<h3>${escapeHtml(info.label)}</h3>
      <p>Stage configuration reflects the existing ordered workflow model.</p>
      <dl>
        <dt>Stage identifier</dt><dd>${escapeHtml(selected)}</dd>
        <dt>Description</dt><dd>${escapeHtml(info.description)}</dd>
        <dt>Position</dt><dd>${position} of ${workflow.length}</dd>
        <dt>Stage state</dt><dd>Active while present in the published sequence</dd>
        <dt>Approver role</dt><dd>${escapeHtml(info.role)}</dd>
        <dt>Active assignment records</dt><dd>${Number(summary.assignment_count || 0)} department/category assignments</dd>
        <dt>Eligible active accounts</dt><dd>${Number(summary.eligible_user_count || 0)} COREX accounts</dd>
      </dl>
      <div class="gp-config-note">${escapeHtml(info.assignment)}</div>
      <div class="gp-config-note"><strong>Approve:</strong> records the decision, notifies relevant parties, and advances to the next configured stage. The last approval activates the approved pass lifecycle.</div>
      <div class="gp-config-note"><strong>Reject:</strong> records the rejection and ends the request. The existing backend requires a rejection note.</div>
      <a href="${root.dataset.approversUrl}">Manage approver assignments →</a>`;
  }

  function render() {
    if (!stageInfo[selected] && !["START", "APPROVED", "REJECTED"].includes(selected)) {
      selected = workflow[0] || "START";
    }
    renderLibrary();
    renderFlow();
    renderConfig();
    updateHistoryButtons();
  }

  function moveStage(fromIndex, toIndex) {
    if (fromIndex < 0 || fromIndex >= workflow.length || toIndex < 0 || toIndex > workflow.length) return;
    const next = workflow.slice();
    const [stage] = next.splice(fromIndex, 1);
    next.splice(Math.min(toIndex, next.length), 0, stage);
    selected = stage;
    commit(next);
  }

  function addStage(level, index) {
    if (!stageInfo[level] || workflow.includes(level)) return;
    const next = workflow.slice();
    let insertAt = Number.isInteger(index) ? index : next.length;
    if (index === undefined && workflow.includes(selected)) {
      insertAt = workflow.indexOf(selected) + 1;
    }
    insertAt = Math.max(0, Math.min(insertAt, next.length));
    next.splice(insertAt, 0, level);
    selected = level;
    commit(next);
  }

  function setValidation(kind, messages) {
    validation.replaceChildren();
    validation.className = `gp-workflow-validation${kind ? ` is-${kind}` : ""}`;
    if (!messages.length) return;
    const label = document.createElement("strong");
    label.textContent = kind === "valid" ? "Workflow is structurally valid." : kind === "warning" ? "Review before publishing:" : "Workflow needs attention:";
    validation.append(label);
    if (messages.length > 1 || kind !== "valid") {
      const list = document.createElement("ul");
      messages.forEach((message) => {
        const item = document.createElement("li");
        item.textContent = message;
        list.append(item);
      });
      validation.append(list);
    } else {
      const message = document.createElement("span");
      message.textContent = ` ${messages[0]}`;
      validation.append(message);
    }
  }

  async function sendJson(url, method, payload) {
    const response = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      credentials: "same-origin",
      body: JSON.stringify(payload)
    });
    const result = await response.json();
    if (!response.ok || !result.success) {
      throw new Error(result.error?.message || "The workflow request could not be completed.");
    }
    return result.data;
  }

  async function validateWorkflow() {
    setValidation("", []);
    try {
      const result = await sendJson(root.dataset.validationUrl, "POST", { approval_workflow: workflow });
      if (!result.valid) {
        setValidation("error", result.errors || ["The workflow could not be validated."]);
        return false;
      }
      if ((result.warnings || []).length) {
        setValidation("warning", result.warnings);
      } else {
        setValidation("valid", ["All selected stages are supported and active approver accounts exist."]);
      }
      return true;
    } catch (error) {
      setValidation("error", [error.message]);
      return false;
    }
  }

  function workflowChanges() {
    const oldStages = initialWorkflow;
    const added = workflow.filter((level) => !oldStages.includes(level));
    const removed = oldStages.filter((level) => !workflow.includes(level));
    const keptOld = oldStages.filter((level) => workflow.includes(level));
    const keptNew = workflow.filter((level) => oldStages.includes(level));
    return {
      added,
      removed,
      reordered: !sameWorkflow(keptOld, keptNew),
      oldStages,
      newStages: workflow
    };
  }

  function listText(items) {
    return items.length ? items.map((level) => stageInfo[level].label).join(" → ") : "None";
  }

  function openPublishDialog() {
    const changes = workflowChanges();
    root.querySelector("[data-publish-current]").textContent = listText(changes.oldStages);
    root.querySelector("[data-publish-proposed]").textContent = listText(changes.newStages);
    root.querySelector("[data-publish-added]").textContent = listText(changes.added);
    root.querySelector("[data-publish-removed]").textContent = listText(changes.removed);
    root.querySelector("[data-publish-reordered]").textContent = changes.reordered ? "Yes" : "No";
    root.querySelector("[data-publish-reason]").value = "";
    publishDialog.showModal();
  }

  root.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const action = button.dataset.action;
    if (action === "add-stage") {
      addStage(button.dataset.stage);
    } else if (action === "select-stage") {
      selected = button.dataset.stage;
      render();
    } else if (action === "move-up") {
      moveStage(Number(button.dataset.index), Number(button.dataset.index) - 1);
    } else if (action === "move-down") {
      moveStage(Number(button.dataset.index), Number(button.dataset.index) + 1);
    } else if (action === "remove-stage") {
      pendingRemoval = Number(button.dataset.index);
      const level = workflow[pendingRemoval];
      root.querySelector("[data-remove-stage-name]").textContent = stageInfo[level]?.label || "This stage";
      removeDialog.showModal();
    } else if (action === "undo" && historyIndex > 0) {
      historyIndex -= 1;
      workflow = history[historyIndex].slice();
      render();
    } else if (action === "redo" && historyIndex < history.length - 1) {
      historyIndex += 1;
      workflow = history[historyIndex].slice();
      render();
    } else if (action === "validate") {
      await validateWorkflow();
    } else if (action === "publish") {
      if (await validateWorkflow()) openPublishDialog();
    } else if (action === "zoom-in") {
      zoom = Math.min(1.35, Math.round((zoom + 0.1) * 100) / 100);
      zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
      renderFlow();
    } else if (action === "zoom-out") {
      zoom = Math.max(0.7, Math.round((zoom - 0.1) * 100) / 100);
      zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
      renderFlow();
    } else if (action === "fit") {
      zoom = 1;
      zoomLabel.textContent = "100%";
      viewport.scrollTo({ top: 0, left: 0, behavior: "smooth" });
      renderFlow();
    } else if (action === "pan") {
      panMode = !panMode;
      viewport.classList.toggle("is-panning", panMode);
      button.setAttribute("aria-pressed", String(panMode));
      button.textContent = panMode ? "Pan: on" : "Pan canvas";
    } else if (action === "confirm-remove") {
      if (pendingRemoval >= 0) {
        const next = workflow.slice();
        const [removed] = next.splice(pendingRemoval, 1);
        selected = next[Math.max(0, pendingRemoval - 1)] || next[0] || "START";
        pendingRemoval = -1;
        removeDialog.close();
        commit(next);
      }
    } else if (action === "cancel-remove") {
      pendingRemoval = -1;
      removeDialog.close();
    } else if (action === "cancel-publish") {
      publishDialog.close();
    }
  });

  flow.addEventListener("click", (event) => {
    if (event.target.closest("[data-action]")) return;
    const node = event.target.closest("[data-stage-node]");
    const start = event.target.closest("[data-select-start]");
    const outcome = event.target.closest("[data-select-outcome]");
    if (node) selected = node.dataset.stageNode;
    else if (start) selected = "START";
    else if (outcome) selected = outcome.dataset.selectOutcome;
    else return;
    render();
  });

  root.addEventListener("dragstart", (event) => {
    const palette = event.target.closest("[data-drag-stage]");
    const node = event.target.closest("[data-stage-node]");
    if (palette && palette.draggable) {
      dragState = { type: "add", level: palette.dataset.dragStage };
      event.dataTransfer.setData("text/plain", palette.dataset.dragStage);
      event.dataTransfer.effectAllowed = "copy";
    } else if (node && !event.target.closest("button")) {
      dragState = { type: "move", index: Number(node.dataset.stageIndex) };
      event.dataTransfer.setData("text/plain", String(dragState.index));
      event.dataTransfer.effectAllowed = "move";
      node.classList.add("is-dragging");
    } else {
      event.preventDefault();
    }
  });
  root.addEventListener("dragend", () => {
    dragState = null;
    root.querySelectorAll(".is-dragging,.gp-workflow-drop-target").forEach((item) => {
      item.classList.remove("is-dragging", "gp-workflow-drop-target");
    });
  });
  root.addEventListener("dragover", (event) => {
    const target = event.target.closest("[data-drop-index]");
    if (!target || !dragState) return;
    event.preventDefault();
    target.classList.add("gp-workflow-drop-target");
    event.dataTransfer.dropEffect = dragState.type === "add" ? "copy" : "move";
  });
  root.addEventListener("dragleave", (event) => {
    const target = event.target.closest("[data-drop-index]");
    if (target && !target.contains(event.relatedTarget)) target.classList.remove("gp-workflow-drop-target");
  });
  root.addEventListener("drop", (event) => {
    const target = event.target.closest("[data-drop-index]");
    if (!target || !dragState) return;
    event.preventDefault();
    const index = Number(target.dataset.dropIndex);
    if (dragState.type === "add") addStage(dragState.level, index);
    else {
      const isAppendTarget = target === flow;
      const insertionIndex = !isAppendTarget && dragState.index < index ? index - 1 : index;
      moveStage(dragState.index, insertionIndex);
    }
    dragState = null;
  });

  let panStart = null;
  viewport.addEventListener("pointerdown", (event) => {
    if (!panMode || event.button !== 0) return;
    panStart = { x: event.clientX, y: event.clientY, left: viewport.scrollLeft, top: viewport.scrollTop };
    viewport.setPointerCapture(event.pointerId);
  });
  viewport.addEventListener("pointermove", (event) => {
    if (!panStart) return;
    viewport.scrollLeft = panStart.left - (event.clientX - panStart.x);
    viewport.scrollTop = panStart.top - (event.clientY - panStart.y);
  });
  viewport.addEventListener("pointerup", () => { panStart = null; });
  viewport.addEventListener("pointercancel", () => { panStart = null; });

  root.addEventListener("keydown", (event) => {
    if (!(event.ctrlKey || event.metaKey) || !["z", "y"].includes(event.key.toLowerCase())) return;
    if (event.target.matches("input,textarea,select,[contenteditable=true]")) return;
    event.preventDefault();
    if (event.key.toLowerCase() === "y" || event.shiftKey) {
      if (historyIndex < history.length - 1) {
        historyIndex += 1;
        workflow = history[historyIndex].slice();
        render();
      }
    } else if (historyIndex > 0) {
      historyIndex -= 1;
      workflow = history[historyIndex].slice();
      render();
    }
  });

  root.querySelector("[data-publish-form]").addEventListener("submit", async (event) => {
    event.preventDefault();
    const reason = root.querySelector("[data-publish-reason]").value.trim();
    if (!reason) {
      root.querySelector("[data-publish-reason]").focus();
      return;
    }
    const button = root.querySelector("[data-action='confirm-publish']");
    button.disabled = true;
    button.textContent = "Publishing…";
    try {
      await sendJson(root.dataset.publishUrl, "PUT", {
        approval_workflow: workflow,
        change_reason: reason,
        expected_workflow_version: Number(root.dataset.version)
      });
      publishDialog.close();
      setValidation("valid", ["Workflow published, versioned, and recorded in the administrative audit log."]);
      window.setTimeout(() => window.location.reload(), 700);
    } catch (error) {
      setValidation("error", [error.message]);
    } finally {
      button.disabled = false;
      button.textContent = "Publish and apply";
    }
  });

  render();
})();
