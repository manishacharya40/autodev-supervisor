"""Operate the isolated AutoDev pilot from a trusted local JSON configuration."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Event, Lock, Thread
import time

from .desktop import WindowsDesktop
from .github import Evidence, GitHubReader, IssueReceiptReader
from .opencode_models import OpenCodeModels
from .publication import publish_readonly
from .routing import ReviewRouter, desktop_lock
from .worker import WorkerRunner, WorkerTask


class Pilot:
    def __init__(self, config: Path) -> None:
        doc = json.loads(config.read_text(encoding="utf-8-sig"))
        self.root = (config.parent / doc["state"]).resolve()
        projects = doc["projects"]
        self.projects = {project["id"]: project for project in projects}
        if len(self.projects) != len(projects):
            raise ValueError("Duplicate project ID")
        self.checkouts = {identifier: (config.parent / value["checkout"]).resolve()
                          for identifier, value in self.projects.items()}
        if len(set(self.checkouts.values())) != len(self.projects):
            raise ValueError("Each pilot project must have its own checkout")
        if any(self.root.is_relative_to(path) or path.is_relative_to(self.root) for path in self.checkouts.values()):
            raise ValueError("Pilot state and checkouts must be separate")
        self.router = ReviewRouter(self.root / "reviews.sqlite3")
        self.github = GitHubReader()
        self.desktop = WindowsDesktop(
            lambda review: self.reader(review.project_id).review_prompt(
                review, self.projects[review.project_id]["evidence_root"])
        )

    def reader(self, project: str) -> IssueReceiptReader:
        return IssueReceiptReader(**self.projects[project]["receipts"])

    def register(self) -> None:
        prior = {row["project_id"]: row for row in self.router.status()}
        for identifier, project in self.projects.items():
            identity = (project["name"], project["repository"].lower(), project["conversation_url"],
                        self.reader(identifier).source)
            if identifier in prior:
                row = prior[identifier]
                if identity != (row["name"], row["repository"], row["conversation_url"], row["receipt_source"]):
                    raise ValueError("Project binding changed since registration")
                continue
            self.router.register(identifier, *identity)

    def queue(self, project_id: str, task_id: str, commit: str):
        project = self.projects[project_id]
        evidence = Evidence(project["repository"], project["branch"], self.checkouts[project_id],
                            project["evidence_root"])
        return asdict(evidence.enqueue(self.router, self.github, project_id, task_id, commit))

    def poll(self) -> dict:
        processed = []
        errors = {}
        for review in self.router.awaiting_receipts():
            try:
                receipt = self.reader(review.project_id).find(self.github, review)
                if receipt and self.router.record_receipt(receipt):
                    processed.append({"project": review.project_id, "task": review.task_id,
                                      "receipt": receipt.receipt_id, "verdict": receipt.verdict})
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                errors[review.project_id] = str(exc)
        return {"receipts": processed, "errors": errors}

    def serve(self, interval: int = 10) -> None:
        if not 3 <= interval <= 300:
            raise ValueError("Review polling interval must be between 3 and 300 seconds")
        stop = Event()
        output = Lock()

        def report(event: dict) -> None:
            with output:
                print(json.dumps(event), flush=True)

        def watch_receipts() -> None:
            while not stop.is_set():
                try:
                    event = self.poll()
                except (OSError, sqlite3.Error) as exc:
                    event = {"receipt_poll_error": str(exc)}
                if any(event.values()):
                    report(event)
                stop.wait(interval)

        receipts = Thread(target=watch_receipts, name="autodev-receipts", daemon=True)
        receipts.start()
        try:
            while True:
                try:
                    request = self.router.pump_one(self.desktop)
                except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    report({"submission_error": str(exc)})
                else:
                    if request:
                        report({"attempted": {"project": request.project_id, "task": request.task_id,
                                              "request": request.request_id,
                                              "state": self.router.review_state(request.request_id)}})
                        continue
                time.sleep(3)
        finally:
            stop.set()

    def work(self, queue: Path, max_workers: int) -> list[dict]:
        jobs = json.loads(queue.read_text(encoding="utf-8-sig"))
        batch = []
        skipped = []
        publishers = {}
        registered = {row["project_id"]: row for row in self.router.status()}
        for job in jobs:
            key = job["project_id"]
            project = self.projects[key]
            if key not in registered or registered[key]["paused"]:
                skipped.append({"project": key, "task": job["task_id"], "status": "blocked",
                                "reason": "project_not_registered_or_paused"})
                continue
            task = WorkerTask(key, job["task_id"], self.checkouts[key], project["repository"],
                              project["branch"], job["objective"])
            config = project["opencode"]
            publish_evidence = project.get("publish_readonly") is True and job.get("publish_readonly") is True
            include_answer = (publish_evidence and project.get("publish_worker_answer") is True
                              and job.get("publish_worker_answer") is True)
            models = OpenCodeModels(self.root / "model-health", config["provider"],
                                    config["credential_profile"],
                                    {**config["settings"], "capture_worker_answer": include_answer,
                                     "opencode_readonly": publish_evidence})
            batch.append((task, models))
            if publish_evidence:
                def publish(completed, folder, root=project["evidence_root"], answer=include_answer):
                    publish_readonly(completed, folder, root, self.router, self.github, include_answer=answer)
                publishers[key] = publish
        with desktop_lock(self.root / "worker-batch.lock"):
            runner = WorkerRunner(self.root / "workers", mode=self.router.project_mode,
                                  stop_generation=self.router.stop_generation)
            results = runner.run_batch(batch, max_workers=max_workers, publishers=publishers)
        return skipped + [{"project": r.task.project_id, "task": r.task.task_id, "status": r.status,
                           "model": r.model, "reason": r.reason, "retry_at": r.retry_at} for r in results]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "status", "submit-one", "poll"):
        commands.add_parser(action)
    for action in ("start", "pause", "resume", "stop", "inspect-chat"):
        commands.add_parser(action).add_argument("project")
    commands.add_parser("retry-blocked").add_argument("request")
    queue = commands.add_parser("queue")
    queue.add_argument("project")
    queue.add_argument("task")
    queue.add_argument("commit")
    commands.add_parser("watch")
    work = commands.add_parser("work")
    work.add_argument("queue", type=Path)
    work.add_argument("--max-workers", type=int, default=2)
    args = parser.parse_args()
    actions = {
        "init": lambda: pilot.register(),
        "status": lambda: pilot.router.status(),
        "queue": lambda: pilot.queue(args.project, args.task, args.commit),
        **{action: lambda action=action: pilot.router.control(action, [args.project])
           for action in ("start", "pause", "resume", "stop")},
        "inspect-chat": lambda: pilot.desktop.inspect(pilot.projects[args.project]["conversation_url"]),
        "submit-one": lambda: (r.request_id if (r := pilot.router.pump_one(pilot.desktop)) else None),
        "poll": lambda: pilot.poll(),
        "retry-blocked": lambda: pilot.router.retry_known_block(args.request),
        "watch": lambda: pilot.serve(),
        "work": lambda: pilot.work(args.queue, args.max_workers),
    }
    try:
        pilot = Pilot(args.config.resolve())
        print(json.dumps(actions[args.action](), indent=2))
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
