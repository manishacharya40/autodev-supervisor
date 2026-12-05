"""Serve the AutoDev status board from local runtime state."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import secrets
import shutil
import subprocess
import sys
import zipfile

from . import chat_plan, first_run, phone_alerts, recovery
from .canvas import conversation_status
from .code_preflight import inspect as inspect_code_task
from .desktop import WindowsDesktop
from .github import GitHubReader, IssueReceiptReader, _repository, _safe_path
from .handover import HandoverService
from .model_failover import atomic_write_json, moment, read_json
from .opencode_models import OpenCodeModels, model_preferences, model_preferences_file, validate_ranking
from .portable import MAX_ARCHIVE, export_projects, import_projects, restore_checkout
from .project_templates import ProjectTemplates, project_model_defaults
from .repository_setup import (
    checkout_branch, desktop_checkout, find_checkout, prepare_checkout, prepare_receipt_issue, verified_receipt_identity,
)
from .resources import resource_policy
from .run_report import build_report
from .routing import (
    CONTROL_TRANSITIONS, ProjectMode, ReviewRouter, TASK, chatgpt_project_identity, conversation_identity,
    desktop_lock,
)
from .sandbox_review import find_opencode
from .standing import StandingPlan, plan_preview
from .supervisor_briefing import startup_prompt
from .worker import PROGRESS_FILE, SAVED_EDITS, SAVED_EDITS_LIMIT

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


def _latest_worker(root: Path, project_id: str) -> dict | None:
    checkpoints = []
    for path in (root / "workers" / project_id).glob("*/checkpoint.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            identity = data["identity"]
            if identity["project"] != project_id or identity["task"] != path.parent.name:
                continue
            updated = datetime.fromisoformat(data["updated_at"].replace("Z", "+00:00"))
            if updated.tzinfo is None:
                continue
            checkpoints.append((updated, path.parent.name, data))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    if not checkpoints:
        return None
    updated, task, data = max(checkpoints, key=lambda entry: entry[:2])
    heartbeat_stale = data.get("status") in {"starting", "running"} and (datetime.now(UTC) - updated).total_seconds() > 20
    progress = read_json(root / "workers" / project_id / task / PROGRESS_FILE, {})
    pid = (data.get("worker_process") or {}).get("pid")
    last_progress = (moment(progress.get("observed_at")) if isinstance(progress, dict) and pid
                     and progress.get("pid") == pid else None)
    progress_stalled = (data.get("status") == "running" and not heartbeat_stale and last_progress is not None
                        and datetime.now(UTC).timestamp() - last_progress >= 120)
    retry_path = root / "workers" / project_id / task / "publication_retry.json"
    try:
        publication_retry = json.loads(retry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        publication_retry = None
    try:
        publication_phase = json.loads(retry_path.with_name("publication_phase.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        publication_phase = None
    return {"task": task, "status": data.get("status"), "model": data.get("model"),
            "reason": data.get("reason"), "retry_at": data.get("retry_at"), "updated_at": updated.isoformat(),
            "started_at": data.get("started_at"), "worker_seconds": data.get("worker_seconds"),
            "model_failures": data.get("model_failures", []), "heartbeat_stale": heartbeat_stale,
            "last_progress": last_progress, "progress_stalled": progress_stalled,
            "publication_retry": publication_retry, "publication_phase": publication_phase}


def _saved_edits(root: Path, project_id: str) -> list[dict]:
    saved = []
    for path in (root / "workers" / project_id).glob(f"*/{SAVED_EDITS}"):
        try:
            if (TASK.fullmatch(path.parent.name) and path.resolve() == path
                    and path.is_file() and path.stat().st_size <= SAVED_EDITS_LIMIT + 1024 * 1024):
                saved.append({"task": path.parent.name, "saved_at": path.stat().st_mtime})
        except (OSError, RuntimeError):
            continue
    return sorted(saved, key=lambda row: (row["saved_at"], row["task"]), reverse=True)[:10]


def _read_reviews(database: Path, *, manual_backups: bool = True) -> dict:
    if not database.is_file():
        return {}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        has_dispatch = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_events'"
        ).fetchone() is not None
        has_chat_pools = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='backup_chat_pools'"
        ).fetchone() is not None
        has_delivery_time = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handover_delivery_times'"
        ).fetchone() is not None
        has_briefings = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='supervisor_briefings'"
        ).fetchone() is not None
        result = {}
        for project in db.execute("SELECT project_id,repository,conversation_url,generation,paused FROM projects"):
            key = project["project_id"]
            latest = db.execute("""
                SELECT task_id,state,verdict,evidence_commit,receipt_id,request_id,send_attempts,send_after,
                    (SELECT recorded_at FROM events e WHERE e.request_id=reviews.request_id
                     ORDER BY sequence DESC LIMIT 1) AS updated_at
                FROM reviews
                WHERE project_id=?
                ORDER BY (state != 'reviewed') DESC,
                    CASE WHEN state != 'reviewed' THEN sequence ELSE -sequence END LIMIT 1
            """, (key,)).fetchone()
            totals = db.execute("""
                SELECT COUNT(CASE WHEN state='reviewed' THEN 1 END) AS reviewed,
                       COUNT(CASE WHEN state!='reviewed' THEN 1 END) AS pending
                FROM reviews WHERE project_id=?
            """, (key,)).fetchone()
            activity = [dict(row) for row in db.execute("""
                SELECT r.task_id,e.state,e.recorded_at FROM events e JOIN reviews r USING(request_id)
                WHERE r.project_id=? ORDER BY e.sequence DESC LIMIT 30
            """, (key,))]
            handover = db.execute("""
                SELECT generation,activated_at,conversation_url,COALESCE(d.state,'ready') AS delivery
                FROM handovers LEFT JOIN handover_deliveries d USING(project_id,generation)
                WHERE project_id=? ORDER BY generation DESC LIMIT 1
            """, (key,)).fetchone()
            history = [dict(row) for row in db.execute("""
                SELECT task_id,state,verdict,evidence_commit,receipt_id,generation FROM reviews
                WHERE project_id=? ORDER BY sequence DESC LIMIT 50
            """, (key,))]
            dispatch_activity = [dict(row) for row in db.execute("""
                SELECT task_id,state,reason,retry_at,recorded_at FROM dispatch_events
                WHERE project_id=? ORDER BY recorded_at DESC, sequence DESC LIMIT 30
            """, (key,))] if has_dispatch else []
            handover_status = dict(handover) if handover else None
            if handover_status:
                destination = handover_status.pop("conversation_url")
                if has_delivery_time and not handover_status["activated_at"]:
                    time_row = db.execute("""
                        SELECT updated_at FROM handover_delivery_times WHERE project_id=? AND generation=?
                    """, (key, handover_status["generation"])).fetchone()
                    handover_status["delivery_at"] = time_row[0] if time_row else None
                if has_chat_pools and manual_backups and not handover_status["activated_at"]:
                    handover_status["open_chat"] = ReviewRouter.read_backup_chat_name(db, key, destination) or None
            result[key] = {
                "repository": project["repository"], "conversation_url": project["conversation_url"],
                "generation": project["generation"], "mode": ProjectMode(project["paused"]).name.lower(),
                "review": dict(latest) if latest else None,
                "reviewed": totals["reviewed"], "pending": totals["pending"],
                "handover": handover_status, "activity": activity, "history": history,
                "dispatch_activity": dispatch_activity,
                "backup_chats": ReviewRouter.chat_pool(db, key, project["generation"]) if has_chat_pools else None,
            }
            if has_briefings:
                briefing = db.execute(
                    "SELECT state,updated_at FROM supervisor_briefings WHERE project_id=?", (key,)
                ).fetchone()
                if briefing:
                    result[key]["briefing"] = dict(briefing)
        return result


def snapshot(config: Path, *, include_canvas: bool = True, phone_settings_data: Path | None = None) -> dict:
    config = config.resolve()
    settings = json.loads(config.read_text(encoding="utf-8-sig"))
    root = (config.parent / settings["state"]).resolve()
    reviews = _read_reviews(root / "reviews.sqlite3",
                            manual_backups=not (settings.get("review_browser") or os.environ.get("AUTODEV_REVIEW_BROWSER")))
    rows = []
    seen = set()
    for project in settings["projects"]:
        key = project["id"]
        if not TASK.fullmatch(key) or key in seen:
            raise ValueError("Invalid or repeated project ID")
        seen.add(key)
        actual = reviews.get(key)
        conversation = actual["conversation_url"] if actual else project["conversation_url"]
        chat_project, _ = conversation_identity(conversation)
        canvas = None
        try:
            dispatch = json.loads((root / "dispatch" / f"{key}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            dispatch = None
        checkout_folder = config.parent / project["checkout"] if project.get("checkout") else None
        if include_canvas and project.get("canvas"):
            try:
                canvas = conversation_status(project["canvas"])
            except (ValueError, KeyError, TypeError):
                canvas = {"available": False, "reason": "Canvas binding needs correction"}
        rows.append({
            "id": key, "name": project["name"],
            "repository": actual["repository"] if actual else project["repository"],
            "branch": project["branch"], "conversation_url": conversation,
            "registered": actual is not None,
            "template_available": bool(project.get("opencode")),
            "brief_before_start": project.get("brief_before_start") is True,
            "chatgpt_project_url": f"https://chatgpt.com{chat_project}/project" if chat_project else None,
            "supervisor": actual,
            "dispatch": dispatch,
            "worker": _latest_worker(root, key), "canvas": canvas,
            "saved_edits": _saved_edits(root, key),
            "chat_plan": read_json(chat_plan.request_file(root, key), {}).get("state"),
            "plan": [entry["task_id"] for entry in project.get("approved_readonly_plan", [])],
            "evidence_root": project.get("evidence_root", "exchange"),
            "checkout_folder": str(checkout_folder) if checkout_folder is not None else None,
            "checkout_missing": checkout_folder is not None and not checkout_folder.exists(),
            "receipt_issue": (f"https://github.com/{project['receipts']['repository']}/issues/{project['receipts']['issue']}"
                              if "receipts" in project else None),
        })
        rows[-1]["recovery"] = recovery.project_issue(rows[-1])
    try:
        service = json.loads((config.parent / "service.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        service = None
    now = datetime.now(UTC)
    health = {}
    for name, path, timeout in (
        ("controller", config.parent / "controller-heartbeat.json", 12),
        ("chatgpt_relay", root / "relay-heartbeat.json", 45),
        ("receipt_worker", root / "receipt-heartbeat.json", 90),
    ):
        try:
            record = json.loads(path.read_bytes())
            age = (now - datetime.fromisoformat(record["observed_at"])).total_seconds()
            health[name] = {**record, "stale": age > timeout}
        except (OSError, ValueError, KeyError):
            continue
    runtime = None
    try:
        runtime = json.loads((config.parent / "runtime-identity.json").read_bytes())
        module = Path(runtime["module"])
        version = module.parents[1]
        if version.parent.name == "versions":
            pointer = version.parent.parent / "current.txt"
            runtime["installed_release"] = pointer.read_text(encoding="ascii").strip()
            runtime["outdated"] = runtime["installed_release"] != runtime["release"]
    except (OSError, ValueError, KeyError):
        pass
    return {"observed_at": now.isoformat(), "projects": rows, "service": service,
            "recovery": recovery.service_issue({"service": service, "health": health}),
            "runtime": runtime, "health": health,
            "phone_alerts": phone_alerts.status(config.parent, settings_data=phone_settings_data),
            "installation_verification": first_run.status(config.parent),
            "resources": resource_policy(settings.get("resources", {}))}


def dependency_check(settings: dict, selected: str | None) -> dict:
    gh = shutil.which("gh")
    git = shutil.which("git")
    github_auth = False
    if gh:
        try:
            github_auth = subprocess.run([gh, "auth", "status", "--hostname", "github.com"],
                                         stdin=subprocess.DEVNULL, capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
    result = {"python": ".".join(map(str, sys.version_info[:3])), "git": bool(git),
              "github_cli": bool(gh), "github_signed_in": github_auth}
    if selected is not None:
        project = next((row for row in settings["projects"] if row["id"] == selected), None)
        if project is None:
            raise ValueError("Project is not configured.")
        result["opencode"] = Path(project["opencode"]["settings"]["opencode_executable"]).is_file()
        try:
            repository = GitHubReader().get(f"repos/{_repository(project['repository'])}") if github_auth else None
            result["repository_readable"] = bool(repository)
        except (OSError, KeyError, RuntimeError, subprocess.SubprocessError):
            result["repository_readable"] = False
        try:
            result["chat_verified"] = WindowsDesktop(lambda _: "").inspect(project["conversation_url"]).value == "submitted"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            result["chat_verified"] = False
    return result


def apply_plan_settings(project: dict, body: dict) -> None:
    if "plan" in body:
        dynamic = body.get("allow_dynamic_readonly_corrections") is True
        code_corrections = body.get("allow_dynamic_code_corrections") is True
        StandingPlan(body["plan"], dynamic_corrections=dynamic, code_corrections=code_corrections)
        project.update(approved_readonly_plan=body["plan"], publish_readonly=True)
        if dynamic:
            project["allow_dynamic_readonly_corrections"] = True
        if code_corrections:
            project["allow_dynamic_code_corrections"] = True
    if body.get("publish_worker_answer") is True:
        project["publish_worker_answer"] = True
    if "code_policy" in body:
        policy = body["code_policy"]
        if not isinstance(policy, dict) or set(policy) != {"paths", "checks"}:
            raise ValueError("Code publication policy requires paths and checks arrays.")
        paths, checks = policy["paths"], policy["checks"]
        if not isinstance(paths, list) or not paths or any(
                not isinstance(path, str) or _safe_path(path) != path
                or ".git" in path.casefold().split("/") or path.split("/")[0] == "exchange"
                for path in paths):
            raise ValueError("Approve exact project file paths outside Git and the evidence folder.")
        if not isinstance(checks, list) or any(not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or not arg for arg in command) for command in checks):
            raise ValueError("Enter approved checks as arrays of command arguments.")
        project.update(publish_changes=True, approved_code_paths=paths, approved_checks=checks)
    if "memory" in body:
        if not isinstance(body["memory"], dict):
            raise ValueError("Project memory must be a JSON object.")
        project["project_memory"] = body["memory"]


def poll_chat_plans(config: Path, gh: GitHubReader) -> None:
    settings = json.loads(config.read_text(encoding="utf-8-sig"))
    root = (config.parent / settings["state"]).resolve()
    for project in settings["projects"]:
        key = project["id"]
        if not TASK.fullmatch(key) or project.get("approved_readonly_plan"):
            continue
        path = chat_plan.request_file(root, key)
        record = read_json(path, {})
        if record.get("state") not in chat_plan.WAITING | {"unavailable", "invalid"} or not record.get("expects_plan"):
            continue
        reader = IssueReceiptReader(**project["receipts"])
        router = ReviewRouter(root / "reviews.sqlite3")
        if reader.source != record.get("source") or not router.can_load_initial_plan(key):
            continue
        try:
            result = chat_plan.find_response(gh, reader, record)
            if result and result["state"] == "draft":
                draft = dict(project)
                payload = result["payload"]
                apply_plan_settings(draft, payload)
                paths = {path for task in payload["plan"] for path in task.get("publish_paths", [])}
                policy = payload.get("code_policy", {})
                if paths != set(policy.get("paths", [])) or (paths and not policy.get("checks")):
                    raise ValueError("Draft code tasks require exact paths and test commands")
        except (ValueError, TypeError, KeyError):
            result = {"state": "invalid"}
        except (OSError, RuntimeError):
            continue
        if not result or result["state"] == record["state"]:
            continue
        with desktop_lock(config.with_suffix(".setup.lock")):
            if read_json(path) == record and router.can_load_initial_plan(key):
                atomic_write_json(path, {**record, **result})


def complete_project_setup(router: ReviewRouter, project: dict, plan_record: dict, choice: str = "") -> str:
    # The authenticated draft proves the supervisor received the initial workflow.
    previously_briefed = (plan_record.get("state") == "draft"
                           and project.get("chat_plan_approval") == plan_record["request_id"])
    desktop = WindowsDesktop(lambda _: "")

    def brief(url):
        return desktop.send_text(url, startup_prompt(project, setup_delivered=plan_record.get("state") in {
            "submitted", "draft", "unavailable", "briefed", "private_issue_needed", "invalid",
        }), require_active=True)

    try:
        return router.start_with_briefing(project["id"], brief, confirmed=choice == "delivered",
                                          checked_unsent=choice == "absent",
                                          already_delivered=previously_briefed).value
    except OSError:
        # The next dashboard snapshot distinguishes an interrupted send from a busy desktop.
        return "pending"


def handler_for(config: Path, *, phone_settings_data: Path | None = None, verify_installation: bool = False):
    alerts_data = phone_settings_data or config.parent
    action_token = secrets.token_urlsafe(32)
    diagnostic_key = secrets.token_bytes(32)
    control_paths = {f"/api/control/{action}": action for action in CONTROL_TRANSITIONS}
    local_actions = {"/api/projects", "/api/handover", "/api/handover/retry", "/api/review/retry",
                     "/api/export", "/api/import", "/api/setup-check", "/api/restore-checkout", "/api/resources",
                     "/api/model-options", "/api/model-preferences", "/api/chatgpt-project", "/api/backup-chats",
                     "/api/phone-alerts", "/api/phone-alerts/disable", "/api/installation-chat",
                     "/api/diagnostics", "/api/support/send", "/api/supervisor/start", "/api/plan-preview", "/api/saved-edits",
                     "/api/project-templates", "/api/code-preflight", "/api/run-report", "/api/load-plan", "/api/chat-plan"}

    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            if self.path == "/api/status":
                try:
                    current = snapshot(config, phone_settings_data=alerts_data)
                    link_needed = (verify_installation and not current["installation_verification"]
                                   and not any(not p["brief_before_start"] for p in current["projects"])
                                   and not (config.parent / first_run.BINDING).exists())
                    payload = json.dumps({**current, "installation_chat_needed": link_needed,
                                          "control_token": action_token}).encode()
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                    self._send(503, "application/json", b'{"error":"Local project state is unavailable."}')
                    return
                self._send(200, "application/json", payload)
            elif self.path in ASSETS:
                name, mime = ASSETS[self.path]
                self._send(200, mime, (Path(__file__).parent / "ui" / name).read_bytes())
            else:
                self.send_error(404)

        def do_POST(self):
            authority = f"127.0.0.1:{self.server.server_port}"
            token = self.headers.get("X-AutoDev-Control", "")
            if (self.headers.get("Host") != authority
                    or self.headers.get("Origin") != f"http://{authority}"
                    or not secrets.compare_digest(token.encode("utf-8"), action_token.encode("ascii"))):
                self.send_error(403)
                return
            action = control_paths.get(self.path)
            if action is None and self.path not in local_actions:
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.path == "/api/import":
                    if not 1 <= length <= MAX_ARCHIVE or self.headers.get("Content-Type") != "application/zip":
                        raise ValueError("Choose an AutoDev ZIP archive within the size limit.")
                    import_projects(config, self.rfile.read(length))
                    self._send(200, "application/json", b'{"imported":true}')
                    return
                if self.path == "/api/export":
                    self._send(200, "application/zip", export_projects(config))
                    return
                limit = 32768 if self.path in {"/api/projects", "/api/model-preferences", "/api/backup-chats",
                                               "/api/phone-alerts", "/api/support/send", "/api/load-plan"} else 512
                if self.headers.get("Content-Type") != "application/json" or not 1 <= length <= limit:
                    raise ValueError("Invalid request")
                body = json.loads(self.rfile.read(length))
                if self.path == "/api/saved-edits":
                    if not isinstance(body, dict) or any(not isinstance(body.get(name), str) or not TASK.fullmatch(
                            body[name]) for name in ("project", "task")):
                        raise ValueError("Choose a saved draft from a registered project.")
                    settings = json.loads(config.read_bytes())
                    root = (config.parent / settings["state"]).resolve()
                    if not any(project["id"] == body["project"] for project in settings["projects"]):
                        raise ValueError("Project is not configured.")
                    target = root / "workers" / body["project"] / body["task"] / SAVED_EDITS
                    if target.resolve() != target or not target.is_file():
                        raise ValueError("Saved edits could not be found.")
                    with target.open("rb") as stream:
                        payload = stream.read(SAVED_EDITS_LIMIT + 1024 * 1024 + 1)
                    if len(payload) > SAVED_EDITS_LIMIT + 1024 * 1024:
                        raise ValueError("Saved edits exceed the download limit.")
                    self._send(200, "application/zip", payload)
                    return
                if self.path in local_actions:
                    result = self._local_action(body)
                    self._send(200, "application/json", json.dumps(result).encode())
                    return
                if type(body) is not dict or set(body) != {"project"}:
                    raise ValueError("Expected a project selector")
                selected = body["project"]
                if selected is not None and (type(selected) is not str or not TASK.fullmatch(selected)):
                    raise ValueError("Invalid project identifier")
                settings = json.loads(config.read_text(encoding="utf-8-sig"))
                root = (config.parent / settings["state"]).resolve()
                projects = snapshot(config, include_canvas=False)["projects"]
                scopes = [p["id"] for p in projects if p["registered"]
                          and (selected is None or p["id"] == selected)]
                if selected is not None and not scopes:
                    self._send(404, "application/json", b'{"error":"Project is not registered."}')
                    return
                if scopes:
                    ReviewRouter(root / "reviews.sqlite3").control(action, scopes)
            except subprocess.SubprocessError:
                self._send(409, "application/json", b'{"error":"Git checkout could not be restored. Check repository access and branch."}')
                return
            except (OSError, sqlite3.Error):
                self._send(409, "application/json", b'{"error":"Control is busy. Try again after the current submission."}')
                return
            except (ValueError, TypeError, KeyError, zipfile.BadZipFile) as exc:
                message = str(exc) if self.path in local_actions and isinstance(exc, ValueError) else "Project control request is invalid."
                self._send(400, "application/json", json.dumps({"error": message}).encode())
                return
            self._send(200, "application/json", json.dumps({"projects": scopes}).encode())

        def _local_action(self, body):
            if self.path == "/api/diagnostics":
                if not isinstance(body, dict):
                    raise ValueError("Choose a project for the diagnostic report.")
                selected = body.get("project")
                try:
                    current = snapshot(config, include_canvas=False, phone_settings_data=alerts_data)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                    current = {"state_unavailable": True, "projects": []}
                    selected = None
                project = next((p for p in current["projects"] if p["id"] == selected), None)
                if selected is not None and project is None:
                    raise ValueError("The selected project is unavailable.")
                report = json.dumps(recovery.diagnostic_report(current, project), indent=2, ensure_ascii=True)
                signature = hmac.digest(diagnostic_key, report.encode("ascii"), "sha256").hex()
                return {"report": report, "signature": signature}
            settings = json.loads(config.read_text(encoding="utf-8-sig"))
            root = (config.parent / settings["state"]).resolve()
            if self.path == "/api/project-templates":
                if not isinstance(body, dict):
                    raise ValueError("Choose a project template action.")
                templates = ProjectTemplates(config.parent)
                operation = body.get("operation")
                if operation == "list":
                    return {"templates": templates.list()}
                if operation == "load":
                    return templates.load(body["template"])
                if operation == "save":
                    source = next((row for row in settings["projects"] if row["id"] == body.get("project")), None)
                    if source is None or not source.get("opencode"):
                        raise ValueError("Choose a project with a configured worker to save as a template.")
                    return templates.save(body.get("name"), source, root)
                raise ValueError("Choose a project template action.")
            if self.path == "/api/support/send":
                if not isinstance(body, dict):
                    raise ValueError("Enter a support chat and prepare a diagnostic report.")
                url, report, signature = (body.get(field) for field in ("conversation_url", "report", "signature"))
                if (not isinstance(report, str) or not report.isascii() or not isinstance(signature, str)
                        or not signature.isascii()
                        or not hmac.compare_digest(hmac.digest(diagnostic_key, report.encode("ascii"), "sha256").hex(),
                                                   signature)):
                    raise ValueError("Prepare a fresh copy of the diagnostic report before sending.")
                if not isinstance(url, str):
                    raise ValueError("Enter the URL of a dedicated ChatGPT support chat.")
                url = url.strip()
                _, identifier = conversation_identity(url)
                if any(conversation_identity(project["conversation_url"])[1] == identifier
                       for project in settings["projects"]):
                    raise ValueError("Choose a support chat separate from your project supervisor.")
                binding = read_json(config.parent / first_run.BINDING)
                if binding and conversation_identity(binding["conversation_url"])[1] == identifier:
                    raise ValueError("Choose a separate support chat.")
                router = ReviewRouter(root / "reviews.sqlite3")
                with desktop_lock(router.lock_path):
                    router.require_unbound_chat(url)
                    delivery = WindowsDesktop(lambda _: "").send_text(
                        url, "Help me diagnose this AutoDev problem using the report below. "
                        "Ask before taking external actions.\n\n" + report, require_active=True)
                return {"delivery": delivery.value}
            if self.path == "/api/phone-alerts":
                phone_alerts.enable_and_test(alerts_data, body)
                return phone_alerts.status(config.parent, settings_data=alerts_data)
            if self.path == "/api/phone-alerts/disable":
                (alerts_data / phone_alerts.SETTINGS).unlink(missing_ok=True)
                return phone_alerts.status(config.parent, settings_data=alerts_data)
            if self.path == "/api/installation-chat":
                if not verify_installation:
                    raise ValueError("This build does not run installation checks.")
                with desktop_lock(config.with_suffix(".setup.lock")):
                    current = json.loads(config.read_bytes())
                    if any(not row.get("brief_before_start") for row in current["projects"]):
                        raise ValueError("Installation verification already uses your linked project chat.")
                    if body.get("use_open_chat") is True:
                        try:
                            url = WindowsDesktop.discover_open_chat()
                        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                            raise ValueError("Open the test conversation in ChatGPT Classic and click Use open chat again.") from exc
                    else:
                        url = body.get("conversation_url")
                        if not isinstance(url, str):
                            raise ValueError("Enter the ChatGPT conversation link.")
                        url = url.strip()
                    _, identifier = conversation_identity(url)
                    if any(conversation_identity(row["conversation_url"])[1] == identifier
                           for row in current["projects"]):
                        raise ValueError("Use a separate chat for the installation checks.")
                    first_run.link(config.parent, url)
                return {"linked": True}
            if self.path == "/api/chatgpt-project":
                try:
                    conversation = WindowsDesktop.discover_open_chat()
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    raise ValueError("Open a conversation inside the ChatGPT Project in ChatGPT Classic.") from exc
                project, _ = conversation_identity(conversation)
                if project is None:
                    raise ValueError("The selected conversation is outside a ChatGPT Project.")
                return {"chatgpt_project_url": f"https://chatgpt.com{project}/project",
                        "conversation_url": conversation}
            if self.path == "/api/backup-chats":
                key = body["project"]
                if not any(row["id"] == key for row in settings["projects"]):
                    raise ValueError("Project is not configured.")
                ReviewRouter(root / "reviews.sqlite3").set_backup_chats(key, body["chats"])
                return {"project": key}
            if self.path in {"/api/model-options", "/api/model-preferences"}:
                key = body["project"]
                project = next((row for row in settings["projects"] if row["id"] == key), None)
                if project is None or "opencode" not in project:
                    raise ValueError("This project has no configured model provider.")
                opencode = project["opencode"]
                provider = opencode["provider"]
                tasks = [entry["task_id"] for entry in project.get("approved_readonly_plan", [])]
                defaults = project.get("initial_model_preferences")
                if self.path == "/api/model-options":
                    pool = OpenCodeModels(root / "model-health", provider, opencode["credential_profile"],
                                          opencode["settings"])
                    return {**pool.catalog(), **model_preferences(root, key, defaults=defaults), "tasks": tasks}
                rankings = body["rankings"]
                enabled = body["ollama_fallback"]
                if type(enabled) is not bool or not isinstance(rankings, dict) or any(
                        task != "" and task not in tasks for task in rankings):
                    raise ValueError("Choose a project default or a task in the approved plan.")
                updates = {task: validate_ranking(models, provider) for task, models in rankings.items()}
                target = model_preferences_file(root, key)
                target.parent.mkdir(parents=True, exist_ok=True)
                with desktop_lock(target.with_suffix(".lock")):
                    stored = model_preferences(root, key, defaults=defaults)
                    stored["ollama_fallback"] = enabled
                    for task, models in updates.items():
                        if models:
                            stored["rankings"][task] = models
                        else:
                            stored["rankings"].pop(task, None)
                    atomic_write_json(target, stored)
                return {"project": key}
            if self.path == "/api/resources":
                policy = resource_policy(body)
                with desktop_lock(config.with_suffix(".setup.lock")):
                    settings = json.loads(config.read_text(encoding="utf-8-sig"))
                    settings["resources"] = policy
                    atomic_write_json(config, settings)
                return policy
            if self.path == "/api/setup-check":
                selected = body.get("project")
                if selected is not None:
                    active = _read_reviews(root / "reviews.sqlite3").get(selected)
                    if active:
                        settings["projects"] = [{**row, "conversation_url": active["conversation_url"]}
                                                if row["id"] == selected else row for row in settings["projects"]]
                return dependency_check(settings, selected)
            if self.path == "/api/restore-checkout":
                restored = restore_checkout(config, body["project"])
                return {"checkout": str(restored)}
            if self.path == "/api/projects":
                text_fields = ("repository", "id", "name", "checkout", "branch", "conversation_url",
                               "chatgpt_project_url", "receipt_repository", "executable", "provider", "credential_profile")
                if not isinstance(body, dict) or any(not isinstance(body.get(field, ""), str) for field in text_fields):
                    raise ValueError("Enter a GitHub repository and valid project settings.")
                repository = _repository(body["repository"].strip().removeprefix("https://github.com/")
                                         .rstrip("/").removesuffix(".git"))
                repo_name = repository.split("/", 1)[1]
                default_key = repo_name if repo_name[0].isalnum() else f"project-{repo_name}"
                key = body.get("id", "").strip() or default_key
                if not TASK.fullmatch(key):
                    raise ValueError("The repository name could not be used as an AutoDev project ID.")
                conversation = body.get("conversation_url", "").strip()
                if not conversation:
                    try:
                        conversation = WindowsDesktop.discover_open_chat()
                        if conversation_identity(conversation)[0] is None:
                            raise ValueError("Expected a conversation inside a Project.")
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        raise ValueError("Open the supervisor conversation inside its ChatGPT Project and try again.") from exc
                project_path, conversation_id = conversation_identity(conversation)
                checkout_text = body.get("checkout", "").strip()
                requested_branch = body.get("branch", "").strip()
                managed = not checkout_text
                checkout = desktop_checkout(key) if managed else Path(checkout_text)
                if not checkout.is_absolute() or checkout.resolve().is_relative_to(root) or root.is_relative_to(checkout.resolve()):
                    raise ValueError("Choose an absolute checkout path outside AutoDev state.")
                if managed and checkout.resolve() != checkout:
                    raise ValueError("AutoDev's managed checkout path points to another folder.")
                existing = find_checkout(repository, checkout, requested_branch) if managed else None
                if existing:
                    checkout, current_branch = existing
                    if checkout.is_relative_to(root) or root.is_relative_to(checkout):
                        raise ValueError("The existing checkout must be outside AutoDev state.")
                elif checkout.exists():
                    current_branch = checkout_branch(checkout.resolve(), repository)
                    if current_branch is None:
                        raise ValueError("Choose a Git checkout for the selected repository or leave the folder blank.")
                else:
                    current_branch = None
                if current_branch == "":
                    raise ValueError("The existing checkout has no branch selected. Open it on a development branch first.")
                if requested_branch and current_branch is not None and current_branch != requested_branch:
                    raise ValueError("The existing checkout is on a different branch. Check Advanced settings.")
                if not requested_branch and current_branch and current_branch.casefold() in {"main", "master"}:
                    raise ValueError("The existing checkout is on the main branch. Select a checkout on a development branch.")
                branch = _safe_path(requested_branch or current_branch or "development")
                receipt_repository = body.get("receipt_repository", "").strip()
                receipt_fields = [body.get(field) for field in ("receipt_issue", "receipt_author", "receipt_app")]
                reader = (IssueReceiptReader(_repository(receipt_repository or repository), *receipt_fields)
                          if receipt_repository or any(receipt_fields) else None)
                identity = None if reader else verified_receipt_identity(config.parent)
                executable = body.get("executable", "").strip() or str(find_opencode({}))
                project = {"id": key, "name": body.get("name", "").strip() or repo_name, "branch": branch,
                           "conversation_url": conversation, "checkout": str(checkout)}
                if body.get("chatgpt_project_url"):
                    selected = body["chatgpt_project_url"]
                    if chatgpt_project_identity(selected) != project_path:
                        raise ValueError("The review conversation must belong to the selected ChatGPT Project")
                    project["chatgpt_project_url"] = selected
                elif project_path:
                    project["chatgpt_project_url"] = f"https://chatgpt.com{project_path}/project"
                template = ProjectTemplates(config.parent).load(body["template"]) if body.get("template") else None
                default_provider = template["provider"] if template else "opencode"
                project.update(repository=repository, evidence_root="exchange", brief_before_start=True,
                               opencode={"provider": body.get("provider", "").strip() or default_provider,
                                         "credential_profile": body.get("credential_profile", "").strip() or "local-open-code",
                                         "settings": {"opencode_executable": executable}})
                apply_plan_settings(project, body)
                if template:
                    project["initial_model_preferences"] = project_model_defaults(template, project)
                with desktop_lock(config.with_suffix(".setup.lock")):
                    settings = json.loads(config.read_text(encoding="utf-8-sig"))
                    for saved in settings["projects"]:
                        if saved["id"] == key:
                            raise ValueError(f"{saved['name']} is already on your dashboard. Open its existing project card.")
                        if conversation_identity(saved["conversation_url"])[1] == conversation_id:
                            raise ValueError(f"The open chat is already linked to {saved['name']}. Open this project's supervisor chat.")
                        if (config.parent / saved["checkout"]).resolve() == checkout.resolve():
                            raise ValueError(f"The selected checkout is already in use by {saved['name']}.")
                    create_repository = body.get("create_repository") is True
                    if managed or not checkout.exists() or create_repository:
                        prepare_checkout(repository, project["branch"], checkout.resolve(),
                                         create_repository=create_repository)
                    if reader is None:
                        reader = prepare_receipt_issue(repository, key, identity)
                    project["receipts"] = {"repository": reader.repository, "issue": reader.issue,
                                           "author_id": reader.author_id, "app_id": reader.app_id}
                    router = ReviewRouter(root / "reviews.sqlite3")
                    router.register(key, project["name"], repository, project["conversation_url"], reader.source,
                                    brief_before_start=True)
                    if project_path:
                        router.set_backup_chats(key, [])
                    settings["projects"].append(project)
                    atomic_write_json(config, settings)
                    delivery = None
                    try:
                        if project.get("approved_readonly_plan"):
                            delivery = complete_project_setup(router, project, {})
                        else:
                            with desktop_lock(router.lock_path):
                                chat_plan.send_request(chat_plan.request_file(root, key), project, GitHubReader(),
                                                       WindowsDesktop(lambda _: ""))
                    except OSError:
                        # The project was saved. Let its card offer a retry when the desktop is free.
                        pass
                return {"project": key, "delivery": delivery, "checkout": str(checkout),
                        "reused_checkout": current_branch is not None}
            key = body["project"]
            project = next((row for row in settings["projects"] if row["id"] == key), None)
            if project is None:
                raise ValueError("Project is not configured.")
            if self.path == "/api/plan-preview":
                return {"tasks": plan_preview(project)}
            if self.path == "/api/code-preflight":
                task = next((entry for entry in project.get("approved_readonly_plan", [])
                             if entry["task_id"] == body.get("task")), None)
                if task is None:
                    raise ValueError("Choose a task from the approved plan.")
                return inspect_code_task(project, task, config.parent, root / "workers")
            if self.path == "/api/run-report":
                current = snapshot(config, include_canvas=False, phone_settings_data=alerts_data)
                row = next((p for p in current["projects"] if p["id"] == key), None)
                if row is None:
                    raise ValueError("Project is no longer configured.")
                return {"report": build_report(root / "reviews.sqlite3", current, row)}
            router = ReviewRouter(root / "reviews.sqlite3")
            if self.path == "/api/chat-plan":
                return self._chat_plan(config, root, router, project, body)
            if self.path == "/api/load-plan":
                if "plan" not in body or set(body) - {"project", "plan", "code_policy", "memory",
                                                       "publish_worker_answer", "allow_dynamic_readonly_corrections",
                                                       "allow_dynamic_code_corrections"}:
                    raise ValueError("Choose an AutoDev approved plan file.")
                with desktop_lock(config.with_suffix(".setup.lock")), desktop_lock(router.lock_path):
                    current = json.loads(config.read_text(encoding="utf-8-sig"))
                    target = next((row for row in current["projects"] if row["id"] == key), None)
                    if target is None or target.get("approved_readonly_plan") or not router.can_load_initial_plan(key):
                        raise ValueError("Load the first plan while the project is waiting for its initial briefing.")
                    apply_plan_settings(target, body)
                    atomic_write_json(config, current)
                return {"loaded": True}
            if self.path == "/api/supervisor/start":
                choice = body.get("delivery_check", "")
                if choice not in {"", "delivered", "absent"}:
                    raise ValueError("Choose the observed briefing delivery status.")
                with desktop_lock(config.with_suffix(".setup.lock")):
                    current = json.loads(config.read_text(encoding="utf-8-sig"))
                    target = next((row for row in current["projects"] if row["id"] == key), None)
                    if target is None:
                        raise ValueError("Project is no longer configured.")
                    result = complete_project_setup(router, target, read_json(chat_plan.request_file(root, key), {}), choice)
                return {"delivery": result}
            if self.path == "/api/handover/retry":
                router.retry_handover(key)
            elif self.path == "/api/review/retry":
                router.retry_known_block(body["request_id"], project_id=key)
            else:
                HandoverService(root, router).prepare(project, body["conversation_url"])
            return {"project": key}

        def _chat_plan(self, config, root, router, project, body):
            key = project["id"]
            path = chat_plan.request_file(root, key)
            operation = body.get("operation")
            if operation not in {"request", "preview", "approve"}:
                raise ValueError("Choose a chat plan action.")
            setup_lock = config.with_suffix(".setup.lock")
            # Keep the registered setup stable through approval and activation.
            with desktop_lock(setup_lock):
                with desktop_lock(router.lock_path):
                    current = json.loads(config.read_text(encoding="utf-8-sig"))
                    target = next((row for row in current["projects"] if row["id"] == key), None)
                    if (target is None or target.get("approved_readonly_plan") or not target.get("receipts")
                            or not router.can_load_initial_plan(key)
                            or not router.has_conversation_binding(key, target["conversation_url"])):
                        raise ValueError("The linked project must be on its initial hold to request or approve a plan.")
                    if operation == "request":
                        chat_plan.send_request(path, target, GitHubReader(), WindowsDesktop(lambda _: ""),
                                               checked_unsent=body.get("checked_unsent") is True)
                        return {}
                    record = read_json(path, {})
                    if record.get("state") != "draft":
                        raise ValueError("There is no plan from the linked chat to review yet.")
                    if operation == "preview":
                        draft = dict(target)
                        apply_plan_settings(draft, record["payload"])
                        return {"tasks": plan_preview(draft), "request_id": record["request_id"]}
                    if body.get("request_id") != record["request_id"]:
                        raise ValueError("The draft changed. Open it again before approving.")
                    apply_plan_settings(target, record["payload"])
                    target["chat_plan_approval"] = record["request_id"]
                    atomic_write_json(config, current)
                return {"delivery": complete_project_setup(router, target, record)}

        def _send(self, status, mime, body):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return DashboardHandler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    snapshot(args.config)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(args.config)) as server:
        print(f"AutoDev dashboard running at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
