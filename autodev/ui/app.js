const board = document.querySelector("#board");
const count = document.querySelector("#count");
const updated = document.querySelector("#updated");
const globalControls = document.querySelector("#global-controls");
const controlStatus = document.querySelector("#control-status");
const projectDialog = document.querySelector("#project-dialog");
const projectForm = projectDialog.querySelector("form");
const saveTemplateDialog = document.querySelector("#save-template-dialog");
const handoverDialog = document.querySelector("#handover-dialog");
const backupChatsDialog = document.querySelector("#backup-chats-dialog");
const handoverNoticeDialog = document.querySelector("#handover-notice");
const shownHandoverNotices = new Set();
const phoneAlertsDialog = document.querySelector("#phone-alerts-dialog");
let phoneAlerts;
const resourceDialog = document.querySelector("#resource-dialog");
const modelDialog = document.querySelector("#model-dialog");
const taskPicker = modelDialog.querySelector("[name=task]");
const modelPicker = modelDialog.querySelector("#available-models");
const addModel = modelDialog.querySelector("#add-model");
let modelEditor = null;
let resourcePolicy = {};
let controlToken = "";
let actionPending = false;
let refreshPending = false;
const startingBriefings = new Set();
const recoveryDialog = document.querySelector("#recovery-dialog");
const recoveryReport = document.querySelector("#recovery-report");
const recoveryFeedback = document.querySelector("#recovery-feedback");
const recoveryAction = document.querySelector("#recovery-action");
const supportForm = document.querySelector("#support-form");
const sendSupport = supportForm.querySelector("button[type=submit]");
const copyDiagnostics = document.querySelector("#copy-diagnostics");
const saveDiagnostics = document.querySelector("#save-diagnostics");
const planPreviewDialog = document.querySelector("#plan-preview-dialog");
const planPreviewTasks = document.querySelector("#plan-preview-tasks");
const planPreviewStatus = document.querySelector("#plan-preview-status");
const approveChatPlan = document.querySelector("#approve-chat-plan");
const requestingChatPlans = new Set();
const newProjectSetups = new Set();
let openDiagnostic = null;
let latestServiceIssue = null;

const supervisorLabels = {
  queued: ["Waiting for review", "wait"], sending: ["Submitting review", "wait"],
  submitted: ["Review requested", ""], blocked: ["Blocked", "error"],
  uncertain: ["Awaiting receipt confirmation", "wait"], reviewed: ["Reviewed", "good"]
};
const workerLabels = {
  starting: ["Starting worker", "wait"], running: ["Run started", ""],
  switching_models: ["Switching models", "wait"], provider_wait: ["Waiting for model", "wait"],
  succeeded: ["Worker finished", "good"], failed: ["Failed", "error"],
  interrupted: ["Interrupted", "error"], blocked: ["Blocked", "error"],
  crashed: ["Crashed", "error"], evidence_missing: ["Evidence missing", "error"]
};
const dispatchActions = {
  worker_capacity_wait: "Scheduler is waiting for a worker slot.",
  dispatching: "Scheduler is checking the task checkpoint and launch conditions.",
  running: "OpenCode owns this task.",
  review_queued: "The relay will submit this task for independent review.",
  review_pending: "The relay is waiting for a verified supervisor receipt.",
  provider_wait: "The scheduler will check available free models again.",
  publication_wait: "The scheduler will retry publication from the saved checkpoint.",
  worker_recovery_wait: "AutoDev is waiting for the original OpenCode worker to exit before reconciling this task.",
  database_retry: "The scheduler will retry the database operation.",
  scheduler_retry: "AutoDev will restart this project’s scheduler and reconcile its task checkpoint.",
  supervisor_handover: "Waiting for the incoming supervisor to verify the handover.",
  review_withheld: "The review was withheld. Its receipt explains what remains unresolved.",
  correction_limit_exhausted: "The authorized correction budget is exhausted.",
  no_approved_correction: "There is no authorized correction for this outcome.",
  no_scoped_correction: "The supervisor did not provide a corrective objective.",
  plan_complete: "The approved standing plan has finished."
};
const automaticWaits = {
  provider_wait: "Waiting for an eligible worker model",
  publication_wait: "Waiting to retry GitHub publication",
  worker_recovery_wait: "Waiting for the previous worker to exit",
  database_retry: "Waiting to retry the local database",
  scheduler_retry: "Waiting to restart the scheduler",
  worker_capacity_wait: "Waiting for a worker slot",
  fixture_waiting_for_arrival: "Waiting for the next scheduled task"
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
async function setupCheck(project = null) {
  try {
    const response = await request("/api/setup-check", {project});
    const data = await response.json();
    const entries = [
      ["Python", data.python], ["Git", data.git ? "available" : "install required"],
      ["GitHub CLI", !data.github_cli ? "install required" : data.github_signed_in ? "signed in" : "sign-in required"]
    ];
    if (project) entries.push(["OpenCode", data.opencode ? "available" : "check executable"],
      ["Repository", data.repository_readable ? "readable" : "unverified"],
      ["Desktop chat", data.chat_verified ? "verified" : "open the registered chat"]);
    controlStatus.textContent = entries.map(([name, status]) => `${name} · ${status}`).join(" | ");
  } catch (error) {
    controlStatus.textContent = error.message;
  }
}
async function request(path, data, mime = "application/json") {
  const response = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": mime, "X-AutoDev-Control": controlToken},
    body: mime === "application/json" ? JSON.stringify(data) : data
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error ?? "AutoDev could not apply this request.");
  }
  return response;
}
function setupForm(dialog, path, transform) {
  const form = dialog.querySelector("form");
  form.querySelector("[data-close]").addEventListener("click", () => dialog.close());
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const status = form.querySelector(".form-status");
    if (path === "/api/projects") status.textContent = "Preparing the project…";
    const submits = form.querySelectorAll("button[type=submit]");
    submits.forEach(button => { button.disabled = true; });
    try {
      const response = await request(path, transform(Object.fromEntries(new FormData(form)), event.submitter));
      const project = path === "/api/projects" ? await response.json() : null;
      if (project && !project.delivery) newProjectSetups.add(project.project);
      dialog.close();
      controlStatus.textContent = path === "/api/handover" ? "Handover prepared. Waiting for the new supervisor."
        : path === "/api/project-templates" ? "Template saved."
        : path === "/api/installation-chat" ? "Chat linked. Installation checks will start automatically."
        : path === "/api/resources" ? "Resource settings saved."
        : path === "/api/model-preferences" ? "Model choices saved."
        : path === "/api/backup-chats" ? "Backup chats saved."
        : project.delivery === "submitted" ? "Project started." : "Project added.";
      await refresh();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      submits.forEach(button => { button.disabled = false; });
    }
  });
}

