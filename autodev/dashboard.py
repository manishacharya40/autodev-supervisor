"""Serve the AutoDev status board from local runtime state."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import secrets

from .canvas import conversation_status
from .routing import CONTROL_TRANSITIONS, ProjectMode, ReviewRouter, TASK, conversation_identity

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
    return {"task": task, "status": data.get("status"), "model": data.get("model"),
            "reason": data.get("reason"), "retry_at": data.get("retry_at"), "updated_at": updated.isoformat(),
            "started_at": data.get("started_at"), "worker_seconds": data.get("worker_seconds"),
            "model_failures": data.get("model_failures", [])}


def _read_reviews(database: Path) -> dict:
    if not database.is_file():
        return {}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        result = {}
        for project in db.execute("SELECT project_id,repository,conversation_url,generation,paused FROM projects"):
            key = project["project_id"]
            latest = db.execute("""
                SELECT task_id,state,verdict,evidence_commit,receipt_id FROM reviews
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
                SELECT generation,activated_at FROM handovers
                WHERE project_id=? ORDER BY generation DESC LIMIT 1
            """, (key,)).fetchone()
            result[key] = {
                "repository": project["repository"], "conversation_url": project["conversation_url"],
                "generation": project["generation"], "mode": ProjectMode(project["paused"]).name.lower(),
                "review": dict(latest) if latest else None,
                "reviewed": totals["reviewed"], "pending": totals["pending"],
                "handover": dict(handover) if handover else None, "activity": activity,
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
            "worker": _latest_worker(root, key), "canvas": canvas,
        })
    return {"observed_at": datetime.now(UTC).isoformat(), "projects": rows}


def handler_for(config: Path):
    action_token = secrets.token_urlsafe(32)
    control_paths = {f"/api/control/{action}": action for action in CONTROL_TRANSITIONS}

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
            if action is None:
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.headers.get("Content-Type") != "application/json" or not 1 <= length <= 512:
                    raise ValueError("Invalid request")
                body = json.loads(self.rfile.read(length))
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
            except (OSError, sqlite3.Error):
                self._send(409, "application/json", b'{"error":"Control is busy. Try again after the current submission."}')
                return
            except (ValueError, TypeError, KeyError):
                self._send(400, "application/json", b'{"error":"Project control request is invalid."}')
                return
            self._send(200, "application/json", json.dumps({"projects": scopes}).encode())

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
