"""Serve the AutoDev status board from local runtime state."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3

from .routing import TASK, conversation_identity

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
            "reason": data.get("reason"), "retry_at": data.get("retry_at"), "updated_at": updated.isoformat()}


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
                "generation": project["generation"], "paused": bool(project["paused"]),
                "review": dict(latest) if latest else None,
                "reviewed": totals["reviewed"], "pending": totals["pending"],
                "handover": dict(handover) if handover else None, "activity": activity,
            }
        return result


def snapshot(config: Path) -> dict:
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
        rows.append({
            "id": key, "name": project["name"],
            "repository": actual["repository"] if actual else project["repository"],
            "branch": project["branch"], "conversation_url": conversation,
            "registered": actual is not None,
            "supervisor": actual,
            "worker": _latest_worker(root, key),
        })
    return {"observed_at": datetime.now(UTC).isoformat(), "projects": rows}


def handler_for(config: Path):
    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            if self.path == "/api/status":
                try:
                    payload = json.dumps(snapshot(config)).encode()
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                    self._send(503, "application/json", b'{"error":"Local project state is unavailable."}')
                    return
                self._send(200, "application/json", payload)
            elif self.path in ASSETS:
                name, mime = ASSETS[self.path]
                self._send(200, mime, (Path(__file__).parent / "ui" / name).read_bytes())
            else:
                self.send_error(404)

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