const installationChatButton = document.querySelector("#installation-chat-settings");
const installationChatDialog = document.querySelector("#installation-chat-dialog");
installationChatButton.addEventListener("click", () => installationChatDialog.showModal());
setupForm(installationChatDialog, "/api/installation-chat", (data, submitter) =>
  submitter?.id === "use-open-installation-chat" ? {use_open_chat:true} : data);

const phoneForm = phoneAlertsDialog.querySelector("form");
const phoneStatus = phoneForm.querySelector(".form-status");
const phoneEnable = phoneForm.querySelector("button[type=submit]");
const phoneDisable = phoneForm.querySelector("[data-disable]");
function updatePhoneProvider() {
  const telegram = phoneForm.elements.provider.value === "telegram";
  phoneForm.querySelector("[data-telegram]").hidden = !telegram;
  for (const label of phoneForm.querySelectorAll("[data-ntfy]")) {
    label.hidden = telegram;
    label.querySelector("input").disabled = telegram;
    label.querySelector("input").required = !telegram;
  }
  phoneForm.querySelector("[data-token-label]").textContent = telegram ? "Telegram bot token" : "Publish access token";
  const savedProvider = phoneAlerts?.provider ?? "ntfy";
  phoneForm.elements.token.placeholder = phoneAlerts?.enabled && savedProvider === phoneForm.elements.provider.value
    ? "Leave blank to reuse the saved token" : "";
}
phoneForm.elements.provider.addEventListener("change", () => {
  phoneForm.elements.token.value = "";
  updatePhoneProvider();
});
document.querySelector("#phone-alert-settings").addEventListener("click", () => {
  phoneForm.reset();
  phoneForm.elements.provider.value = phoneAlerts?.enabled ? phoneAlerts.provider ?? "ntfy" : "telegram";
  phoneForm.elements.pairing_code.value = "autodev-" + crypto.randomUUID().replaceAll("-", "");
  phoneForm.elements.server.value = phoneAlerts?.server ?? "https://ntfy.sh";
  phoneForm.elements.topic.value = phoneAlerts?.topic ?? "";
  updatePhoneProvider();
  phoneDisable.disabled = !phoneAlerts?.enabled;
  phoneStatus.textContent = phoneAlerts?.enabled ? phoneAlerts.last ?? "Phone alerts are enabled." : "";
  phoneAlertsDialog.showModal();
});
phoneForm.querySelector("[data-close]").addEventListener("click", () => phoneAlertsDialog.close());
async function setPhoneAlerts(enabled) {
  phoneEnable.disabled = phoneDisable.disabled = true;
  phoneStatus.textContent = enabled ? "Sending a test alert…" : "";
  try {
    const response = await request(enabled ? "/api/phone-alerts" : "/api/phone-alerts/disable",
      enabled ? Object.fromEntries(new FormData(phoneForm)) : {});
    phoneAlerts = await response.json();
    const provider = phoneAlerts.provider === "telegram" ? "Telegram" : "ntfy";
    phoneStatus.textContent = enabled ? `Test accepted by ${provider}. Check that it appeared on your phone.` : "Phone alerts are disabled.";
    phoneForm.elements.token.value = "";
    updatePhoneProvider();
  } catch (error) {
    phoneStatus.textContent = error.message;
  } finally {
    phoneEnable.disabled = false;
    phoneDisable.disabled = !phoneAlerts?.enabled;
  }
}
phoneForm.addEventListener("submit", event => {
  event.preventDefault();
  setPhoneAlerts(true);
});
phoneDisable.addEventListener("click", () => setPhoneAlerts(false));
const projectPlanFields = ["plan", "code_policy", "memory", "publish_worker_answer",
  "allow_dynamic_readonly_corrections", "allow_dynamic_code_corrections"];
function parseProjectPlan(text) {
  const parsed = JSON.parse(text);
  if (Array.isArray(parsed)) return {plan:parsed};
  if (!parsed || typeof parsed !== "object" || Object.keys(parsed).some(field => !projectPlanFields.includes(field))) {
    throw new Error("Enter an AutoDev task list or a plan with approved permissions.");
  }
  return parsed;
}
setupForm(projectDialog, "/api/projects", ({plan_setup, ...data}) =>
  ({...data, ...(plan_setup.trim() ? parseProjectPlan(plan_setup) : {})}));
setupForm(saveTemplateDialog, "/api/project-templates", data => ({...data, operation:"save"}));

const templatePicker = projectForm.elements.template;
const templateRow = document.querySelector("#template-picker-row");
let appliedTemplate = "";
async function openProjectForm() {
  projectForm.reset();
  document.querySelector("#project-advanced-settings").open = false;
  appliedTemplate = "";
  const feedback = projectForm.querySelector(".form-status");
  feedback.textContent = "";
  templateRow.hidden = true;
  templatePicker.replaceChildren(new Option("No template", ""));
  projectDialog.showModal();
  try {
    const response = await request("/api/project-templates", {operation:"list"});
    const {templates} = await response.json();
    templatePicker.append(...templates.map(template => new Option(template.name, template.id)));
    templateRow.hidden = !templates.length;
  } catch (error) {
    feedback.textContent = error.message;
  }
}

templatePicker.addEventListener("change", async () => {
  const feedback = projectForm.querySelector(".form-status");
  const saveProject = projectForm.querySelector("button[type=submit]");
  const templateId = templatePicker.value;
  saveProject.disabled = true;
  templatePicker.disabled = true;
  try {
    const template = templateId
      ? await (await request("/api/project-templates", {operation:"load", template:templateId})).json()
      : {};
    const plan = Object.fromEntries(projectPlanFields.filter(field => field in template
      && (field !== "plan" || template.plan.length)).map(field => [field, template[field]]));
    projectForm.elements.plan_setup.value = templateId ? JSON.stringify(plan, null, 2) : "";
    appliedTemplate = templateId;
    feedback.textContent = templateId ? "Review the loaded plan and rules before saving this project." : "";
  } catch (error) {
    templatePicker.value = appliedTemplate;
    feedback.textContent = error.message;
  } finally {
    templatePicker.disabled = false;
    saveProject.disabled = false;
  }
});
setupForm(handoverDialog, "/api/handover", data => data);
setupForm(backupChatsDialog, "/api/backup-chats", data => ({
  project: data.project,
  chats: Array.from({length: 5}, (_, index) => ({
    name: data[`backup-name-${index}`].trim(),
    url: data[`backup-url-${index}`].trim()
  })).filter(chat => chat.url)
}));

