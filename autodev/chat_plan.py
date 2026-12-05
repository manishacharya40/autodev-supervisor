"""Request a draft from the linked supervisor without starting the project."""

from datetime import UTC, datetime, timedelta
import json
import re
import subprocess
from uuid import uuid4

from .github import IssueReceiptReader, _json
from .model_failover import atomic_write_json, read_json
from .routing import Delivery
from .supervisor_briefing import WORKFLOW

FENCE = re.compile(r"(?:^|\n)```autodev-plan\r?\n(.*?)\r?\n```[ \t]*$", re.DOTALL)
WAITING = {"sending", "submitted", "uncertain"}
PLAN_FIELDS = {"plan", "code_policy"}


def request_file(root, project_id):
    return root / "chat-plans" / f"{project_id}.json"


def setup_prompt(project, reader=None, request_id=None):
    setup = (
        f"AutoDev setup for project {project['id']}. The owner has linked this chat as supervisor. "
        "The project is on hold. Do not dispatch tasks, change files, or start any previous controller. "
        "After the owner approves the plan in AutoDev, AutoDev starts OpenCode and sends you review requests. "
        "Wait for those requests.\n\n"
        + WORKFLOW
    )
    if reader is None:
        return setup + "Acknowledge this setup in the chat and wait for AutoDev to send a task review."
    missing = json.dumps({"request_id": request_id, "status": "unavailable"})
    example = json.dumps({
        "request_id": request_id, "status": "draft",
        "plan": [{"task_id": "TASK-1", "objective": "Replace with the real remaining task",
                  "acceptance_criteria": ["Replace with the real acceptance criteria"]}],
    }, indent=2)
    return setup + (
        "Look for the existing project plan and progress in this conversation and in any project or chat files "
        "you can open. If you find a plan, extract the remaining tasks only. Preserve completed work and "
        "the owner's constraints. Include test commands and file changes only if you can substantiate them. "
        "If you find requirements but no task plan, draft a plan from those requirements for the owner to review. "
        "If you lack enough information, ask for the missing requirements in this chat in plain language. "
        "Never ask the owner to export, download, or paste JSON.\n\n"
        f"Send the result directly to the private review issue https://github.com/{reader.repository}/issues/{reader.issue}. "
        "Post exactly one comment ending with a fenced autodev-plan JSON block. "
        "Use the exact request_id. The following is a format example. Replace placeholder content.\n"
        f"```autodev-plan\n{example}\n```\n"
        "Use on_pass to link each task to its next task ID in the list. Omit it for the final task. "
        "For a code task, include publish_paths as an array of exact repository-relative file paths and add "
        "top-level code_policy with paths (the union of these paths) and checks (commands as arrays of arguments). "
        "Omit code_policy for a read-only plan. Do not include credentials, private chat transcripts, or raw files. "
        f"If there is insufficient information, use this JSON in the same fence: {missing}. "
        "If the owner supplies missing requirements later, edit the same comment to replace unavailable with the draft. "
        "If you cannot post the comment, explain the reason in the chat. Do not launch work."
    )


def send_request(path, project, gh, desktop, *, checked_unsent=False):
    saved = read_json(path, {})
    state = saved.get("state")
    if state in {"draft", "briefed", "submitted"} or (state in {"sending", "uncertain"} and not checked_unsent):
        return
    reader = IssueReceiptReader(**project["receipts"])
    request_id = "plan-" + uuid4().hex
    private_issue = False
    if not project.get("approved_readonly_plan"):
        try:
            repository = gh.get(f"repos/{reader.repository.lower()}")
            private_issue = repository.get("visibility") == "private" and repository.get("private") is True
        except (OSError, RuntimeError, ValueError, AttributeError):
            atomic_write_json(path, {"state": "github_unavailable"})
            return
    if private_issue:
        prompt = setup_prompt(project, reader, request_id)
    else:
        prompt = setup_prompt(project)
    record = {"state": "sending", "request_id": request_id, "source": reader.source,
              "since": (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "expects_plan": private_issue}
    atomic_write_json(path, record)
    try:
        delivery = desktop.send_text(project["conversation_url"], prompt, require_active=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        delivery = Delivery.UNCERTAIN
    state = delivery.value
    if not private_issue and delivery == Delivery.SUBMITTED:
        state = "briefed" if project.get("approved_readonly_plan") else "private_issue_needed"
    atomic_write_json(path, {**record, "state": state})


def find_response(gh, reader, record):
    endpoint = f"repos/{reader.repository.lower()}/issues/{reader.issue}/comments"
    found = []
    for page in range(1, 11):
        comments = gh.get(f"{endpoint}?per_page=100&page={page}&since={record['since']}")
        if not isinstance(comments, list):
            raise RuntimeError("Unexpected plan comment listing")
        for comment in comments:
            body = comment.get("body") or ""
            if record["request_id"] not in body or not reader._matches_source(comment):
                continue
            match = FENCE.search(body.strip())
            if match is None or body.count("```autodev-plan") != 1 or len(match[1]) > 50_000:
                raise ValueError("The supervisor returned an invalid plan block")
            payload = _json(match[1])
            if not isinstance(payload, dict) or payload.get("request_id") != record["request_id"]:
                raise ValueError("The plan response has a different request ID")
            found.append(payload)
        if len(comments) < 100:
            break
    else:
        raise RuntimeError("Plan response lookup exceeds the page limit")
    if len(found) > 1:
        raise ValueError("Multiple responses matched the plan request")
    if not found:
        return None
    payload = found[0]
    status = payload.pop("status", None)
    del payload["request_id"]
    if status == "unavailable" and not payload:
        return {"state": "unavailable"}
    if status != "draft" or "plan" not in payload or set(payload) - PLAN_FIELDS:
        raise ValueError("Expected a plan with tasks and optional code permissions")
    return {"state": "draft", "payload": payload}
