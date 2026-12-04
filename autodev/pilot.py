"""Operate the isolated AutoDev pilot from a trusted local JSON configuration."""

import argparse
import hashlib
from dataclasses import asdict
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Event, Lock, Semaphore, Thread
import time
from uuid import uuid4

from .browser_review import BrowserReview
from .desktop import WindowsDesktop
from .github import Evidence, GitHubReader, IssueReceiptReader, TruncatedReceiptBinding, _safe_path
from .handover import HandoverService
from .model_failover import atomic_write_json, read_json, redact_secrets, utc_now
from .opencode_models import OpenCodeModels, model_preferences
from .publication import publish_readonly
from .resources import resource_blocker, resource_policy
from .routing import Delivery, ProjectMode, ReviewRouter, chatgpt_project_identity, conversation_identity, desktop_lock
from .standing import StandingPlan
from .worker import WorkerRunner, WorkerTask

DIAGNOSIS_STATES = {"failed", "crashed", "interrupted", "evidence_missing"}

class Pilot:
    def __init__(self, config: Path) -> None:
        doc = json.loads(config.read_text(encoding="utf-8-sig"))
        self.resources = resource_policy(doc.get("resources", {}))
        self.receipt_timeout = doc.get("receipt_timeout_seconds", 180)
        if type(self.receipt_timeout) is not int or not 30 <= self.receipt_timeout <= 86400:
            raise ValueError("Receipt deadline must be between 30 seconds and 24 hours")
        self.worker_timeout = doc.get("worker_timeout_seconds", 1800)
        if type(self.worker_timeout) is not int or not 30 <= self.worker_timeout <= 86400:
            raise ValueError("Worker deadline must be between 30 seconds and 24 hours")
        self.root = (config.parent / doc["state"]).resolve()
        projects = doc["projects"]
        self.projects = {project["id"]: project for project in projects}
        if len(self.projects) != len(projects):
            raise ValueError("Duplicate project ID")
        routes = {conversation_identity(project["conversation_url"])[1] for project in projects}
        for project in projects:
            if "chatgpt_project_url" in project:
                expected = chatgpt_project_identity(project["chatgpt_project_url"])
                if conversation_identity(project["conversation_url"])[0] != expected:
                    raise ValueError("The review conversation must belong to the selected ChatGPT Project")
            if "backup_conversation_url" not in project:
                continue
            backup_project, backup_id = conversation_identity(project["backup_conversation_url"])
            original_project, _ = conversation_identity(project["conversation_url"])
            if backup_project is None or backup_project != original_project or backup_id in routes:
                raise ValueError("Backup chat must be unique and in the same ChatGPT project")
            routes.add(backup_id)
        self.checkouts = {identifier: (config.parent / value["checkout"]).resolve()
                          for identifier, value in self.projects.items()}
        if len(set(self.checkouts.values())) != len(self.projects):
            raise ValueError("Each pilot project must have its own checkout")
        if any(self.root.is_relative_to(path) or path.is_relative_to(self.root) for path in self.checkouts.values()):
            raise ValueError("Pilot state and checkouts must be separate")
        self.router = ReviewRouter(self.root / "reviews.sqlite3")
        self.github = GitHubReader()
        self.handovers = HandoverService(self.root, self.router)
        def prompt_for(review):
            return self.reader(review.project_id).review_prompt(
                review, self.projects[review.project_id]["evidence_root"])

        browser = doc.get("review_browser") or os.environ.get("AUTODEV_REVIEW_BROWSER")
        self.browser_review = None
        if browser:
            profile = Path(os.environ.get("LOCALAPPDATA", self.root)) / "AutoDev-Browser-Test-Profile"
            self.browser_review = BrowserReview(profile, browser, prompt_for)
        self.desktop = self.browser_review or WindowsDesktop(prompt_for, backup_chat_name=self.router.backup_chat_name)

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
            self.router.register(identifier, *identity, brief_before_start=project.get("brief_before_start") is True)

    def queue(self, project_id: str, task_id: str, commit: str):
        project = self.projects[project_id]
        evidence = Evidence(project["repository"], project["branch"], self.checkouts[project_id],
                            project["evidence_root"])
        return asdict(evidence.enqueue(self.router, self.github, project_id, task_id, commit))

    def poll(self) -> dict:
        processed = []
        errors = {}
        overdue = []
        binding_repairs = []
        for review in self.router.awaiting_receipts():
            try:
                reader = self.reader(review.project_id)
                receipt = reader.find(self.github, review)
                if receipt and self.router.record_receipt(receipt):
                    processed.append({"project": review.project_id, "task": review.task_id,
                                      "receipt": receipt.receipt_id, "verdict": receipt.verdict})
            except TruncatedReceiptBinding as exc:
                errors[review.project_id] = str(exc)
                outcome = self._request_binding_repair(review, reader, exc.comment_id)
                if outcome:
                    binding_repairs.append({"project": review.project_id, "task": review.task_id,
                                            "receipt": exc.comment_id, "delivery": outcome.value})
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                errors[review.project_id] = str(exc)
            if self.router.flag_expired_receipt(review.request_id, self.receipt_timeout):
                overdue.append({"project": review.project_id, "task": review.task_id,
                                "request": review.request_id, "action": "reconcile_delivery"})
        handovers = []
        for pending in self.router.awaiting_handovers():
            try:
                if self.handovers.acknowledge(pending, self.reader(pending.project_id), self.github):
                    handovers.append({"project": pending.project_id, "generation": pending.next_generation})
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                errors[pending.project_id] = str(exc)
        managed = self.router.backup_chat_candidates()
        for active_chat in managed:
            key = active_chat["project_id"]
            if key not in self.projects:
                continue
            try:
                pool = active_chat["pool"]
                if not pool["full"]:
                    with desktop_lock(self.router.lock_path):
                        if not self.desktop.conversation_full(active_chat["conversation_url"]):
                            continue
                        if not self.router.mark_chat_full(key, active_chat["generation"]):
                            continue
                if pool["available"]:
                    handover = self.handovers.prepare(
                        self.projects[key], pool["available"][0]["url"], from_chat_pool=True)
                    if handover:
                        handovers.append({"project": key, "generation": handover.next_generation,
                                          "state": "backup_prepared"})
            except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                errors[key] = str(exc)
        managed_keys = {chat["project_id"] for chat in managed}
        rollover_projects = [
            p for p in self.projects.values()
            if p["id"] not in managed_keys and (p.get("backup_conversation_url") or p.get("chatgpt_project_url"))
        ]
        active = {row["project_id"]: row for row in self.router.status()} if rollover_projects else {}
        for project in rollover_projects:
            key = project["id"]
            if key not in active or not self.router.needs_backup_handover(key):
                continue
            try:
                backup = project.get("backup_conversation_url")
                if backup is None or self.router.has_conversation_binding(key, backup):
                    backup = (self._create_rollover_chat(project, active[key])
                              if not self.browser_review and project.get("chatgpt_project_url") else None)
                if backup and (handover := self.handovers.prepare(project, backup, overdue_only=True)):
                    handovers.append({"project": key, "generation": handover.next_generation,
                                      "state": "backup_prepared"})
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                errors[key] = str(exc)
        result = {"receipts": processed, "errors": errors, "handovers": handovers}
        if overdue:
            result["receipt_deadlines"] = overdue
        if binding_repairs:
            result["receipt_binding_repairs"] = binding_repairs
        return result

    def _create_rollover_chat(self, project, active):
        key, generation = project["id"], active["generation"]
        saved = self.router.created_chat(key, generation)
        if saved:
            return saved
        with desktop_lock(self.router.lock_path):
            if not self.desktop.conversation_full(active["conversation_url"]):
                return None
            if not self.router.reserve_chat_creation(key, generation):
                raise RuntimeError("Chat creation was already attempted. Verify the new chat before retrying.")
            name = project.get("chatgpt_project_name")
            options = {"project_name": name} if name else {}
            new_chat = self.desktop.create_project_chat(
                project["chatgpt_project_url"], active["conversation_url"], **options)
            self.router.remember_created_chat(key, generation, new_chat)
            return new_chat

    def _request_binding_repair(self, review, reader, comment_id):
        with desktop_lock(self.router.lock_path):
            if not self.router.reserve_receipt_binding_repair(review):
                return None
            # Reservation is durable. Ambiguous delivery does not get replayed.
            try:
                return self.desktop.send_text(review.conversation_url, reader.binding_repair_prompt(review, comment_id))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                return Delivery.UNCERTAIN

    def _open_backup_ready(self, conversation_url: str) -> bool:
        return self.desktop.inspect(conversation_url) == Delivery.SUBMITTED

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
            dynamic = project.get("allow_dynamic_readonly_corrections", False)
            code_corrections = project.get("allow_dynamic_code_corrections", False)
            if type(dynamic) is not bool or type(code_corrections) is not bool:
                raise ValueError("Dynamic corrections require explicit boolean policies")
            plan = StandingPlan(project["approved_readonly_plan"], dynamic_corrections=dynamic,
                                code_corrections=code_corrections)
            for entry in plan.entries.values():
                self._publication_paths(project, entry)
            policy = {field: project.get(field) for field in (
                "repository", "branch", "evidence_root", "receipts", "publish_worker_answer",
                "publish_changes", "approved_code_paths", "approved_checks",
            )}
            policy.update({field: project["opencode"].get(field) for field in ("provider", "credential_profile")})
            if dynamic:
                policy["allow_dynamic_readonly_corrections"] = True
            if code_corrections:
                policy["allow_dynamic_code_corrections"] = True
            if project.get("required_source_paths"):
                policy["required_source_paths"] = project["required_source_paths"]
            binding = json.dumps([plan.digest, policy], sort_keys=True)
            self.router.register_standing_plan(key, hashlib.sha256(binding.encode()).hexdigest())
            plans[key] = plan
        try:
            if plans:
                with desktop_lock(self.root / "worker-batch.lock"):
                    self._watch(interval, max_workers, plans, stop)
            else:
                self._watch(interval, max_workers, plans, stop)
        finally:
            if self.browser_review:
                self.browser_review.close()

    def _watch(self, interval: int, max_workers: int, plans: dict, stop: Event | None) -> None:
        external_stop = stop is not None
        stop = stop if stop is not None else Event()
        output = Lock()
        review_ready = Event()
        ready = {key: Event() for key in plans}

        def report(event: dict) -> None:
            if state := event.get("standing_plan"):
                event = {**event, "standing_plan": self._journal_dispatch(state)}
            with output:
                print(json.dumps(event), flush=True)

        def watch_receipts() -> None:
            heartbeat = self.root / "receipt-heartbeat.json"
            errors_since = read_json(heartbeat, {}).get("errors_since")
            while not stop.is_set():
                try:
                    event = self.poll()
                except (OSError, sqlite3.Error) as exc:
                    event = {"receipt_poll_error": str(exc)}
                now = utc_now()
                errors = bool(event.get("errors") or event.get("receipt_poll_error"))
                errors_since = (errors_since or now) if errors else None
                atomic_write_json(heartbeat, {
                    "observed_at": now, "errors": errors, "errors_since": errors_since,
                    "last_receipt_count": len(event.get("receipts", [])),
                })
                if any(event.values()):
                    report(event)
                for receipt in event.get("receipts", []):
                    if receipt["project"] in ready:
                        ready[receipt["project"]].set()
                stop.wait(interval)

        receipts = Thread(target=watch_receipts, name="autodev-receipts", daemon=True)
        receipts.start()
        slots = Semaphore(max_workers)
        workers = [
            Thread(target=self._watch_plan, args=(key, plan, slots, stop, report, ready[key], review_ready),
                   name=f"autodev-plan-{key}")
            for key, plan in plans.items()
        ]
        for worker in workers:
            worker.start()
        try:
            while not stop.is_set():
                try:
                    if not receipts.is_alive():
                        raise sqlite3.OperationalError("Receipt worker exited unexpectedly")
                    atomic_write_json(self.root / "relay-heartbeat.json", {"observed_at": utc_now()})
                    with desktop_lock(self.router.lock_path):
                        ready_check = None if self.browser_review else self._open_backup_ready
                        handover = self.router.claim_handover(backup_ready=ready_check)
                        if handover:
                            outcome = Delivery.UNCERTAIN
                            try:
                                require_open = bool(ready_check and self.router.backup_chat_name(
                                    handover.project_id, handover.conversation_url))
                                outcome = self.handovers.submit(
                                    handover, self.reader(handover.project_id), self.desktop, require_open=require_open)
                            finally:
                                self.router.finish_handover_send(handover, outcome)
                            report({"handover": {"project": handover.project_id, "state": outcome.value}})
                    request = self.router.pump_one(self.desktop)
                except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    if not receipts.is_alive():
                        return
                    report({"submission_error": str(exc)})
                else:
                    if request:
                        report({"attempted": {"project": request.project_id, "task": request.task_id,
                                              "request": request.request_id,
                                              "state": self.router.review_state(request.request_id)}})
                        continue
                if stop.is_set():
                    break
                if plans or external_stop:
                    review_ready.wait(3)
                    review_ready.clear()
                else:
                    time.sleep(3)
        finally:
            stop.set()
            for event in ready.values():
                event.set()
            for worker in workers:
                worker.join()

    def _journal_dispatch(self, state: dict) -> dict:
        state = {**state, "observed_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                 "event_id": uuid4().hex}
        if state.get("reason"):
            state["reason"] = redact_secrets(state["reason"])[:500]
        path = self.root / "dispatch" / f"{state['project']}.json"
        outbox = path.parent / "pending" / path.name
        unsaved = json.loads(outbox.read_bytes()) if outbox.is_file() else []
        unsaved.append(state)
        try:
            for pending in unsaved:
                self.router.record_dispatch(
                    pending["project"], pending["state"], task_id=pending.get("task"),
                    reason=pending.get("reason"), retry_at=pending.get("retry_at"),
                    observed_at=pending["observed_at"], event_id=pending["event_id"],
                )
        except sqlite3.Error:
            atomic_write_json(outbox, unsaved)
            state = {**state, "history_pending": True}
        else:
            outbox.unlink(missing_ok=True)
        atomic_write_json(path, state)
        return state

    def _watch_plan(self, key, plan, slots, stop, report, ready, review_ready):
        for attempt in range(4):
            if stop.is_set():
                return
            try:
                self._serve_plan(key, plan, slots, stop, report, ready, review_ready)
                return
            except (Exception, SystemExit) as exc:
                if stop.is_set():
                    return
                failure = type(exc).__name__
                if attempt == 3:
                    report({"standing_plan": {"project": key, "state": "blocked",
                                              "reason": f"Scheduler restart limit reached ({failure})"}})
                    return
                delay = 2 ** (attempt + 1)
                report({"standing_plan": {"project": key, "state": "scheduler_retry",
                                          "reason": f"Scheduler exited unexpectedly ({failure})",
                                          "retry_at": time.time() + delay}})
                stop.wait(delay)

    def _serve_plan(self, key, plan, slots, stop, report, ready, review_ready):
        def mode(project):
            if stop.is_set():
                return ProjectMode.STOPPED
            current, handover, _ = self.router.dispatch_snapshot(project)
            return ProjectMode.PAUSED if handover and current == ProjectMode.RUNNING else current

        def worker_started(task, _model):
            report({"standing_plan": {"project": key, "task": task.task_id, "state": "running"}})

        runner = WorkerRunner(self.root / "workers", timeout=self.worker_timeout,
                              mode=mode, stop_generation=self.router.stop_generation,
                              on_worker_start=worker_started)
        reported = None
        database_waits = 0
        active_task = None
        while not stop.is_set():
            try:
                entry, reason = plan.next_task(self.router, key)
                if entry is None:
                    if reason != reported:
                        state = {"project": key, "task": active_task, "state": reason}
                        if reason == "plan_complete":
                            state["completion"] = plan.completion_summary(self.router, key)
                        report({"standing_plan": state})
                        reported = reason
                    if reason == "plan_complete":
                        return
                    ready.wait(3)
                    ready.clear()
                    continue
                active_task = entry["task_id"]
                if not slots.acquire(timeout=3):
                    if reported != "worker_capacity_wait":
                        report({"standing_plan": {"project": key, "task": active_task,
                                                  "state": "worker_capacity_wait"}})
                        reported = "worker_capacity_wait"
                    continue
                try:
                    current, _ = plan.next_task(self.router, key)
                    if current != entry or stop.is_set():
                        continue
                    blocker = resource_blocker(self.root, self.checkouts[key], self.resources)
                    if blocker:
                        if reported != blocker:
                            report({"standing_plan": {"project": key, "task": active_task, "state": blocker}})
                            reported = blocker
                        # Release capacity before waiting so another checkout can run.
                        result = None
                    else:
                        job = {**entry, "publish_readonly": True, "publish_worker_answer": True,
                               "require_worker_report": True}
                        task, models, publisher = self._worker_job(key, job, standing=True)
                        report({"standing_plan": {"project": key, "task": task.task_id, "state": "dispatching"}})
                        result = runner.execute(task, models, publish=publisher)
                        if result.status in DIAGNOSIS_STATES and (
                                result.reason != "operator_stop_needs_reconciliation"):
                            self._queue_diagnosis(result)
                    database_waits = 0
                finally:
                    slots.release()
                if result is None:
                    stop.wait(5)
                    continue
                report({"standing_plan": {"project": key, "task": task.task_id, "state": result.status,
                                          "reason": result.reason, "retry_at": result.retry_at}})
                reported = None
                if (result.status == "review_queued" or result.status in DIAGNOSIS_STATES) and (
                        result.reason != "operator_stop_needs_reconciliation"):
                    review_ready.set()
                    continue
                if result.status in {"provider_wait", "publication_wait", "worker_recovery_wait"} and result.retry_at is not None:
                    stop.wait(max(0, result.retry_at - time.time()))
                    continue
                if result.reason in {"project_not_running", "project_scheduling_paused"}:
                    stop.wait(3)
                    continue
                return
            except sqlite3.OperationalError as exc:
                database_waits += 1
                if (getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        and database_waits <= 3):
                    delay = 2 ** database_waits
                    report({"standing_plan": {"project": key, "task": active_task, "state": "database_retry",
                                              "reason": "database_busy", "retry_at": time.time() + delay}})
                    stop.wait(delay)
                    continue
                report({"standing_plan": {"project": key, "task": active_task, "state": "blocked", "reason": str(exc)}})
                return
            except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                report({"standing_plan": {"project": key, "task": active_task, "state": "blocked", "reason": str(exc)}})
                return

    def _queue_diagnosis(self, result):
        task = result.task
        reason = result.reason or result.status
        outcome = result.status.upper()
        if result.status == "interrupted" and "timed out" in reason.lower():
            outcome = "TIMEOUT"
            # The worker's local logs retain the detailed startup stage and model.
            reason = "OpenCode exceeded its execution deadline."
        elif result.status == "interrupted":
            outcome = "TIMEOUT" if "timeout" in reason else "INTERRUPTED"
        else:
            # Only locally generated status codes or numeric process exits may cross to ChatGPT.
            if not re.fullmatch(r"OpenCode exit code -?[0-9]+", reason) and reason not in {
                "worker_report_missing", "worker_launch_failed", "publication_evidence_incomplete",
                "worker_crash_needs_reconciliation",
            }:
                reason = outcome
        notice = json.dumps({"outcome": outcome, "reason": reason,
                             "detail": result.detail,
                             "objective": redact_secrets(task.objective)[:3000],
                             "acceptance_criteria": [redact_secrets(item) for item in task.acceptance_criteria][:20],
                             "raw_worker_logs": "retained locally, not sent"}, sort_keys=True)
        return self.router.enqueue(task.project_id, task.task_id, task.repository, "", failure=notice)

    @staticmethod
    def _publication_paths(project: dict, job: dict) -> tuple[str, ...]:
        allowed = project.get("approved_code_paths", [])
        requested = job.get("publish_paths", [])
        if (not isinstance(allowed, list) or not isinstance(requested, list)
                or any(not isinstance(path, str) or _safe_path(path) != path for path in allowed + requested)):
            raise ValueError("Publication paths must be exact relative file names")
        if requested and (project.get("publish_changes") is not True or not set(requested).issubset(allowed)):
            raise ValueError("The job requests code publication outside the approved project policy")
        if requested and project.get("allow_dynamic_code_corrections") is True:
            reserved = project["evidence_root"].casefold()
            if (not project.get("approved_checks") or any(
                    not re.fullmatch(r"[A-Za-z0-9_. /-]+", path)
                    or ".git" in path.casefold().split("/")
                    or path.casefold() == reserved or path.casefold().startswith(reserved + "/")
                    for path in requested)):
                raise ValueError("Automated code correction needs literal source paths and approved checks")
        return tuple(sorted(set(requested)))

    def _worker_job(self, key: str, job: dict, *, standing: bool = False):
        project = self.projects[key]
        required = project.get("required_source_paths", [])
        if (not isinstance(required, list) or any(not isinstance(path, str) or _safe_path(path) != path
                                                  for path in required)):
            raise ValueError("Required source paths must be exact project-relative file names")
        config = project["opencode"]
        publish_evidence = project.get("publish_readonly") is True and job.get("publish_readonly") is True
        paths = self._publication_paths(project, job)
        if paths and not publish_evidence:
            raise ValueError("Code publication requires evidence publication")
        checks = project.get("approved_checks", []) if paths else []
        if (not isinstance(checks, list) or any(not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or not arg for arg in command) for command in checks)):
            raise ValueError("Approved checks must be argument arrays")
        repair_paths = paths if standing and project.get("allow_dynamic_code_corrections") is True else ()
        carry_from = job.get("carry_from") if standing else None
        if carry_from and not repair_paths:
            raise ValueError("Carrying edits requires approved code correction")
        task = WorkerTask(key, job["task_id"], self.checkouts[key], project["repository"],
                          project["branch"], job["objective"], tuple(job.get("acceptance_criteria", [])),
                          tuple(required), repair_paths, carry_from, paths)
        include_answer = (publish_evidence and project.get("publish_worker_answer") is True
                          and job.get("publish_worker_answer") is True)
        require_report = job.get("require_worker_report") is True
        preferences = model_preferences(self.root, key, defaults=project.get("initial_model_preferences"))
        model_settings = dict(config["settings"])
        rankings = preferences["rankings"]
        ranking = rankings.get(job.get("model_task_id", job["task_id"]), rankings.get(""))
        if ranking:
            model_settings["model_preferred"] = ranking
        if preferences["ollama_fallback"]:
            model_settings["ollama_fallback"] = True
        models = OpenCodeModels(self.root / "model-health", config["provider"], config["credential_profile"],
                                {**model_settings, "capture_worker_answer": include_answer or require_report,
                                 "require_worker_report": require_report,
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
            runner = WorkerRunner(self.root / "workers", timeout=self.worker_timeout, mode=self.router.project_mode,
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