function openBackupChats(project) {
  const form = backupChatsDialog.querySelector("form");
  const slots = form.querySelector("#backup-chat-slots");
  const feedback = form.querySelector(".form-status");
  const pool = project.supervisor.backup_chats;
  form.elements.project.value = project.id;
  feedback.textContent = "";
  slots.replaceChildren();
  for (let index = 0; index < 5; index++) {
    const saved = pool?.available[index];
    const group = node("fieldset", null, "controls");
    group.append(node("legend", `Backup slot ${index + 1}`));
    const name = node("input");
    name.name = `backup-name-${index}`;
    name.maxLength = 120;
    name.value = saved?.name ?? `backup-${(pool?.used_count ?? 0) + index + 1}`;
    const nameLabel = node("label", "Chat name");
    nameLabel.append(name);
    const url = node("input");
    url.type = "url";
    url.name = `backup-url-${index}`;
    url.value = saved?.url ?? "";
    const urlLabel = node("label", "Conversation URL");
    urlLabel.append(url);
    const select = node("button", "Use open chat");
    select.type = "button";
    select.addEventListener("click", async () => {
      select.disabled = true;
      try {
        const response = await request("/api/chatgpt-project", {});
        const selected = await response.json();
        if (selected.chatgpt_project_url !== project.chatgpt_project_url) {
          throw new Error("Select a chat inside this ChatGPT Project.");
        }
        url.value = selected.conversation_url;
        feedback.textContent = `Chat selected for slot ${index + 1}.`;
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        select.disabled = false;
      }
    });
    group.append(nameLabel, urlLabel, select);
    slots.append(group);
  }
  backupChatsDialog.showModal();
}
setupForm(resourceDialog, "/api/resources", data => Object.fromEntries(
  Object.entries(data).map(([name, value]) => [name, Number(value)])));
setupForm(modelDialog, "/api/model-preferences", data => ({
  project: modelEditor.project,
  rankings: Object.fromEntries(modelEditor.changes),
  ollama_fallback: data.ollama_fallback === "on"
}));

function renderModelRanking() {
  const editor = modelEditor;
  const task = taskPicker.value;
  const order = editor.changes.get(task) ?? editor.rankings.get(task) ?? [];
  const list = modelDialog.querySelector(".model-ranking");
  list.replaceChildren(...order.map((name, position) => {
    const item = node("li");
    const row = node("div");
    row.append(node("span", name, "model-name"));
    for (const [label, destination] of [["Up", position - 1], ["Down", position + 1], ["Remove", null]]) {
      const button = node("button", label);
      button.type = "button";
      button.setAttribute("aria-label", `${label} ${name}`);
      button.disabled = destination !== null && (destination < 0 || destination >= order.length);
      button.addEventListener("click", () => {
        const next = order.slice();
        next.splice(position, 1);
        if (destination !== null) next.splice(destination, 0, name);
        editor.changes.set(task, next);
        renderModelRanking();
        list.children[Math.min(destination ?? position, next.length - 1)]?.querySelector("button:not(:disabled)")?.focus();
      });
      row.append(button);
    }
    item.append(row);
    return item;
  }));
  const prior = modelPicker.value;
  const available = editor.catalog.filter(name => !order.includes(name));
  modelPicker.replaceChildren(...available.map(name => new Option(name, name)));
  if (available.includes(prior)) modelPicker.value = prior;
  modelPicker.disabled = !available.length || order.length >= 24;
  addModel.disabled = modelPicker.disabled;
}

taskPicker.addEventListener("change", renderModelRanking);
addModel.addEventListener("click", () => {
  const task = taskPicker.value;
  const old = modelEditor.changes.get(task) ?? modelEditor.rankings.get(task) ?? [];
  if (!modelPicker.value || old.includes(modelPicker.value) || old.length >= 24) return;
  modelEditor.changes.set(task, [...old, modelPicker.value]);
  renderModelRanking();
});

async function openModelEditor(project) {
  const editor = {project: project.id, catalog: [], rankings: new Map(), changes: new Map()};
  modelEditor = editor;
  const form = modelDialog.querySelector("form");
  const feedback = form.querySelector(".catalog-status");
  const submit = form.querySelector("button[type=submit]");
  const fallback = form.elements.ollama_fallback;
  form.querySelector(".form-status").textContent = "";
  feedback.textContent = "Checking model availability…";
  submit.disabled = true;
  fallback.disabled = true;
  fallback.checked = false;
  taskPicker.disabled = true;
  taskPicker.replaceChildren(new Option("Project default", ""));
  renderModelRanking();
  modelDialog.showModal();
  try {
    const response = await request("/api/model-options", {project: project.id});
    const data = await response.json();
    if (modelEditor !== editor || !modelDialog.open) return;
    editor.catalog = [...data.hosted, ...data.local];
    editor.rankings = new Map(Object.entries(data.rankings));
    fallback.checked = data.ollama_fallback;
    taskPicker.append(...data.tasks.map(task => new Option(task, task)));
    feedback.textContent = data.messages.join(" ");
    fallback.disabled = false;
    taskPicker.disabled = false;
    submit.disabled = false;
    renderModelRanking();
  } catch (error) {
    if (modelEditor === editor) feedback.textContent = error.message;
  }
}
document.querySelector("#resource-settings").addEventListener("click", () => {
  for (const [name, value] of Object.entries(resourcePolicy)) {
    const input = resourceDialog.querySelector(`[name="${name}"]`);
    if (input) input.value = value;
  }
  resourceDialog.showModal();
});
document.querySelector("#add-project").addEventListener("click", openProjectForm);
document.querySelector("#check-setup").addEventListener("click", () => setupCheck());
document.querySelector("#export-projects").addEventListener("click", async () => {
  try {
    const response = await request("/api/export", {});
    const url = URL.createObjectURL(await response.blob());
    const download = document.createElement("a");
    download.href = url;
    download.download = "AutoDev-Projects.zip";
    download.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    controlStatus.textContent = "Project backup exported.";
  } catch (error) {
    controlStatus.textContent = error.message;
  }
});
const importFile = document.querySelector("#import-file");
document.querySelector("#import-projects").addEventListener("click", () => importFile.click());
importFile.addEventListener("change", async () => {
  const file = importFile.files[0];
  if (!file) return;
  try {
    await request("/api/import", file, "application/zip");
    controlStatus.textContent = "Project backup imported.";
    await refresh();
  } catch (error) {
    controlStatus.textContent = error.message;
  } finally {
    importFile.value = "";
  }
});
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
function handoverNotice(project) {
  const state = project.supervisor;
  if (state?.mode !== "running") return null;
  const handover = state.handover;
  if (handover?.activated_at === null) {
    if (!handover.open_chat || !["ready", "blocked"].includes(handover.delivery)) return null;
    const followUp = handover.delivery === "blocked"
      ? "Click Retry handover after opening it." : "AutoDev will continue once it verifies the chat.";
    return {
      key: `${project.id}:${handover.generation}:${handover.delivery}`,
      title: `Open ${handover.open_chat} in Classic`,
      message: `For ${project.name}, open ${handover.open_chat} in ChatGPT Classic. ${followUp}`
    };
  }
  if (!state.backup_chats?.full || state.backup_chats.available.length) return null;
  return {
    key: `${project.id}:${state.generation}:exhausted`,
    title: "New ChatGPT chat needed",
    message: `For ${project.name}, create a new chat in the same ChatGPT Project and select it under Backup chats.`
  };
}

