const board = document.querySelector("#board");
const count = document.querySelector("#count");
const updated = document.querySelector("#updated");

const supervisorLabels = {
  queued: ["Waiting for review", "wait"], sending: ["Submitting review", "wait"],
  submitted: ["Review requested", ""], blocked: ["Blocked", "error"],
  uncertain: ["Awaiting receipt confirmation", "wait"], reviewed: ["Reviewed", "good"]
};
const workerLabels = {
  running: ["Run started", ""], provider_wait: ["Waiting for model", "wait"],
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
    : state.paused ? ["Paused", "wait"]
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
  try {
    const response = await fetch("/api/status", {cache:"no-store"});
    if (!response.ok) throw new Error("Status unavailable");
    const state = await response.json();
    const open = new Set([...board.querySelectorAll("details[open]")].map(item => item.dataset.project));
    count.textContent = `${state.projects.length} ${state.projects.length === 1 ? "project" : "projects"}`;
    updated.textContent = `Updated ${date(state.observed_at)}`;
    board.replaceChildren(...state.projects.map(project => renderProject(project, open)));
    if (!state.projects.length) board.append(node("p", "No projects are configured.", "empty"));
  } catch {
    updated.textContent = "Live state unavailable. Showing the last successful update.";
  } finally {
    setTimeout(refresh, 5000);
  }
}
refresh();
