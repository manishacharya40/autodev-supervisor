"""Explain recovery states and build a support report from allowlisted fields."""

from datetime import UTC, datetime

GUIDES = {
    "code_preflight": (
        "The code task is waiting for a preflight check",
        "Open Details for the blocked check. AutoDev checks again before starting the worker.",
        None,
    ),
    "checkout_missing": (
        "The project folder is missing",
        "AutoDev cannot open the project's local checkout. Restore the published branch from GitHub.",
        "restore_checkout",
    ),
    "open_backup": (
        "Open the backup chat",
        "Open the backup chat named on the project card in ChatGPT Classic. AutoDev will continue once it verifies the chat.",
        None,
    ),
    "handover_blocked": (
        "The handover could not be sent",
        "Open the replacement chat in ChatGPT Classic, then retry the handover.",
        "retry_handover",
    ),
    "handover_receipt": (
        "Waiting for the handover acknowledgment",
        "Check the replacement chat for a GitHub approval prompt. AutoDev will switch once it has the acknowledgment.",
        None,
    ),
    "backups_exhausted": (
        "A new backup chat is needed",
        "Create a chat in the same ChatGPT Project and save it under Backup chats.",
        "backup_chats",
    ),
    "review_blocked": (
        "The review could not be sent",
        "Open the linked chat in ChatGPT Classic, then retry the saved review.",
        "retry_review",
    ),
    "review_receipt": (
        "Waiting for the review receipt",
        "Check the linked ChatGPT Classic chat for a GitHub approval prompt. AutoDev is still checking for the original receipt.",
        None,
    ),
    "low_free_storage": (
        "The computer is low on disk space",
        "Free disk space on the computer. AutoDev checks again automatically.",
        None,
    ),
    "low_free_memory": (
        "The computer is low on memory",
        "Close applications you are not using. AutoDev checks again automatically.",
        None,
    ),
    "free_memory_could_not_be_verified": (
        "AutoDev could not check available memory",
        "Check the memory setting before starting more work.",
        "resources",
    ),
    "publication_blocked": (
        "The evidence could not be published",
        "Check the GitHub connection and the project's Details for the publication error.",
        "check_connection",
    ),
    "worker_launch_failed": (
        "OpenCode could not start",
        "Check that OpenCode is installed and that this project points to its executable.",
        "check_connection",
    ),
    "worker_crash": (
        "OpenCode stopped during the task",
        "Check the project’s Details for its last saved state before starting the task again.",
        None,
    ),
    "plan_needs_decision": (
        "The task needs a decision",
        "Check the last review in the project's Details. AutoDev needs a suitable, approved next step.",
        None,
    ),
    "scheduler_blocked": (
        "AutoDev stopped scheduling work",
        "Check the project's Details for the last recorded step. You can prepare a diagnostic report for support.",
        None,
    ),
    "service_blocked": (
        "The AutoDev supervisor stopped",
        "Close and reopen AutoDev from the Start menu. If startup fails after an update, choose Roll back version.",
        None,
    ),
    "service_connection": (
        "AutoDev is having trouble checking GitHub",
        "Check whether GitHub is reachable and GitHub CLI is still signed in.",
        "check_connection",
    ),
    "status_unavailable": (
        "AutoDev cannot read its current state",
        "Reopen AutoDev from the Start menu. Share a diagnostic report if the problem continues.",
        None,
    ),
}

DECISION_STATES = {"review_withheld", "no_scoped_correction", "no_approved_correction", "correction_limit_exhausted"}
WORKER_STATES = {"starting", "running", "switching_models", "provider_wait", "succeeded", "failed",
                 "interrupted", "blocked", "crashed", "evidence_missing"}
REVIEW_STATES = {"queued", "sending", "submitted", "blocked", "uncertain", "reviewed"}
SERVICE_STATES = {"running", "verifying_installation", "setup_required", "blocked", "retry_wait"}
PLAN_STATES = DECISION_STATES | WORKER_STATES | {
    "paused", "stopped", "low_free_storage", "low_free_memory", "free_memory_could_not_be_verified",
    "dispatching", "publication_wait", "worker_recovery_wait", "review_queued", "review_pending",
    "worker_capacity_wait", "database_retry", "scheduler_retry", "supervisor_handover", "plan_complete",
    "code_preflight_blocked",
}