function showHandoverNotice(notice) {
  handoverNoticeDialog.querySelector("#handover-notice-title").textContent = notice.title;
  handoverNoticeDialog.querySelector("#handover-notice-message").textContent = notice.message;
  handoverNoticeDialog.dataset.key = notice.key;
  handoverNoticeDialog.showModal();
  shownHandoverNotices.add(notice.key);
}

function waitingStatus(project) {
  if (project.supervisor?.mode !== "running" || project.recovery) return null;
  const review = project.supervisor.review;
  if (review?.state === "blocked" && review.send_attempts < 4 && review.send_after > 0) {
    return {reason:"ChatGPT is not ready for the review yet", retryAt:review.send_after};
  }
  if (["submitted", "uncertain"].includes(review?.state)) {
    return {reason:"Checking GitHub for the review receipt"};
  }
  const dispatch = project.dispatch;
  const checkpoint = project.worker;
  const reason = automaticWaits[dispatch?.state];
  if (reason) {
    const retryAt = dispatch.retry_at ?? (dispatch.task === checkpoint?.task ? checkpoint.retry_at : null);
    return {reason, retryAt};
  }
  return null;
}

async function requestChatPlan(project, button, checked_unsent = false) {
  requestingChatPlans.add(project.id);
  button.disabled = true;
  try {
    await request("/api/chat-plan", {project:project.id, operation:"request", checked_unsent});
  } catch (error) {
    controlStatus.textContent = error.message;
  } finally {
    requestingChatPlans.delete(project.id);
    button.disabled = false;
    await refresh();
  }
}

async function openPlanPreview(project, draft = false) {
  planPreviewTasks.replaceChildren();
  planPreviewStatus.textContent = "Loading tasks…";
  approveChatPlan.hidden = true;
  approveChatPlan.onclick = null;
  planPreviewDialog.showModal();
  const requestId = Symbol();
  planPreviewDialog.requestId = requestId;
  try {
    const response = draft
      ? await request("/api/chat-plan", {project:project.id, operation:"preview"})
      : await request("/api/plan-preview", {project:project.id});
    const {tasks, request_id} = await response.json();
    if (planPreviewDialog.requestId !== requestId) return;
    planPreviewStatus.textContent = draft ? "Review the tasks and permissions returned by your linked chat."
      : tasks.length ? "" : "This project has no standing plan.";
    if (draft) {
      approveChatPlan.hidden = false;
      approveChatPlan.disabled = false;
      approveChatPlan.onclick = async () => {
        approveChatPlan.disabled = true;
        try {
          const result = await request("/api/chat-plan", {project:project.id, operation:"approve", request_id});
          const {delivery} = await result.json();
          planPreviewDialog.close();
          controlStatus.textContent = delivery === "submitted"
            ? "Plan approved. The project is running."
            : "Plan approved. Use Finish setup on the project card to continue.";
          await refresh();
        } catch (error) {
          planPreviewStatus.textContent = error.message;
          approveChatPlan.disabled = false;
        }
      };
    }
    for (const task of tasks) {
      const item = node("li");
      item.append(node("h3", task.id), node("p", task.objective));
      item.append(...task.warnings.map(warning => node("p", warning, "badge wait")));
      item.append(node("p", task.paths.length ? `Requested file edits · ${task.paths.join(", ")}` : "Read-only task."));
      for (const check of task.checks) item.append(node("pre", JSON.stringify(check)));
      if (task.criteria.length) {
        const criteria = node("ul");
        criteria.append(...task.criteria.map(value => node("li", value)));
        item.append(node("p", "Acceptance criteria"), criteria);
      }
      if (!draft && task.paths.length) {
        const controls = node("div", null, "controls");
        const check = node("button", "Check code task");
        check.type = "button";
        const result = node("p", null, "meta");
        result.setAttribute("role", "status");
        controls.append(check);
        check.addEventListener("click", async () => {
          check.disabled = true;
          result.textContent = "Checking the code task…";
          try {
            const reply = await request("/api/code-preflight", {project:project.id, task:task.id});
            const {ready, message} = await reply.json();
            result.textContent = ready ? `${message} The test commands will run after the edit.` : message;
          } catch (error) {
            result.textContent = error.message;
          } finally {
            check.disabled = false;
          }
        });
        item.append(controls, result);
      }
      item.append(
        node("p", task.on_pass ? `After a pass, continue to ${task.on_pass}.` : "After a pass, finish the plan."),
        node("p", task.on_reject ? `After a rejection, continue to ${task.on_reject}.`
          : task.dynamic_corrections ? "After a rejection, AutoDev can try a scoped correction."
            : "After a rejection, the task needs an owner decision.")
      );
      planPreviewTasks.append(item);
    }
  } catch (error) {
    if (planPreviewDialog.requestId === requestId) planPreviewStatus.textContent = error.message;
  }
}

document.querySelector("#close-plan-preview").addEventListener("click", () => planPreviewDialog.close());

