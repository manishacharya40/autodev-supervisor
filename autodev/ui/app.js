const board = document.querySelector("#board");
const count = document.querySelector("#count");
const updated = document.querySelector("#updated");
const globalControls = document.querySelector("#global-controls");
const controlStatus = document.querySelector("#control-status");
let controlToken = "";
let actionPending = false;
let refreshPending = false;

const supervisorLabels = {
  queued: ["Waiting for review", "wait"], sending: ["Submitting review", "wait"],
  submitted: ["Review requested", ""], blocked: ["Blocked", "error"],
  uncertain: ["Awaiting receipt confirmation", "wait"], reviewed: ["Reviewed", "good"]
};
const workerLabels = {
  starting: ["Starting worker", "wait"], running: ["Run started", ""],
  switching_models: ["Switching models", "wait"], provider_wait: ["Waiting for model", "wait"],
  succeeded: ["Worker finished", "good"], failed: ["Failed", "error"],
  interrupted: ["Interrupted", "error"], blocked: ["Blocked", "error"]
};
function node(tag, value, style) {
  const item = document.createElement(tag);
  if (value) item.textContent = value;
  if (style) item.className = style;
  return item;
}
function badge(state) {
  return node("span", state[0], `badge ${state[1]}`);
}
function date(value) {
  const time = new Date(value);
  return Number.isNaN(time.valueOf()) ? "Unknown time" : time.toLocaleString();
}
function renderControls(target, labels, project = null) {
  target.replaceChildren();
  for (const [action, label] of labels) {
    const button = node("button", label);
    button.type = "button";
    button.dataset.action = action;
    button.dataset.project = project ?? "";
    button.disabled = actionPending;
    button.addEventListener("click", () => control(action, project));
    target.append(button);
  }
}
async function control(action, project) {
  if (actionPending || !controlToken) return;
  actionPending = true;
  for (const button of document.querySelectorAll("button[data-action]")) button.disabled = true;
  controlStatus.textContent = "Applying project control…";
  try {
    const response = await fetch(`/api/control/${action}`, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-AutoDev-Control": controlToken},
      body: JSON.stringify({project})
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error ?? "Control request failed.");
    controlStatus.textContent = data.projects.length ? "Project control saved." : "No registered projects.";
  } catch (error) {
    controlStatus.textContent = error.message;
  } finally {
    actionPending = false;
    await refresh();
  }
}
function renderProject(project, open) {
  const item = node("article", null, "project");
  const info = node("div");
  info.append(node("h2", project.name), node("p", `${project.repository} · ${project.branch}`, "meta"));
  const supervisor = node("div");
  supervisor.append(node("span", "ChatGPT supervisor", "label"));
  const state = project.supervisor;
  const review = state?.review;
  const handover = state?.handover;
  const awaitingHandover = handover && handover.activated_at === null;
  const supervisorState = !project.registered ? ["Setup needed", "wait"]
    : awaitingHandover ? ["Handing over", "wait"]
    : state.mode === "stopped" ? ["Stopped", "wait"]
    : state.mode === "paused" ? ["Paused", "wait"]
    : (supervisorLabels[review?.state] ?? ["No review recorded", ""]);
  supervisor.append(badge(supervisorState));
  if (review?.task_id) supervisor.append(node("p", review.task_id, "meta"));

  const worker = node("div");
  worker.append(node("span", "OpenCode worker", "label"));
  const checkpoint = project.worker;
  const workerState = checkpoint?.reason === "account_quota_exhausted" ? ["Out of credit", "wait"]
    : (workerLabels[checkpoint?.status] ?? ["No worker run recorded", ""]);
  worker.append(badge(workerState));
  if (checkpoint) {
    worker.append(node("p", `${checkpoint.task}${checkpoint.model ? ` · ${checkpoint.model}` : ""}`, "meta"));
    worker.append(node("p", `Recorded ${date(checkpoint.updated_at)}`, "meta"));
    if (checkpoint.retry_at) worker.append(node("p", `Next retry ${date(checkpoint.retry_at * 1000)}`, "meta"));
  }
  const totals = node("div");
  totals.append(node("span", "Reviews", "label"), node("p", state ? `${state.reviewed} reviewed` : "No records"),
                node("p", state ? `${state.pending} pending` : "", "meta"));

  if (state) {
    const actions = node("div", null, "controls");
    const available = state.mode === "stopped" ? [["start", "Start"]]
      : [[state.mode === "paused" ? "resume" : "pause", state.mode === "paused" ? "Resume" : "Pause"],
         ["stop", "Stop"]];
    renderControls(actions, available, project.id);
    totals.append(actions);
  }
  const details = node("details", null, "details");
  details.dataset.project = project.id;
  details.open = open.has(project.id);
  details.append(node("summary", "Details"));
  const link = node("a", "Open ChatGPT conversation");
  link.href = project.conversation_url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  const conversation = node("p");
  conversation.append(link);
  details.append(conversation);
  if (state) details.append(node("p", `Supervisor generation ${state.generation}`, "meta"));
  if (review?.verdict) details.append(node("p", `Recorded verdict: ${review.verdict}`, "meta"));
  if (review?.evidence_commit) details.append(node("p", `Evidence commit: ${review.evidence_commit}`, "meta"));
  if (review?.receipt_id) details.append(node("p", `Receipt ID: ${review.receipt_id}`, "meta"));
  if (checkpoint?.reason) details.append(node("p", `Worker checkpoint: ${checkpoint.reason}`, "meta"));
  if (checkpoint?.started_at) details.append(node("p", `Worker started ${date(checkpoint.started_at)}`, "meta"));
  if (Number.isFinite(checkpoint?.worker_seconds)) {
    details.append(node("p", `Recorded worker time: ${Math.round(checkpoint.worker_seconds)} seconds`, "meta"));
  }
  if (checkpoint?.model_failures?.length) {
    const list = node("ul");
    for (const change of checkpoint.model_failures.slice(-8).reverse()) {
      list.append(node("li", `${date(change.at)} · ${change.model} · ${change.reason}`, "meta"));
    }
    details.append(list);
  }
  const canvas = project.canvas;
  if (canvas) {
    const panel = node("section", null, "canvas");
    panel.append(node("h3", "OpenHands worker session"));
    panel.append(node("p", canvas.available ? canvas.execution_status : canvas.reason, "meta"));
    if (canvas.url) {
      const workerLink = node("a", "Open Agent Canvas");
      workerLink.href = canvas.url;
      workerLink.target = "_blank";
      workerLink.rel = "noopener noreferrer";
      panel.append(workerLink);
    }
    details.append(panel);
  }
  const events = state?.activity ?? [];
  if (events.length) {
    const list = node("ul");
    for (const event of events) {
      const label = supervisorLabels[event.state]?.[0] ?? event.state;
      list.append(node("li", `${date(event.recorded_at)} · ${event.task_id} · ${label}`, "meta"));
    }
    details.append(list);
  } else {
    details.append(node("p", "No review activity recorded.", "meta"));
  }
  item.append(info, supervisor, worker, totals, details);
  return item;
}

