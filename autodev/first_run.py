"""Automatic first-run verification in a disposable checkout and review queue."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Event
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from . import ollama_models, phone_alerts
from .desktop import WindowsDesktop
from .github import GitHubReader, TransientGitHubError, _repository
from .model_failover import ProviderUnavailable, atomic_write_json, read_json, safe_message, utc_now
from .opencode_models import OpenCodeModels, model_preferences
from .publication import publish_readonly
from .routing import COMMIT, ProjectMode, ReviewRouter, conversation_identity
from .sandbox_review import checkout_evidence, find_opencode, preflight_reader
from .worker import WorkerRunner, WorkerTask, _git

STATE = "first-run-verification"
FIXTURE = "first-run-sandbox.json"
BINDING = "installation-chat.json"
PROJECT = "installation-verification"
TASK = "INSTALL-CHECK"
FILE = "RECOVERY_TEST.txt"
LINE = "DRAFT"
LEGACY_WORKER_FAILURE = "OpenCode did not demonstrate the exact fixture read and an unchanged checkout."
ANSWER_MISMATCH = "OpenCode's first answer line did not match the expected fixture line."
LEGACY_OBJECTIVE = f"Use the read tool to read only {FILE}. Reply with its exact single line. Do not edit files."
LEGACY_CRITERIA = (f"The report contains the exact line {LINE} and the checkout is unchanged.",)
OBJECTIVE = f"Use the read tool to read only {FILE} and briefly report what you found. Do not edit files."
CRITERIA = (f"A successful read of only {FILE} is recorded, the pinned fixture contains {LINE}, "
            "and the checkout is unchanged.",)
STEPS = ("opencode", "chatgpt", "telegram", "ollama")
EXPECTED_ERRORS = (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError)


def validate_fixture(fixture: dict) -> None:
    if not isinstance(fixture, dict) or set(fixture) != {
        "repository", "branch", "seed_commit", "issue", "preflight_comment", "preflight_author"
    }:
        raise ValueError("Installation verification requires a dedicated GitHub sandbox fixture.")
    _repository(fixture["repository"])
    if (not isinstance(fixture["branch"], str) or fixture["branch"].casefold() in {"main", "master"}
            or not isinstance(fixture["seed_commit"], str) or not COMMIT.fullmatch(fixture["seed_commit"])
            or any(type(fixture[key]) is not int or fixture[key] <= 0
                   for key in ("issue", "preflight_comment", "preflight_author"))):
        raise ValueError("Invalid installation sandbox branch, seed commit, or receipt identity.")


def status(data: Path) -> dict | None:
    record = read_json(data / STATE / "status.json")
    if record is None:
        return None
    return {"complete": record["complete"], "checks": record["checks"]}


def link(data: Path, url: str) -> None:
    if not isinstance(url, str):
        raise ValueError("Enter the ChatGPT conversation link.")
    url = url.strip()
    conversation_identity(url)
    if (data / BINDING).exists():
        raise ValueError("The installation chat is already linked.")
    atomic_write_json(data / BINDING, {"conversation_url": url})


@dataclass
class Verification:
    data: Path
    fixture: dict | None
    stop: Event

    def run(self, config: Path) -> None:
        self.root = self.data / STATE
        self.report = self.root / "status.json"
        self.record = read_json(self.report, {})
        worker_check = self.record.get("checks", {}).get("opencode", {})
        retry_worker_validation = (self.record.get("complete") and worker_check.get("state") == "failed"
                                   and worker_check.get("detail") in {LEGACY_WORKER_FAILURE, ANSWER_MISMATCH})
        if self.record.get("complete") and not retry_worker_validation:
            return
        settings = json.loads(config.read_bytes())
        binding = read_json(self.data / BINDING)
        project = next((p for p in settings["projects"] if not p.get("brief_before_start")), None)
        if binding:
            project = next((row for row in settings["projects"]
                            if row["conversation_url"] == binding["conversation_url"]), None)
            if project is None:
                project = {"id": PROJECT, "conversation_url": binding["conversation_url"]}
        if project is None:
            return
        if not self.record:
            self.record = {"run": uuid4().hex, "conversation_url": project["conversation_url"], "complete": False,
                           "checks": {key: {"state": "pending"} for key in STEPS}}
            atomic_write_json(self.report, self.record)
        elif self.record["conversation_url"] != project["conversation_url"]:
            for key in STEPS:
                self.update(key, "unavailable", "The linked project changed during verification.")
            self.finish()
            return
        if retry_worker_validation:
            # The prior validator stopped before publication. The runner can reuse the saved answer.
            self.record["complete"] = False
            self.record.pop("completed_at", None)
            for key in ("opencode", "chatgpt"):
                self.record["checks"][key] = {"state": "pending"}
            atomic_write_json(self.report, self.record)
        live_state = (config.parent / settings["state"]).resolve()
        live_repositories = {
            name.lower() for row in settings["projects"]
            for name in (row["repository"], row.get("receipts", {}).get("repository", ""))
        }
        config = project.get("opencode") or {}
        self.check_phone()
        if not self.stop.is_set():
            try:
                self.check_worker_and_receipt(project, config, live_state, live_repositories)
            except EXPECTED_ERRORS as exc:
                if not self.stop.is_set():
                    checks = self.record["checks"]
                    key = "chatgpt" if checks["opencode"]["state"] == "passed" else "opencode"
                    self.update(key, "failed", safe_message(exc))
                    if key == "opencode":
                        self.update("chatgpt", "unavailable", "No verified worker evidence was available.")
        if not self.stop.is_set():
            try:
                self.check_ollama(config.get("settings", {}), model_preferences(
                    live_state, project["id"], defaults=project.get("initial_model_preferences")))
            except EXPECTED_ERRORS as exc:
                self.update("ollama", "failed", safe_message(exc))
            self.finish()

    def update(self, key: str, state: str, detail: str = "", *, waiting_for_receipt: bool = False) -> None:
        self.record["checks"][key] = {"state": state, "detail": detail, "updated_at": utc_now(),
                                      "waiting_for_receipt": waiting_for_receipt}
        atomic_write_json(self.report, self.record)

    def finish(self) -> None:
        self.record.update(complete=True, completed_at=utc_now())
        atomic_write_json(self.report, self.record)

    def check_phone(self) -> None:
        state = self.record["checks"]["telegram"]["state"]
        if state == "running":
            self.update("telegram", "unavailable", "Delivery could not be verified after a restart.")
            return
        if state != "pending" or self.stop.is_set():
            return
        self.update("telegram", "running")
        try:
            sent = phone_alerts.test_saved_telegram(self.data)
        except EXPECTED_ERRORS as exc:
            self.update("telegram", "failed", safe_message(exc))
        else:
            self.update("telegram", "passed" if sent else "unavailable",
                        "Telegram accepted the setup test." if sent else "Telegram is not paired.")

    def check_ollama(self, settings: dict, preferences: dict) -> None:
        if self.record["checks"]["ollama"]["state"] not in {"pending", "running"}:
            return
        if not (settings.get("ollama_fallback") is True or preferences["ollama_fallback"]):
            self.update("ollama", "unavailable", "Ollama fallback is not configured.")
            return
        self.update("ollama", "running")
        try:
            ranking = preferences["rankings"].get("", settings.get("model_preferred", []))
            name = ollama_models.test_generation(ranking)
        except ProviderUnavailable:
            self.update("ollama", "unavailable", "No compatible local Ollama model is available.")
        except EXPECTED_ERRORS as exc:
            self.update("ollama", "failed", safe_message(exc))
        else:
            self.update("ollama", "passed", f"{name} generated a response locally.")

    def check_worker_and_receipt(self, project: dict, config: dict, live_state: Path,
                                 live_repositories: set[str]) -> None:
        checks = self.record["checks"]
        if checks["chatgpt"]["state"] in {"passed", "failed", "unavailable"}:
            return
        branch = "autodev-install-" + self.record["run"]
        checkout = self.root / "checkout"
        fixture = self.fixture if "sandbox_failure" not in self.record else None
        repository = "autodev/install-fixture"
        if fixture is not None:
            try:
                validate_fixture(fixture)
                if fixture["repository"].lower() in live_repositories:
                    raise ValueError("Installation verification requires a GitHub repository separate from live work.")
                prepare_checkout(checkout, fixture, branch)
                repository = fixture["repository"].lower()
            except EXPECTED_ERRORS as exc:
                if checkout.exists():
                    raise
                self.record["sandbox_failure"] = safe_message(exc)
                atomic_write_json(self.report, self.record)
                fixture = None
        if fixture is None:
            prepare_checkout(checkout, None, branch)
        workers = self.root / "workers"
        checkpoint = read_json(workers / PROJECT / TASK / "checkpoint.json", {})
        # A saved task must keep the instruction and criteria bound to its evidence.
        legacy = checkpoint.get("identity", {}).get("objective") == LEGACY_OBJECTIVE
        objective, criteria = (LEGACY_OBJECTIVE, LEGACY_CRITERIA) if legacy else (OBJECTIVE, CRITERIA)
        task = WorkerTask(PROJECT, TASK, checkout, repository, branch, objective, criteria, (FILE,))
        if not config:
            config = {"provider": "opencode", "credential_profile": "installation",
                      "settings": {"opencode_executable": str(find_opencode({}))}}
        options = {**config["settings"], "opencode_readonly": True, "opencode_read_paths": [FILE],
                   "capture_worker_answer": True, "require_worker_report": True, "ollama_fallback": False}
        models = OpenCodeModels(live_state / "model-health", config["provider"], config["credential_profile"], options)
        runner = WorkerRunner(workers, timeout=90, model_attempts=2,
                              mode=lambda _: ProjectMode.STOPPED if self.stop.is_set() else ProjectMode.RUNNING)
        evidence = router = reader = github = None

        def prepare_review(completed, folder):
            nonlocal evidence, router, reader, github
            self.validate_worker(completed, folder, fixture["seed_commit"] if fixture else None)
            if fixture is None:
                return
            self.update("chatgpt", "running", "Publishing sandbox evidence for independent review.")
            github = GitHubReader()
            reader = preflight_reader(github, fixture)
            router = ReviewRouter(self.root / "reviews.sqlite3")
            prior = router.status()
            if not prior:
                router.register(PROJECT, "AutoDev installation verification", repository,
                                project["conversation_url"], reader.source)
            elif (prior[0]["conversation_url"] != project["conversation_url"]
                  or prior[0]["receipt_source"] != reader.source):
                raise ValueError("The review binding changed during installation verification.")
            ensure_branch(checkout, branch)
            evidence = publish_readonly(completed, folder, "exchange", router, github, include_answer=True)

        self.update("opencode", "running")
        deadline = time.monotonic() + 150
        while not self.stop.is_set():
            result = runner.execute(task, models, publish=prepare_review)
            if result.status == "review_queued":
                break
            wait = (result.retry_at or 0) - time.time()
            retryable = result.status in {"provider_wait", "publication_wait", "worker_recovery_wait"}
            if retryable and 0 < wait < deadline - time.monotonic():
                self.stop.wait(wait)
                continue
            if self.stop.is_set():
                return
            raise ValueError(result.reason or f"OpenCode check ended in {result.status}.")
        if self.stop.is_set():
            return
        if evidence is None:
            self.update("chatgpt", "unavailable", self.record.get(
                "sandbox_failure", "This build has no dedicated GitHub verification sandbox."))
            return
        self.check_receipt(router, reader, github, evidence)

    def validate_worker(self, task, folder, seed_commit=None):
        checkpoint = json.loads((folder / "checkpoint.json").read_bytes())
        reads = checkpoint.get("read_observations", {}).get("completed_reads", {})
        if set(reads) != {FILE} or not reads[FILE]:
            raise ValueError("AutoDev could not verify that OpenCode read only the test fixture.")
        baseline = checkpoint["identity"]["baseline"]
        if (seed_commit is not None and baseline != seed_commit) or _git(task.checkout, "rev-parse", "HEAD") != baseline:
            raise ValueError("The installation test checkout moved from its original revision.")
        if _git(task.checkout, "status", "--porcelain"):
            raise ValueError("The installation test checkout contains changes.")
        if _git(task.checkout, "show", f"HEAD:{FILE}") != LINE:
            raise ValueError("The installation test checkout has unexpected fixture content.")
        self.update("opencode", "passed", "Verified the recorded fixture read and the unchanged checkout.")

    def check_receipt(self, router, reader, github, evidence):
        desktop = WindowsDesktop(lambda review: (
            f"For this installation check, verify the recorded successful read of only {FILE}, the pinned "
            f"file content {LINE}, and the absence of source changes. Use the recorded read and pinned file "
            "as evidence. The worker's reply format is optional, including for older saved checks. "
            + reader.review_prompt(review, "exchange")
        ))
        deadline = time.monotonic() + 150
        self.update("chatgpt", "running", "Waiting for the linked ChatGPT chat and its verified GitHub receipt.",
                    waiting_for_receipt=True)
        while not self.stop.is_set() and time.monotonic() < deadline:
            state = router.review_state(evidence.request_id)
            if state == "reviewed":
                _, _, tasks = router.dispatch_snapshot(PROJECT)
                receipt = tasks[TASK]
                verdict = receipt["verdict"]
                self.update("chatgpt", "passed" if verdict == "pass" else "failed",
                            f"Verified GitHub receipt {receipt['receipt_id']} with verdict {verdict}.")
                return
            if state in {"queued", "blocked"}:
                router.pump_one(desktop)
            else:
                try:
                    receipt = reader.find(github, evidence)
                    if receipt:
                        router.record_receipt(receipt)
                        continue
                except TransientGitHubError:
                    pass
            self.stop.wait(5)
        if not self.stop.is_set():
            self.update("chatgpt", "failed", "No matching GitHub receipt was verified before the setup deadline.")


def prepare_checkout(checkout: Path, fixture: dict | None, branch: str) -> None:
    if not checkout.exists():
        with TemporaryDirectory(dir=checkout.parent) as temp:
            work = Path(temp) / "checkout"
            if fixture:
                checkout_evidence(fixture, work)
                try:
                    _git(work, "merge-base", "--is-ancestor", fixture["seed_commit"], "HEAD")
                except subprocess.CalledProcessError:
                    raise ValueError("The verification sandbox branch does not contain its pinned seed commit.") from None
                _git(work, "switch", "-c", branch, fixture["seed_commit"])
            else:
                work.mkdir()
                _git(work, "init", "-b", branch)
                _git(work, "remote", "add", "origin", "https://github.com/autodev/install-fixture.git")
                (work / FILE).write_text(LINE + "\n", encoding="utf-8")
                _git(work, "add", "--", FILE)
                _git(work, "-c", "user.name=AutoDev", "-c", "user.email=autodev@localhost",
                     "commit", "-m", "Installation verification fixture")
            if _git(work, "show", f"HEAD:{FILE}") != LINE:
                raise ValueError("The installation sandbox has the wrong fixture content.")
            work.replace(checkout)


def ensure_branch(checkout: Path, branch: str) -> None:
    git = ["git", "-C", str(checkout), "-c", "credential.helper=",
           "-c", "credential.helper=!gh auth git-credential"]
    ref = f"refs/heads/{branch}"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    lookup = subprocess.run([*git, "ls-remote", "--exit-code", "origin", ref],
                            capture_output=True, timeout=25, env=env)
    if lookup.returncode == 2:
        subprocess.run([*git, "push", "origin", f"HEAD:{ref}"], check=True,
                       capture_output=True, timeout=45, env=env)
    else:
        lookup.check_returncode()