const planFile = document.querySelector("#load-plan-file");
let planFileProject;
planFile.addEventListener("change", async () => {
  const file = planFile.files[0];
  const project = planFileProject;
  planFile.value = "";
  if (!file || !project) return;
  try {
    if (file.size > 32000) throw new Error("Choose an approved plan JSON file under 32 KB.");
    await request("/api/load-plan", {project:project.id, ...parseProjectPlan(await file.text())});
    controlStatus.textContent = "Plan loaded. The project is on hold.";
    await refresh();
    await openPlanPreview(project);
  } catch (error) {
    controlStatus.textContent = error.message;
  }
});

async function startSupervisor(project, deliveryCheck) {
  if (startingBriefings.has(project.id)) return;
  startingBriefings.add(project.id);
  controlStatus.textContent = "Starting the project…";
  try {
    const response = await request("/api/supervisor/start", {project:project.id, delivery_check:deliveryCheck});
    const {delivery} = await response.json();
    const messages = {
      submitted: "Supervisor briefing delivered. The project is running.",
      blocked: "Open the primary chat in ChatGPT Classic, then try again.",
      uncertain: "Check the primary chat for the briefing before continuing."
    };
    controlStatus.textContent = messages[delivery] ?? "Check the primary chat before continuing.";
  } catch (error) {
    controlStatus.textContent = error.message;
  } finally {
    startingBriefings.delete(project.id);
    await refresh();
  }
}

