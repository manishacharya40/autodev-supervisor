"""Serve the AutoDev status board from local runtime state."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import secrets
import shutil
import subprocess
import sys
import zipfile

from .canvas import conversation_status
from .desktop import WindowsDesktop
from .github import GitHubReader, IssueReceiptReader, _repository, _safe_path
from .handover import HandoverService
from .model_failover import atomic_write_json
from .opencode_models import OpenCodeModels, model_preferences, model_preferences_file, validate_ranking
from .portable import MAX_ARCHIVE, export_projects, import_projects, restore_checkout
from .resources import resource_policy
from .routing import CONTROL_TRANSITIONS, ProjectMode, ReviewRouter, TASK, conversation_identity, desktop_lock
from .standing import StandingPlan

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
            "publication_retry": publication_retry, "publication_phase": publication_phase}


def _read_reviews(database: Path) -> dict:
    if not database.is_file():
        return {}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        has_dispatch = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_events'"
        ).fetchone() is not None
        result = {}
        for project in db.execute("SELECT project_id,repository,conversation_url,generation,paused FROM projects"):
            key = project["project_id"]
            latest = db.execute("""
                SELECT task_id,state,verdict,evidence_commit,receipt_id,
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
                SELECT generation,activated_at,COALESCE(d.state,'ready') AS delivery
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
            result[key] = {
                "repository": project["repository"], "conversation_url": project["conversation_url"],
                "generation": project["generation"], "mode": ProjectMode(project["paused"]).name.lower(),
                "review": dict(latest) if latest else None,
                "reviewed": totals["reviewed"], "pending": totals["pending"],
                "handover": dict(handover) if handover else None, "activity": activity, "history": history,
                "dispatch_activity": dispatch_activity,
            }
        return result


def snapshot(config: Path, *, include_canvas: bool = True) -> dict:
    config = config.resolve()
    settings = json.loads(config.read_text(encoding="utf-8-sig"))
    root = (config.parent / settings["state"]).resolve()
    reviews = _read_reviews(root / "reviews.sqlite3")
    rows = []
    seen = set()
    for project in settings["projects"]:
        key = project["id"]
        if not TASK.fullmatch(key) or key in seen:
            raise ValueError("Invalid or repeated project ID")
        seen.add(key)
        actual = reviews.get(key)
        conversation = actual["conversation_url"] if actual else project["conversation_url"]
        conversation_identity(conversation)
        canvas = None
        try:
            dispatch = json.loads((root / "dispatch" / f"{key}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            dispatch = None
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
            "supervisor": actual,
            "dispatch": dispatch,
            "worker": _latest_worker(root, key), "canvas": canvas,
            "plan": [entry["task_id"] for entry in project.get("approved_readonly_plan", [])],
            "evidence_root": project.get("evidence_root", "exchange"),
            "checkout_missing": bool(project.get("checkout")) and not (config.parent / project["checkout"]).exists(),
            "receipt_issue": (f"https://github.com/{project['receipts']['repository']}/issues/{project['receipts']['issue']}"
                              if "receipts" in project else None),
        })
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
            "runtime": runtime, "health": health,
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


def handler_for(config: Path):
    action_token = secrets.token_urlsafe(32)
    control_paths = {f"/api/control/{action}": action for action in CONTROL_TRANSITIONS}
    local_actions = {"/api/projects", "/api/handover", "/api/handover/retry",
                     "/api/export", "/api/import", "/api/setup-check", "/api/restore-checkout", "/api/resources",
                     "/api/model-options", "/api/model-preferences"}

    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            if self.path == "/api/status":
                try:
                    payload = json.dumps({**snapshot(config), "control_token": action_token}).encode()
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
                limit = 32768 if self.path in {"/api/projects", "/api/model-preferences"} else 512
                if self.headers.get("Content-Type") != "application/json" or not 1 <= length <= limit:
                    raise ValueError("Invalid request")
                body = json.loads(self.rfile.read(length))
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
            settings = json.loads(config.read_text(encoding="utf-8-sig"))
            root = (config.parent / settings["state"]).resolve()
            if self.path in {"/api/model-options", "/api/model-preferences"}:
                key = body["project"]
                project = next((row for row in settings["projects"] if row["id"] == key), None)
                if project is None or "opencode" not in project:
                    raise ValueError("This project has no configured model provider.")
                opencode = project["opencode"]
                provider = opencode["provider"]
                tasks = [entry["task_id"] for entry in project.get("approved_readonly_plan", [])]
                if self.path == "/api/model-options":
                    pool = OpenCodeModels(root / "model-health", provider, opencode["credential_profile"],
                                          opencode["settings"])
                    return {**pool.catalog(), **model_preferences(root, key), "tasks": tasks}
                rankings = body["rankings"]
                enabled = body["ollama_fallback"]
                if type(enabled) is not bool or not isinstance(rankings, dict) or any(
                        task != "" and task not in tasks for task in rankings):
                    raise ValueError("Choose a project default or a task in the approved plan.")
                updates = {task: validate_ranking(models, provider) for task, models in rankings.items()}
                target = model_preferences_file(root, key)
                target.parent.mkdir(parents=True, exist_ok=True)
                with desktop_lock(target.with_suffix(".lock")):
                    stored = model_preferences(root, key)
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
                key = body["id"]
                fields = ("name", "repository", "checkout", "branch", "conversation_url",
                          "receipt_repository", "provider", "credential_profile", "executable")
                if not isinstance(key, str) or not TASK.fullmatch(key) or any(
                        not isinstance(body.get(field), str) or not body[field].strip() for field in fields):
                    raise ValueError("Enter a valid project ID and complete all project fields.")
                repository = _repository(body["repository"])
                conversation_identity(body["conversation_url"])
                checkout = Path(body["checkout"])
                if not checkout.is_absolute() or checkout.resolve().is_relative_to(root) or root.is_relative_to(checkout.resolve()):
                    raise ValueError("Choose an absolute checkout path outside AutoDev state.")
                _safe_path(body["branch"])
                reader = IssueReceiptReader(_repository(body["receipt_repository"]),
                                            body["receipt_issue"], body["receipt_author"], body["receipt_app"])
                project = {field: body[field] for field in ("id", "name", "checkout", "branch", "conversation_url")}
                project.update(repository=repository, evidence_root="exchange",
                               receipts={"repository": reader.repository, "issue": reader.issue,
                                         "author_id": reader.author_id, "app_id": reader.app_id},
                               opencode={"provider": body["provider"], "credential_profile": body["credential_profile"],
                                         "settings": {"opencode_executable": body["executable"]}})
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
                with desktop_lock(config.with_suffix(".setup.lock")):
                    settings = json.loads(config.read_text(encoding="utf-8-sig"))
                    if any(p["id"] == key or p["conversation_url"] == body["conversation_url"]
                           or (config.parent / p["checkout"]).resolve() == checkout.resolve()
                           for p in settings["projects"]):
                        raise ValueError("Project ID, conversation and checkout must be unique.")
                    router = ReviewRouter(root / "reviews.sqlite3")
                    router.register(key, project["name"], repository, project["conversation_url"], reader.source)
                    settings["projects"].append(project)
                    atomic_write_json(config, settings)
                return {"project": key}
            key = body["project"]
            project = next((row for row in settings["projects"] if row["id"] == key), None)
            if project is None:
                raise ValueError("Project is not configured.")
            router = ReviewRouter(root / "reviews.sqlite3")
            if self.path == "/api/handover/retry":
                router.retry_handover(key)
            else:
                HandoverService(root, router).prepare(project, body["conversation_url"])
            return {"project": key}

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
