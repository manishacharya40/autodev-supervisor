"""Operate the isolated AutoDev pilot from a trusted local JSON configuration."""

import argparse
import hashlib
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Event, Lock, Semaphore, Thread
import time

from .desktop import WindowsDesktop
from .github import Evidence, GitHubReader, IssueReceiptReader, _safe_path
from .handover import HandoverService
from .model_failover import atomic_write_json, utc_now
from .opencode_models import OpenCodeModels
from .publication import publish_readonly
from .resources import resource_blocker, resource_policy
from .routing import Delivery, ProjectMode, ReviewRouter, desktop_lock
from .standing import StandingPlan
from .worker import WorkerRunner, WorkerTask


class Pilot:
    def __init__(self, config: Path) -> None:
        doc = json.loads(config.read_text(encoding="utf-8-sig"))
        self.resources = resource_policy(doc.get("resources", {}))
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
        self.handovers = HandoverService(self.root, self.router)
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
                if ((identity[0], identity[1], identity[3]) != (row["name"], row["repository"], row["receipt_source"])
                        or not self.router.has_conversation_binding(identifier, identity[2])):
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
        handovers = []
        for pending in self.router.awaiting_handovers():
            try:
                if self.handovers.acknowledge(pending, self.reader(pending.project_id), self.github):
                    handovers.append({"project": pending.project_id, "generation": pending.next_generation})
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                errors[pending.project_id] = str(exc)
        return {"receipts": processed, "errors": errors, "handovers": handovers}

    def serve(self, interval: int = 10, *, max_workers: int = 2, stop: Event | None = None) -> None:
        if not 3 <= interval <= 300:
            raise ValueError("Review polling interval must be between 3 and 300 seconds")
        if not 1 <= max_workers <= 16:
            raise ValueError("Worker limit must be between 1 and 16")
        plans = {}
        for key, project in self.projects.items():
            if "approved_readonly_plan" not in project:
                continue
            if project.get("publish_readonly") is not True or project["branch"].casefold() in {"main", "master"}:
                raise ValueError("Standing dispatch requires a dedicated read-only publication branch")
            plan = StandingPlan(project["approved_readonly_plan"])
            for entry in plan.entries.values():
                self._publication_paths(project, entry)
            policy = {field: project.get(field) for field in (
                "repository", "branch", "evidence_root", "receipts", "publish_worker_answer",
                "publish_changes", "approved_code_paths", "approved_checks",
            )}
            policy.update({field: project["opencode"].get(field) for field in ("provider", "credential_profile")})
            binding = json.dumps([plan.digest, policy], sort_keys=True)
            self.router.register_standing_plan(key, hashlib.sha256(binding.encode()).hexdigest())
            plans[key] = plan
        if plans:
            with desktop_lock(self.root / "worker-batch.lock"):
                self._watch(interval, max_workers, plans, stop)
        else:
            self._watch(interval, max_workers, plans, stop)

    def _watch(self, interval: int, max_workers: int, plans: dict, stop: Event | None) -> None:
        external_stop = stop is not None
        stop = stop if stop is not None else Event()
        output = Lock()

        def report(event: dict) -> None:
            with output:
                print(json.dumps(event), flush=True)
                if state := event.get("standing_plan"):
                    atomic_write_json(self.root / "dispatch" / f"{state['project']}.json",
                                      {**state, "observed_at": utc_now()})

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
        slots = Semaphore(max_workers)
        workers = [
            Thread(target=self._serve_plan, args=(key, plan, slots, stop, report),
                   name=f"autodev-plan-{key}")
            for key, plan in plans.items()
        ]
        for worker in workers:
            worker.start()
        try:
            while not stop.is_set():
                try:
                    with desktop_lock(self.router.lock_path):
                        handover = self.router.claim_handover()
                        if handover:
                            outcome = Delivery.UNCERTAIN
                            try:
                                outcome = self.handovers.submit(handover, self.reader(handover.project_id), self.desktop)
                            finally:
                                self.router.finish_handover_send(handover, outcome)
                            report({"handover": {"project": handover.project_id, "state": outcome.value}})
                    request = self.router.pump_one(self.desktop)
                except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    report({"submission_error": str(exc)})
                else:
                    if request:
                        report({"attempted": {"project": request.project_id, "task": request.task_id,
                                              "request": request.request_id,
                                              "state": self.router.review_state(request.request_id)}})
                        continue
                if external_stop:
                    stop.wait(3)
                else:
                    time.sleep(3)
        finally:
            stop.set()
            for worker in workers:
                worker.join()

    def _serve_plan(self, key, plan, slots, stop, report):
        def mode(project):
            if stop.is_set():
                return ProjectMode.STOPPED
            current, handover, _ = self.router.dispatch_snapshot(project)
            return ProjectMode.PAUSED if handover and current == ProjectMode.RUNNING else current

        runner = WorkerRunner(self.root / "workers", mode=mode, stop_generation=self.router.stop_generation)
        reported = None
        while not stop.is_set():
            try:
                entry, reason = plan.next_task(self.router, key)
                if entry is None:
                    if reason != reported:
                        report({"standing_plan": {"project": key, "state": reason}})
                        reported = reason
                    if reason == "plan_complete":
                        return
                    stop.wait(3)
                    continue
                if not slots.acquire(timeout=3):
                    continue
                try:
                    current, _ = plan.next_task(self.router, key)
                    if current != entry or stop.is_set():
                        continue
                    blocker = resource_blocker(self.root, self.checkouts[key], self.resources)
                    if blocker:
                        if reported != blocker:
                            report({"standing_plan": {"project": key, "state": blocker}})
                            reported = blocker
                        # Release capacity before waiting so another checkout can run.
                        result = None
                    else:
                        job = {**entry, "publish_readonly": True, "publish_worker_answer": True}
                        task, models, publisher = self._worker_job(key, job)
                        report({"standing_plan": {"project": key, "task": task.task_id, "state": "starting"}})
                        result = runner.execute(task, models, publish=publisher)
                finally:
                    slots.release()
                if result is None:
                    stop.wait(5)
                    continue
                report({"standing_plan": {"project": key, "task": task.task_id, "state": result.status,
                                          "reason": result.reason, "retry_at": result.retry_at}})
                if result.status == "review_queued":
                    continue
                if result.status in {"provider_wait", "publication_wait"} and result.retry_at is not None:
                    stop.wait(max(0, result.retry_at - time.time()))
                    continue
                if result.reason in {"project_not_running", "project_scheduling_paused"}:
                    stop.wait(3)
                    continue
                return
            except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                report({"standing_plan": {"project": key, "state": "blocked", "reason": str(exc)}})
                return

    @staticmethod
    def _publication_paths(project: dict, job: dict) -> tuple[str, ...]:
        allowed = project.get("approved_code_paths", [])
        requested = job.get("publish_paths", [])
        if (not isinstance(allowed, list) or not isinstance(requested, list)
                or any(not isinstance(path, str) or _safe_path(path) != path for path in allowed + requested)):
            raise ValueError("Publication paths must be exact relative file names")
        if requested and (project.get("publish_changes") is not True or not set(requested).issubset(allowed)):
            raise ValueError("The job requests code publication outside the approved project policy")
        return tuple(sorted(set(requested)))

    def _worker_job(self, key: str, job: dict):
        project = self.projects[key]
        task = WorkerTask(key, job["task_id"], self.checkouts[key], project["repository"],
                          project["branch"], job["objective"])
        config = project["opencode"]
        publish_evidence = project.get("publish_readonly") is True and job.get("publish_readonly") is True
        paths = self._publication_paths(project, job)
        if paths and not publish_evidence:
            raise ValueError("Code publication requires evidence publication")
        checks = project.get("approved_checks", []) if paths else []
        if (not isinstance(checks, list) or any(not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or not arg for arg in command) for command in checks)):
            raise ValueError("Approved checks must be argument arrays")
        include_answer = (publish_evidence and project.get("publish_worker_answer") is True
                          and job.get("publish_worker_answer") is True)
        models = OpenCodeModels(self.root / "model-health", config["provider"], config["credential_profile"],
                                {**config["settings"], "capture_worker_answer": include_answer,
                                 "opencode_readonly": publish_evidence and not paths})
        publisher = None
        if publish_evidence:
            def publisher(completed, folder):
                publish_readonly(completed, folder, project["evidence_root"], self.router, self.github,
                                 include_answer=include_answer, approved_paths=paths,
                                 checks=tuple(tuple(command) for command in checks))
        return task, models, publisher

    def work(self, queue: Path, max_workers: int) -> list[dict]:
        jobs = json.loads(queue.read_text(encoding="utf-8-sig"))
        batch = []
        skipped = []
        publishers = {}
        registered = {row["project_id"]: row for row in self.router.status()}
        for job in jobs:
            key = job["project_id"]
            if key not in registered or registered[key]["paused"]:
                skipped.append({"project": key, "task": job["task_id"], "status": "blocked",
                                "reason": "project_not_registered_or_paused"})
                continue
            task, models, publisher = self._worker_job(key, job)
            batch.append((task, models))
            if publisher:
                publishers[key] = publisher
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
    watch = commands.add_parser("watch")
    watch.add_argument("--max-workers", type=int, default=2)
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
        "watch": lambda: pilot.serve(max_workers=args.max_workers),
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