function renderProject(project, open) {
  const item = node("article", null, "project");
  const info = node("div");
  info.append(node("h2", project.name), node("p", `${project.repository} · ${project.branch}`, "meta"));
  if (project.checkout_folder) info.append(node("p", `Checkout folder · ${project.checkout_folder}`, "meta"));
  const waiting = waitingStatus(project);
  if (waiting) {
    const timing = Number.isFinite(waiting.retryAt)
      ? (waiting.retryAt * 1000 > Date.now() ? `Waiting until ${date(waiting.retryAt * 1000)}` : "Retry due now")
      : "Waiting automatically";
    info.append(badge([timing, "wait"]), node("p", waiting.reason, "meta"));
  }
  if (project.dispatch?.state === "plan_complete") {
    const summary = project.dispatch.completion;
    info.append(badge(["Plan complete", "good"]));
    if (summary) {
      info.append(node("p", `Direct passes ${summary.passed} · Correction approvals ${summary.corrections_passed} · Reviews pending ${summary.pending_reviews}`, "meta"));
    }
  }
  if (project.recovery) {
    const controls = node("div", null, "controls");
    const help = node("button", "What happened?");
    help.type = "button";
    help.dataset.action = "project-recovery";
    help.dataset.project = project.id;
    help.addEventListener("click", () => openRecovery(project.recovery, project));
    info.append(node("p", project.recovery.title), controls);
    controls.append(help);
  }
  const supervisor = node("div");
  supervisor.append(node("span", "ChatGPT supervisor", "label"));
  const state = project.supervisor;
  const briefing = state?.briefing;
  const notice = handoverNotice(project);
  const review = state?.review;
  const handover = state?.handover;
  const awaitingHandover = handover && handover.activated_at === null;
  const pool = state?.backup_chats;
  const backupsExhausted = pool?.full && !pool.available.length && !awaitingHandover;
  const receiptOverdue = ["submitted", "uncertain"].includes(review?.state)
    && Date.now() - new Date(review.updated_at).valueOf() > 5 * 60 * 1000;
  const supervisorState = !project.registered ? ["Setup needed", "wait"]
    : briefing?.state === "uncertain" ? ["Check briefing delivery", "wait"]
    : briefing ? ["Setting up", "wait"]
    : state.mode === "stopped" ? ["Stopped", "wait"]
    : state.mode === "paused" ? ["Paused", "wait"]
    : awaitingHandover ? [notice ? "Open backup chat" : "Handing over", "wait"]
    : backupsExhausted ? ["New ChatGPT chat needed", "error"]
    : pool?.full ? ["Preparing backup chat", "wait"]
    : receiptOverdue ? ["Review receipt overdue", "error"]
    : (supervisorLabels[review?.state] ?? ["No review recorded", ""]);
  supervisor.append(badge(supervisorState));
  const chatPlan = project.chat_plan;
  const projectTools = node("div", null, "controls");
  const planMessage = {
    sending: "Checking whether the setup message reached the linked chat.",
    submitted: "Asked the linked chat for its plan. If ChatGPT asks for GitHub permission, allow the plan comment.",
    uncertain: "Check the linked chat for the AutoDev setup message. AutoDev is watching for the plan.",
    blocked: "Open the linked chat in ChatGPT Classic to retry the setup message.",
    github_unavailable: "AutoDev could not verify GitHub access for the plan request. Check the connection and retry.",
    private_issue_needed: "Automatic plan transfer needs a private GitHub review issue.",
    unavailable: "The linked chat needs more information. Reply in that chat and AutoDev will watch for the draft.",
    invalid: "The linked chat returned a plan AutoDev could not read. You can request it again.",
    draft: "Review the plan to start the project.",
  }[chatPlan];
  if (briefing && !project.plan.length && planMessage) supervisor.append(node("p", planMessage, "meta"));
  if (briefing && (project.plan.length || !planMessage)) {
    const guidance = briefing.state === "uncertain"
      ? "Check the primary chat for the start message. Confirm if you see it, or retry after checking that it is absent."
      : project.plan.length ? "Setup needs one more step before the project can start."
        : "Open the linked chat in ChatGPT Classic to finish setup.";
    supervisor.append(node("p", guidance, "meta"));
  }
  if (review?.task_id) supervisor.append(node("p", review.task_id, "meta"));
  if (notice) {
    supervisor.append(node("p", notice.message, "meta"));
  } else if (pool && state.mode === "running" && project.dispatch?.state !== "plan_complete") {
    const left = pool.available.length;
    if (left === 1) {
      supervisor.append(badge(["Only one backup left", "wait"]));
    }
  }

  const worker = node("div");
  worker.append(node("span", "OpenCode worker", "label"));
  const checkpoint = project.worker;
  const phase = checkpoint?.publication_phase?.state;
  const workerState = checkpoint?.heartbeat_stale ? ["Worker heartbeat overdue", "error"]
    : state?.mode === "running" && checkpoint?.progress_stalled ? ["No recent worker progress", "wait"]
    : checkpoint?.publication_retry ? (checkpoint.publication_retry.retry_at
      ? ["Publication retry", "wait"] : ["Publication retries exhausted", "error"])
    : project.dispatch?.state === "blocked" ? ["Blocked", "error"]
    : phase === "blocked" ? ["Publication blocked", "error"]
    : phase === "testing" ? ["Testing", ""]
    : ["staging_evidence", "publishing_evidence", "verifying_evidence"].includes(phase)
      ? ["Publishing evidence", ""]
    : checkpoint?.reason === "account_quota_exhausted" ? ["Out of credit", "wait"]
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
    if (briefing && (briefing.state === "uncertain" || project.plan.length)) {
      const uncertain = briefing.state === "uncertain";
      const choices = uncertain ? [["delivered", "Confirm briefing delivered"], ["absent", "Retry after checking"]]
        : [["", "Finish setup"]];
      for (const [choice, label] of choices) {
        const button = node("button", label);
        button.type = "button";
        button.disabled = startingBriefings.has(project.id);
        button.addEventListener("click", () => {
          if (choice === "delivered" && !window.confirm("Do you see the AutoDev start message in the primary chat?")) return;
          if (choice === "absent" && !window.confirm("Have you checked that the AutoDev start message is absent from the primary chat?")) return;
          button.disabled = true;
          startSupervisor(project, choice);
        });
        actions.append(button);
      }
    } else if (!briefing) {
      renderControls(actions, available, project.id);
    }
    const handoverButton = node("button", awaitingHandover && handover.delivery === "blocked" ?
      "Retry handover" : "Change supervisor");
    handoverButton.type = "button";
    handoverButton.disabled = Boolean(briefing) || (awaitingHandover && handover.delivery !== "blocked");
    handoverButton.addEventListener("click", async () => {
      if (awaitingHandover) {
        try {
          await request("/api/handover/retry", {project:project.id});
          await refresh();
        } catch (error) {
          controlStatus.textContent = error.message;
        }
      } else {
        handoverDialog.querySelector("form").reset();
        handoverDialog.querySelector(".form-status").textContent = "";
        handoverDialog.querySelector("[name=project]").value = project.id;
        handoverDialog.showModal();
      }
    });
    (awaitingHandover && handover.delivery === "blocked" ? actions : projectTools).append(handoverButton);
    if (project.plan.length) {
      const preview = node("button", "Preview plan");
      preview.type = "button";
      preview.addEventListener("click", () => openPlanPreview(project));
      projectTools.append(preview);
    } else if (briefing && briefing.state !== "uncertain") {
      if (chatPlan === "draft") {
        const preview = node("button", "Review and start");
        preview.type = "button";
        preview.addEventListener("click", () => openPlanPreview(project, true));
        actions.append(preview);
      } else if (["sending", "uncertain"].includes(chatPlan)) {
        const retry = node("button", "Retry after checking chat");
        retry.type = "button";
        retry.disabled = requestingChatPlans.has(project.id);
        retry.addEventListener("click", () => {
          if (window.confirm("Have you checked that the AutoDev setup message is absent from the linked chat?"))
            requestChatPlan(project, retry, true);
        });
        actions.append(retry);
      } else if (!["submitted", "unavailable", "private_issue_needed"].includes(chatPlan)) {
        const getPlan = node("button", "Finish setup");
        getPlan.type = "button";
        getPlan.disabled = requestingChatPlans.has(project.id);
        getPlan.addEventListener("click", () => requestChatPlan(project, getPlan));
        actions.append(getPlan);
      }
    }
    if (notice) {
      const instructions = node("button", "Handover instructions");
      instructions.type = "button";
      instructions.addEventListener("click", () => showHandoverNotice(notice));
      actions.append(instructions);
    }
    if (project.chatgpt_project_url) {
      const backups = node("button", "Backup chats");
      backups.type = "button";
      backups.addEventListener("click", () => openBackupChats(project));
      projectTools.append(backups);
    }
    const check = node("button", "Check connection");
    check.type = "button";
    check.addEventListener("click", () => setupCheck(project.id));
    projectTools.append(check);
    if (state.mode === "running" && !awaitingHandover && review?.state === "blocked" && review.send_attempts >= 4) {
      const retry = node("button", "Retry review");
      retry.type = "button";
      retry.addEventListener("click", async () => {
        try {
          await request("/api/review/retry", {project:project.id, request_id:review.request_id});
          await refresh();
        } catch (error) {
          controlStatus.textContent = error.message;
        }
      });
      actions.append(retry);
    }
    const models = node("button", "Worker models");
    models.type = "button";
    models.addEventListener("click", () => openModelEditor(project));
    projectTools.append(models);
    if (project.template_available) {
      const template = node("button", "Save as template");
      template.type = "button";
      template.addEventListener("click", () => {
        const form = saveTemplateDialog.querySelector("form");
        form.reset();
        form.elements.project.value = project.id;
        form.querySelector(".form-status").textContent = "";
        saveTemplateDialog.showModal();
      });
      projectTools.append(template);
    }
    if (project.checkout_missing) {
      const restore = node("button", "Restore checkout");
      restore.type = "button";
      restore.addEventListener("click", async () => {
        restore.disabled = true;
        controlStatus.textContent = "Restoring the checkout from GitHub…";
        try {
          await request("/api/restore-checkout", {project:project.id});
          controlStatus.textContent = "Checkout restored.";
          await refresh();
        } catch (error) {
          controlStatus.textContent = error.message;
          restore.disabled = false;
        }
      });
      actions.append(restore);
    }
    totals.append(actions);
  }
  const details = node("details", null, "details");
  details.dataset.project = project.id;
  details.open = open.has(project.id);
  details.append(node("summary", "Details and settings"), projectTools);
  const reportControls = node("div", null, "controls");
  if (briefing && briefing.state !== "uncertain" && !project.plan.length) {
    const load = node("button", "Load approved plan file");
    load.type = "button";
    load.addEventListener("click", () => {
      planFileProject = project;
      planFile.click();
    });
    reportControls.append(load);
    const reviewOnly = node("button", "Start reviews only");
    reviewOnly.type = "button";
    reviewOnly.addEventListener("click", () => startSupervisor(project, ""));
    reportControls.append(reviewOnly);
  }
  const report = node("button", "Download run report");
  report.type = "button";
  reportControls.append(report);
  details.append(reportControls);
  report.addEventListener("click", async () => {
    report.disabled = true;
    try {
      const response = await request("/api/run-report", {project:project.id});
      const {report: text} = await response.json();
      const url = URL.createObjectURL(new Blob([text], {type:"text/markdown"}));
      const link = node("a");
      link.href = url;
      link.download = `${project.id}-run-report.md`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      controlStatus.textContent = error.message;
    } finally {
      report.disabled = false;
    }
  });
  const link = node("a", "Open ChatGPT conversation");
  link.href = project.conversation_url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  const conversation = node("p");
  conversation.append(link);
  details.append(conversation);
  if (state) details.append(node("p", `Supervisor generation ${state.generation}`, "meta"));
  if (awaitingHandover) details.append(node("p", `Handover delivery ${handover.delivery}`, "meta"));
  if (project.receipt_issue) {
    const github = node("a", "View GitHub review receipts");
    github.href = project.receipt_issue;
    github.target = "_blank";
    github.rel = "noopener noreferrer";
    const paragraph = node("p");
    paragraph.append(github);
    details.append(paragraph);
  }
  if (project.plan.length) {
    const plan = node("ol");
    for (const id of project.plan) {
      const recorded = state?.history.find(review => review.task_id === id);
      plan.append(node("li", recorded?.verdict ? `${id} · ${recorded.verdict}` : id, "meta"));
    }
    details.append(node("h3", "Approved plan"), plan);
  }
  if (state?.history.length) {
    const table = node("table", null, "history");
    const heading = table.createTHead().insertRow();
    for (const label of ["Task", "Review result", "Evidence"]) heading.append(node("th", label));
    const body = table.createTBody();
    for (const entry of state.history) {
      const row = body.insertRow();
      row.insertCell().textContent = entry.task_id;
      row.insertCell().textContent = entry.verdict ?? entry.state;
      const evidenceCell = row.insertCell();
      if (!entry.evidence_commit) {
        evidenceCell.textContent = "Diagnostic review";
        continue;
      }
      const evidence = node("a", entry.evidence_commit.slice(0, 10));
      evidence.href = `https://github.com/${project.repository}/commit/${entry.evidence_commit}`;
      evidence.target = "_blank";
      evidence.rel = "noopener noreferrer";
      evidenceCell.append(evidence);
    }
    details.append(node("h3", "Task history"), table);
  }
  if (review?.verdict) details.append(node("p", `Recorded verdict: ${review.verdict}`, "meta"));
  if (review?.evidence_commit) details.append(node("p", `Evidence commit: ${review.evidence_commit}`, "meta"));
  if (review?.evidence_commit) {
    const tests = node("a", "Open recorded test evidence");
    const root = project.evidence_root.split("/").map(encodeURIComponent).join("/");
    tests.href = `https://github.com/${project.repository}/blob/${review.evidence_commit}/${root}/tasks/${encodeURIComponent(review.task_id)}/test_results.md`;
    tests.target = "_blank";
    tests.rel = "noopener noreferrer";
    details.append(tests);
  }
  if (review?.receipt_id) details.append(node("p", `Receipt ID: ${review.receipt_id}`, "meta"));
  if (checkpoint?.reason) details.append(node("p", `Worker checkpoint: ${checkpoint.reason}`, "meta"));
  if (project.dispatch) {
    const dispatch = project.dispatch;
    details.append(node("p", [dispatch.task, dispatch.state.replaceAll("_", " "), dispatch.reason]
      .filter(Boolean).join(" · "), "meta"));
    if (state?.mode === "running") {
      const action = dispatchActions[dispatch.state];
      if (action) details.append(node("p", action, "meta"));
      if (Number.isFinite(dispatch.retry_at)) {
        details.append(node("p", `Next retry ${date(dispatch.retry_at * 1000)}`, "meta"));
      }
    }
    if (dispatch.history_pending) details.append(node("p", "Recent activity is saved locally and awaiting database sync.", "meta"));
  }
  if (state?.dispatch_activity?.length) {
    const list = node("ul");
    for (const event of state.dispatch_activity) {
      list.append(node("li", [
        date(event.recorded_at), event.task_id, event.state.replaceAll("_", " "), event.reason
      ].filter(Boolean).join(" · "), "meta"));
    }
    details.append(node("h3", "Worker and scheduler activity"), list);
  }
  if (checkpoint?.publication_retry?.reason) {
    const retry = checkpoint.publication_retry;
    details.append(node("p", `${retry.reason}${retry.retry_at ? ` · Next retry ${date(retry.retry_at * 1000)}` : " · Retries exhausted"}`, "meta"));
  }
  if (checkpoint?.started_at) details.append(node("p", `Worker started ${date(checkpoint.started_at)}`, "meta"));
  if (Number.isFinite(checkpoint?.last_progress)) {
    details.append(node("p", `Last worker progress ${date(checkpoint.last_progress * 1000)}`, "meta"));
  }
  if (project.saved_edits?.length) {
    const saved = node("div", null, "controls");
    for (const draft of project.saved_edits) {
      const button = node("button", `Download saved edits for ${draft.task}`);
      button.type = "button";
      button.addEventListener("click", async () => {
        try {
          const response = await request("/api/saved-edits", {project:project.id, task:draft.task});
          const url = URL.createObjectURL(await response.blob());
          const link = node("a");
          link.href = url;
          link.download = `autodev-${draft.task}-saved-edits.zip`;
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) {
          controlStatus.textContent = error.message;
        }
      });
      saved.append(button);
    }
    details.append(node("h3", "Saved local edits"), saved);
  }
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