async function refresh() {
  if (refreshPending) return;
  refreshPending = true;
  try {
    const response = await fetch("/api/status", {cache:"no-store"});
    if (!response.ok) throw new Error("Status unavailable");
    const state = await response.json();
    const selected = document.activeElement?.dataset;
    const open = new Set([...board.querySelectorAll("details[open]")].map(item => item.dataset.project));
    controlToken = state.control_token;
    globalControls.hidden = !state.projects.some(project => project.registered);
    if (!globalControls.hidden) renderControls(globalControls, [
      ["start", "Start all"], ["pause", "Pause all"], ["resume", "Resume all"], ["stop", "Stop all"]
    ]);
    count.textContent = `${state.projects.length} ${state.projects.length === 1 ? "project" : "projects"}`;
    updated.textContent = `Updated ${date(state.observed_at)}`;
    board.replaceChildren(...state.projects.map(project => renderProject(project, open)));
    if (!state.projects.length) board.append(node("p", "No projects are configured.", "empty"));
    if (selected?.action) {
      const same = [...document.querySelectorAll("button[data-action]")].find(button =>
        button.dataset.action === selected.action && button.dataset.project === selected.project);
      same?.focus();
    }
  } catch {
    updated.textContent = "Live state unavailable. Showing the last successful update.";
  } finally {
    refreshPending = false;
  }
}
refresh();
setInterval(refresh, 5000);
