"""Create a local report from recorded project and review state."""

from collections import Counter
from contextlib import closing
from html import escape
from pathlib import Path
import re
import sqlite3

from .model_failover import safe_message
from .routing import REPOSITORY

RECORD_LIMIT = 1000
WAITS = {
    "provider_wait", "publication_wait", "worker_recovery_wait", "worker_capacity_wait", "database_retry",
    "scheduler_retry", "review_pending", "supervisor_handover", "fixture_waiting_for_arrival", "low_free_storage",
    "low_free_memory", "free_memory_could_not_be_verified", "code_preflight_blocked", "paused",
}
BLOCKERS = {"blocked", "review_withheld", "no_approved_correction", "no_scoped_correction",
            "correction_limit_exhausted", "code_preflight_blocked"}


def _cell(value) -> str:
    clean = escape(safe_message(value, limit=300))
    return re.sub(r"([\\`*_\[\]|])", r"\\\1", clean) or "—"


def _receipt_link(source: str, identifier: str) -> str:
    parts = (source or "").split(":")
    if (len(parts) == 5 and parts[0] == "github" and REPOSITORY.fullmatch(parts[1])
            and re.fullmatch(r"[0-9]+", parts[2]) and re.fullmatch(r"[0-9]+", identifier or "")):
        return f"[GitHub receipt {identifier}](https://github.com/{parts[1]}/issues/{parts[2]}#issuecomment-{identifier})"
    return _cell(identifier)


def _history(database: Path, key: str):
    if not database.is_file():
        return {}, [], [], False
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        totals = Counter()
        for row in db.execute("""
            SELECT state, verdict, COUNT(*) AS total FROM reviews WHERE project_id=?
            GROUP BY state, verdict
        """, (key,)):
            label = row["verdict"] if row["state"] == "reviewed" else "pending"
            totals[label] += row["total"]
        reviews = db.execute("""
            SELECT task_id, state, verdict, receipt_id, receipt_source, evidence_commit,
                (SELECT recorded_at FROM events WHERE events.request_id=reviews.request_id
                 ORDER BY sequence DESC LIMIT 1) AS updated_at
            FROM reviews WHERE project_id=? ORDER BY sequence DESC LIMIT ?
        """, (key, RECORD_LIMIT + 1)).fetchall()
        dispatch = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_events'").fetchone():
            dispatch = db.execute("""
                SELECT task_id, state, reason, recorded_at FROM dispatch_events WHERE project_id=?
                ORDER BY recorded_at DESC, sequence DESC LIMIT ?
            """, (key, RECORD_LIMIT + 1)).fetchall()
    trimmed = len(reviews) > RECORD_LIMIT or len(dispatch) > RECORD_LIMIT
    return totals, reviews[:RECORD_LIMIT][::-1], dispatch[:RECORD_LIMIT][::-1], trimmed


def build_report(database: Path, snapshot: dict, project: dict) -> str:
    counts, reviews, dispatch, trimmed = _history(database, project["id"])
    latest = project.get("dispatch") or {}
    latest_state = latest.get("state")
    mode = (project.get("supervisor") or {}).get("mode", "setup needed")
    lines = [
        f"# AutoDev run report for {_cell(project['name'])}", "",
        f"Recorded at {_cell(snapshot.get('observed_at'))}",
        f"Repository {_cell(project['repository'])} · Branch {_cell(project['branch'])}",
        f"Project mode {_cell(mode)} · Scheduler {_cell(latest_state)}",
        f"Approved reviews {counts.get('pass', 0)} · Rejected {counts.get('reject', 0)} · "
        f"Withheld {counts.get('withhold', 0)} · Pending {counts.get('pending', 0)}",
        "",
    ]
    if completion := latest.get("completion"):
        lines.extend([f"Direct passes {completion['passed']} · Correction approvals {completion['corrections_passed']} "
                      f"· Reviews pending {completion['pending_reviews']}", ""])
    if recovery := project.get("recovery"):
        lines.extend(["## Current action", "", _cell(recovery["title"]), "", _cell(recovery["advice"]), ""])
    if latest.get("reason"):
        lines.extend([f"Latest recorded detail · {_cell(latest['reason'])}", ""])
    if latest.get("history_pending"):
        lines.extend(["Some recent scheduler events are waiting to be saved in the database.", ""])
    if trimmed:
        lines.extend([f"Tables show up to {RECORD_LIMIT} recent records each. Review totals cover the entire project.", ""])
    lines.extend(["## Reviews", "", "| Task | Result | Evidence commit | Last recorded | Receipt |",
                  "| --- | --- | --- | --- | --- |"])
    for item in reviews:
        lines.append(f"| {_cell(item['task_id'])} | {_cell(item['verdict'] or item['state'])} | "
                     f"{_cell(item['evidence_commit'])} | {_cell(item['updated_at'])} | "
                     f"{_receipt_link(item['receipt_source'], item['receipt_id'])} |")
    if not reviews:
        lines.append("| — | No reviews recorded | — | — | — |")
    lines.extend(["", "## Waits and blockers", "", "| Recorded | Task | State | Recorded reason |",
                  "| --- | --- | --- | --- |"])
    waits = [item for item in dispatch if item["state"] in WAITS | BLOCKERS]
    for item in waits:
        lines.append(f"| {_cell(item['recorded_at'])} | {_cell(item['task_id'])} | "
                     f"{_cell(item['state'])} | {_cell(item['reason'])} |")
    if not waits:
        lines.append("| — | — | No waits or blockers recorded | — |")
    return "\n".join(lines) + "\n"