function showRecoveryAction(issue, project) {
  const labels = {
    retry_review: "Retry review", retry_handover: "Retry handover", restore_checkout: "Restore checkout",
    check_connection: "Check connection", backup_chats: "Backup chats", resources: "Resources"
  };
  recoveryAction.replaceChildren();
  recoveryAction.hidden = !labels[issue?.action];
  if (recoveryAction.hidden) return;
  const action = node("button", labels[issue.action]);
  action.type = "button";
  recoveryAction.append(action);
  action.addEventListener("click", async () => {
    const payload = {project: project?.id ?? null};
    const endpoints = {
      retry_review: "/api/review/retry", retry_handover: "/api/handover/retry",
      restore_checkout: "/api/restore-checkout"
    };
    action.disabled = true;
    try {
      if (endpoints[issue.action]) {
        if (issue.action === "retry_review") payload.request_id = project.supervisor.review.request_id;
        await request(endpoints[issue.action], payload);
        controlStatus.textContent = issue.action === "restore_checkout" ? "Checkout restored." : "Retry requested.";
        recoveryDialog.close();
        await refresh();
        return;
      }
      recoveryDialog.close();
      if (issue.action === "backup_chats") openBackupChats(project);
      if (issue.action === "resources") document.querySelector("#resource-settings").click();
      if (issue.action === "check_connection") await setupCheck(payload.project);
    } catch (error) {
      recoveryFeedback.textContent = error.message;
    } finally {
      action.disabled = false;
    }
  });
}

