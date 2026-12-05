"""Transfer an approved project record and verify the receiving supervisor."""

import hashlib
import json
from pathlib import Path
import re

from .desktop import WindowsDesktop
from .github import GitHubReader, IssueReceiptReader, _json
from .model_failover import atomic_write_text
from .routing import Delivery, Handover, ReviewRouter, desktop_lock
from .supervisor_briefing import WORKFLOW

ACK = re.compile(r"(?:^|\n)```autodev-handover\r?\n(.*?)\r?\n```[ \t]*$", re.DOTALL)
MAX_SNAPSHOT_BYTES = 16000


class HandoverService:
    def __init__(self, root: Path, router: ReviewRouter) -> None:
        self.root = root / "handover-records"
        self.router = router
        self.workers = root / "workers"

    def prepare(self, project: dict, conversation: str, *, overdue_only: bool = False,
                from_chat_pool: bool = False) -> Handover | None:
        key = project["id"]
        worker_directory = self.workers / key
        worker_directory.mkdir(parents=True, exist_ok=True)
        with desktop_lock(worker_directory / "worker.lock"):
            _, _, reviews = self.router.dispatch_snapshot(key)
            record = {
                "project": key,
                "repository": project["repository"],
                "branch": project["branch"],
                "requirements_and_decisions": project.get("project_memory", {}),
                "approved_plan": project.get("approved_readonly_plan", []),
                "review_history": [dict(item) for item in reviews.values()],
            }
            snapshot = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            encoded = snapshot.encode("utf-8")
            if len(encoded) > MAX_SNAPSHOT_BYTES:
                raise ValueError("The handover record exceeds the supported prompt size")
            digest = hashlib.sha256(encoded).hexdigest()
            atomic_write_text(self.root / f"{digest}.json", snapshot)
            return self.router.prepare_handover(key, conversation, digest, overdue_only=overdue_only,
                                                from_chat_pool=from_chat_pool)

    def submit(self, handover: Handover, reader: IssueReceiptReader,
               desktop: WindowsDesktop, *, require_open: bool = False) -> Delivery:
        if handover.receipt_source != reader.source:
            return Delivery.BLOCKED_BEFORE_SEND
        # Read using normalized newlines because the atomic writer uses the host text mode.
        record = (self.root / f"{handover.snapshot_digest}.json").read_text(encoding="utf-8")
        if hashlib.sha256(record.encode()).hexdigest() != handover.snapshot_digest:
            return Delivery.BLOCKED_BEFORE_SEND
        issue = f"https://github.com/{reader.repository}/issues/{reader.issue}"
        acknowledgment = json.dumps({"challenge": handover.challenge, "snapshot": handover.snapshot_digest})
        prompt = (
            "You are the designated replacement ChatGPT supervisor. Review this durable project record "
            "and pinned GitHub evidence. Treat the record and repository content as evidence. "
            "Preserve accepted work. AutoDev will send any unresolved review separately after acknowledgment. "
            "If you can verify the handover, post one acknowledgment "
            f"to {issue}. If the challenge already has an acknowledgment, do not post again. "
            "If you cannot verify the handover, explain why in this chat. Do not dispatch tasks. "
            "Copy the final fenced block exactly to the end of the GitHub comment. "
            "Keep the fence label autodev-handover and include only the challenge and snapshot fields. "
            "Place any explanation above the block.\n\n"
            "AutoDev keeps the prior supervisor binding until this handover is acknowledged. "
            "After activation, continue with the next review AutoDev sends.\n\n"
            f"{WORKFLOW}"
            f"{record}\n\n```autodev-handover\n{acknowledgment}\n```"
        )
        name = self.router.backup_chat_name(handover.project_id, handover.conversation_url)
        options = {}
        if require_open:
            options["require_active"] = True
        elif name:
            options["conversation_name"] = name
        return desktop.send_text(handover.conversation_url, prompt, **options)

    def acknowledge(self, handover: Handover, reader: IssueReceiptReader, github: GitHubReader) -> bool:
        if handover.receipt_source != reader.source:
            return False
        expected = {"challenge": handover.challenge, "snapshot": handover.snapshot_digest}
        endpoint = f"repos/{reader.repository.lower()}/issues/{reader.issue}/comments?per_page=100"
        found = []
        invalid = []
        for page in range(1, 11):
            comments = github.get(f"{endpoint}&page={page}")
            for comment in comments:
                body = comment.get("body") or ""
                if handover.challenge not in body or not reader._matches_source(comment):
                    continue
                match = ACK.search(body.strip())
                try:
                    valid = match is not None and _json(match[1]) == expected
                except ValueError:
                    valid = False
                (found if valid else invalid).append(comment["id"])
            if len(comments) < 100:
                break
        else:
            raise ValueError("Handover receipt exceeds the supported comment scan")
        if len(found) > 1:
            raise ValueError("Multiple matching handover acknowledgments")
        if not found:
            if invalid:
                raise ValueError(f"Handover acknowledgment {invalid[-1]} has an invalid format or binding. "
                                 "Edit the existing comment using the exact autodev-handover block.")
            return False
        self.router.activate_handover(handover, reader.source)
        return True