def guide(code: str) -> dict:
    title, advice, action = GUIDES[code]
    return {"code": code, "title": title, "advice": advice, "action": action}


def _overdue(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return (datetime.now(UTC) - datetime.fromisoformat(value)).total_seconds() >= 120
    except (TypeError, ValueError):
        return False


def project_issue(project: dict) -> dict | None:
    supervisor = project.get("supervisor") or {}
    if supervisor.get("mode") != "running":
        return None
    if project.get("checkout_missing"):
        return guide("checkout_missing")
    handover = supervisor.get("handover") or {}
    delivery = handover.get("delivery")
    if handover and handover.get("activated_at") is None:
        if delivery == "blocked":
            return guide("handover_blocked")
        if delivery == "ready" and handover.get("open_chat"):
            return guide("open_backup")
        if delivery in {"submitted", "uncertain"} and _overdue(handover.get("delivery_at")):
            return guide("handover_receipt")
        return None
    pool = supervisor.get("backup_chats") or {}
    if pool.get("full") and not pool.get("available"):
        return guide("backups_exhausted")
    review = supervisor.get("review") or {}
    if review.get("state") == "blocked" and review.get("send_attempts", 0) >= 4:
        return guide("review_blocked")
    if review.get("state") in {"submitted", "uncertain"} and _overdue(review.get("updated_at")):
        return guide("review_receipt")
    dispatch = project.get("dispatch") or {}
    state = dispatch.get("state")
    if state == "code_preflight_blocked":
        return guide("code_preflight")
    if state in {"low_free_storage", "low_free_memory", "free_memory_could_not_be_verified"}:
        return guide(state)
    if state in DECISION_STATES:
        return guide("plan_needs_decision")
    worker = project.get("worker") or {}
    if not dispatch.get("task") or worker.get("task") == dispatch["task"]:
        retry = worker.get("publication_retry")
        phase = worker.get("publication_phase") or {}
        if (retry is not None and retry.get("retry_at") is None) or (
                retry is None and phase.get("state") == "blocked"):
            return guide("publication_blocked")
        if worker.get("reason") == "worker_launch_failed":
            return guide("worker_launch_failed")
        if worker.get("status") == "crashed" or worker.get("reason") == "prior_worker_exit_unconfirmed":
            return guide("worker_crash")
    if state == "blocked":
        return guide("scheduler_blocked")
    return None


def service_issue(snapshot: dict) -> dict | None:
    if snapshot.get("state_unavailable"):
        return guide("status_unavailable")
    service = snapshot.get("service") or {}
    if service.get("state") == "blocked" and not service.get("retryable"):
        return guide("service_blocked")
    receipts = snapshot.get("health", {}).get("receipt_worker", {})
    if service.get("state") == "running" and _overdue(receipts.get("errors_since")):
        return guide("service_connection")
    return None


def diagnostic_report(snapshot: dict, project: dict | None) -> dict:
    """Use known status values only. Never copy paths, URLs, logs, prompts or error text."""
    runtime = snapshot.get("runtime") or {}
    release = runtime.get("release")
    revision = runtime.get("commit")
    if (not isinstance(release, str) or not release.isascii() or len(release) > 64
            or not release.replace("-", "").replace(".", "").isalnum()):
        release = "development build"
    if not isinstance(revision, str) or len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        revision = "unknown"
    service = (snapshot.get("service") or {}).get("state")
    report = {"release": release, "source_commit": revision,
              "service": _known(service, SERVICE_STATES)}
    if project is None:
        issue = service_issue(snapshot)
    else:
        issue = project_issue(project)
        review = ((project.get("supervisor") or {}).get("review") or {}).get("state")
        worker = (project.get("worker") or {}).get("status")
        scheduler = (project.get("dispatch") or {}).get("state")
        report.update(review=_known(review, REVIEW_STATES),
                      worker=_known(worker, WORKER_STATES), scheduler=_known(scheduler, PLAN_STATES))
    report["issue"] = issue["code"] if issue else "unknown"
    return report


def _known(value, allowed):
    return value if isinstance(value, str) and value in allowed else "unknown"