async function openRecovery(issue = null, project = null) {
  openDiagnostic = null;
  const context = {};
  recoveryDialog.diagnosticContext = context;
  document.querySelector("#recovery-title").textContent = issue?.title ?? "AutoDev help";
  document.querySelector("#recovery-advice").textContent = issue?.advice ?? "Prepare a diagnostic report for support.";
  showRecoveryAction(issue, project);
  recoveryReport.value = "";
  recoveryFeedback.textContent = "Preparing the report…";
  copyDiagnostics.disabled = saveDiagnostics.disabled = sendSupport.disabled = true;
  supportForm.reset();
  recoveryDialog.showModal();
  try {
    const response = await request("/api/diagnostics", {project:project?.id ?? null});
    const diagnostic = await response.json();
    if (recoveryDialog.diagnosticContext !== context) return;
    openDiagnostic = diagnostic;
    recoveryReport.value = diagnostic.report;
    recoveryFeedback.textContent = "";
    copyDiagnostics.disabled = saveDiagnostics.disabled = sendSupport.disabled = false;
  } catch {
    if (recoveryDialog.diagnosticContext !== context) return;
    recoveryFeedback.textContent = "The report is unavailable. Reopen AutoDev from the Start menu and try again.";
  }
}

document.querySelector("#get-help").addEventListener("click", () => openRecovery(latestServiceIssue));
document.querySelector("#close-recovery").addEventListener("click", () => recoveryDialog.close());
copyDiagnostics.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(recoveryReport.value);
    recoveryFeedback.textContent = "Report copied.";
  } catch {
    recoveryReport.select();
    recoveryFeedback.textContent = "Select Save report if clipboard access is unavailable.";
  }
});
saveDiagnostics.addEventListener("click", () => {
  const url = URL.createObjectURL(new Blob([recoveryReport.value], {type: "application/json"}));
  const link = node("a");
  link.href = url;
  link.download = "autodev-diagnostic-report.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
supportForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (!openDiagnostic || sendSupport.disabled) return;
  const diagnostic = openDiagnostic;
  sendSupport.disabled = true;
  recoveryFeedback.textContent = "Checking the open ChatGPT chat…";
  try {
    const response = await request("/api/support/send", {
      ...diagnostic, conversation_url: supportForm.elements.conversation_url.value
    });
    const {delivery} = await response.json();
    if (openDiagnostic !== diagnostic) return;
    if (delivery === "submitted") {
      recoveryFeedback.textContent = "Report sent. Check your support chat for a reply.";
    } else if (delivery === "blocked") {
      recoveryFeedback.textContent = "Open the exact support chat in ChatGPT Classic, then try again.";
      sendSupport.disabled = false;
    } else {
      recoveryFeedback.textContent = "Delivery is uncertain. Check the support chat before sending another report.";
    }
  } catch (error) {
    if (openDiagnostic !== diagnostic) return;
    recoveryFeedback.textContent = error.message;
    sendSupport.disabled = false;
  }
});

async function refresh() {
  if (refreshPending) return;
  refreshPending = true;
  try {
    const response = await fetch("/api/status", {cache:"no-store"});
    if (!response.ok) throw new Error("Status unavailable");
    const state = await response.json();
    phoneAlerts = state.phone_alerts;
    latestServiceIssue = state.recovery;
    const serviceRecovery = document.querySelector("#service-recovery");
    serviceRecovery.hidden = !latestServiceIssue;
    serviceRecovery.replaceChildren(node("p", latestServiceIssue?.title));
    resourcePolicy = state.resources;
    const runtime = state.runtime;
    const health = Object.entries(state.health ?? {})
      .filter(([, signal]) => signal.stale || signal.errors)
      .map(([name, signal]) => `${name.replaceAll("_", " ")} ${signal.stale ? "heartbeat stale" : "reported an error"}`);
    const service = state.service
      ? [state.service.state.replaceAll("_", " "), state.service.reason] : [];
    const badge = [runtime?.release, runtime?.commit, runtime?.outdated ? "Installed release differs from running release" : null,
      ...service, ...health].filter(Boolean).join(" · ");
    const serviceStatus = document.querySelector("#service-status");
    serviceStatus.textContent = badge;
    serviceStatus.title = runtime ? [runtime.executable, runtime.module, `PID ${runtime.pid}`].join("\n") : "";
    const installation = document.querySelector("#installation-verification");
    installationChatButton.hidden = !state.installation_chat_needed;
    const checks = state.installation_verification?.checks;
    installation.hidden = !checks;
    if (checks) {
      const list = node("ul", null, "meta");
      const labels = {opencode: "OpenCode", chatgpt: "ChatGPT review", telegram: "Telegram", ollama: "Ollama"};
      const results = {pending: "Pending", running: "Checking", passed: "Passed",
        failed: "Failed", unavailable: "Unavailable"};
      for (const [key, check] of Object.entries(checks)) {
        list.append(node("li", [labels[key], results[check.state], check.detail].filter(Boolean).join(" · ")));
      }
      installation.replaceChildren(node("h2", "Installation checks"), list);
    }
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
    const notices = state.projects.map(handoverNotice).filter(Boolean);
    if (handoverNoticeDialog.open && !notices.some(notice => notice.key === handoverNoticeDialog.dataset.key)) {
      handoverNoticeDialog.close();
    }
    const newNotice = notices.find(notice => !shownHandoverNotices.has(notice.key));
    if (newNotice && !document.querySelector("dialog[open]")) showHandoverNotice(newNotice);
    const ready = state.projects.find(project => newProjectSetups.has(project.id)
      && project.chat_plan === "draft" && project.supervisor?.briefing && !project.plan.length);
    if (ready && !document.querySelector("dialog[open]")) {
      newProjectSetups.delete(ready.id);
      openPlanPreview(ready, true);
    }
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
