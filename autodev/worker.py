"""Bounded OpenCode worker execution in explicitly configured pilot checkouts."""

from collections.abc import Callable
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile
import time
from typing import Iterable
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from . import model_failover as upstream
from . import ollama_models as ollama
from .github import MAX_FILE, TransientGitHubError
from .opencode_models import FREE_LIMIT_MESSAGE, OpenCodeModels
from .process_identity import process_identity, stop_expired_worker
from .routing import ProjectMode, REPOSITORY, TASK, desktop_lock


FREE_LIMIT_RECORD = re.compile(
    rb'(?m)^timestamp=[^\r\n]*\blevel=ERROR\b[^\r\n]*\bmessage="stream error"'
    rb'[^\r\n]*\bproviderID=opencode\b[^\r\n]*\berror\.error="AI_(?:APICall|Retry)Error:'
    rb'[^\r\n]*\bFree usage limit reached\.'
)
WORKER_ANSWER = "worker_answer.txt"
MAX_ANSWER_BYTES = 16384
MAX_ANSWER_LOG_BYTES = 4 * 1024 * 1024
PROGRESS_FILE = "worker-progress.json"
SAVED_EDITS = "saved-edits.zip"
SAVED_EDITS_LIMIT = 24 * 1024 * 1024


class WorkerProgress:
    """Recognize new text and successful tool activity in one OpenCode attempt."""

    def __init__(self, folder: Path, pid: int, offset: int) -> None:
        self.path = folder / PROGRESS_FILE
        self.pid = pid
        self.offset = offset
        self.tail = b""
        self.discarding = False
        self.recent = deque(maxlen=128)
        self.record()

    def record(self) -> None:
        try:
            upstream.atomic_write_json(self.path, {"pid": self.pid, "observed_at": upstream.utc_now()})
        except OSError:
            # A monitoring write must never stop the worker.
            pass

    def poll(self, stream) -> None:
        stream.seek(self.offset)
        chunk = stream.read(256 * 1024)
        self.offset += len(chunk)
        if self.discarding:
            _, newline, chunk = chunk.partition(b"\n")
            if not newline:
                return
            self.discarding = False
        *lines, self.tail = (self.tail + chunk).split(b"\n")
        if len(self.tail) > 65536:
            self.tail = b""
            self.discarding = True
        progress = False
        for line in lines:
            if len(line) > 65536:
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            part = event.get("part") if isinstance(event, dict) else None
            if not isinstance(part, dict):
                continue
            state = part.get("state")
            if (event.get("type") == "text" and isinstance(part.get("text"), str)
                    and part["text"].strip()):
                material = ("text", part["text"].strip())
            elif (event.get("type") == "tool_use" and isinstance(state, dict) and state.get("status") == "completed"
                  and isinstance(part.get("tool"), str)):
                material = (part["tool"], state.get("input"))
            else:
                continue
            try:
                digest = hashlib.sha256(json.dumps(material, sort_keys=True).encode("ascii")).digest()
            except (ValueError, RecursionError):
                continue
            if digest not in self.recent:
                self.recent.append(digest)
                progress = True
        if progress:
            self.record()


def _final_answer(payload: bytes) -> str | None:
    """Find the final completed OpenCode text step in one attempt's JSON stream."""
    if len(payload) > MAX_ANSWER_LOG_BYTES:
        return None
    active_step = None
    texts: dict[str, str] = {}
    answer = None
    for line in payload.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict) or not isinstance(part := event.get("part"), dict):
            continue
        session = event.get("sessionID")
        message = part.get("messageID")
        if not isinstance(session, str) or not session or session != part.get("sessionID"):
            continue
        if not isinstance(message, str) or not message:
            continue
        key = (session, message)
        kind = (event.get("type"), part.get("type"))
        if kind == ("step_start", "step-start"):
            active_step, texts, answer = key, {}, None
        elif key == active_step and kind == ("text", "text"):
            if isinstance(part.get("id"), str) and isinstance(part.get("text"), str):
                texts[part["id"]] = part["text"]
        elif key == active_step and kind == ("step_finish", "step-finish"):
            if part.get("reason") == "stop" and texts:
                answer = "\n".join(texts.values())
            active_step = None
    if not answer:
        return None
    clean = upstream.redact_secrets(upstream.ANSI_RE.sub("", answer))
    clean = "".join(char for char in clean if char.isprintable() or char in "\n\t").strip() + "\n"
    try:
        return clean if clean.strip() and len(clean.encode("utf-8")) <= MAX_ANSWER_BYTES else None
    except UnicodeEncodeError:
        return None


def _report_diagnostic(payload: bytes) -> str:
    if len(payload) > MAX_ANSWER_LOG_BYTES:
        return "Worker output exceeded the report capture limit."
    text_events = 0
    counts: Counter[tuple[str, str]] = Counter()
    tools = {"apply_patch", "bash", "edit", "glob", "grep", "list", "read", "write"}
    for line in payload.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict) or not isinstance(part := event.get("part"), dict):
            continue
        if event.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            text_events += 1
        if event.get("type") == "tool_use" and isinstance(state := part.get("state"), dict):
            name = part.get("tool")
            status = state.get("status")
            if isinstance(name, str) and name in tools and status in ("completed", "error"):
                error = state.get("error")
                if status == "error" and isinstance(error, str) and re.search(r"permission|not allowed|denied", error, re.I):
                    status = "permission error"
                counts[name, status] += 1
    summary = f"Worker emitted {text_events} nonempty text events."
    if counts:
        summary += " Tool outcomes: " + ", ".join(
            f"{name} {status} ({count})" for (name, status), count in sorted(counts.items())
        ) + "."
    return summary


def _restricted_read_files(checkout: Path, configured: list[str]) -> dict[str, Path]:
    if type(configured) is not list or not configured or len(configured) > 32:
        raise ValueError("Restricted reads require one to 32 exact repository paths")
    root = checkout.resolve()
    files = {}
    for name in configured:
        if (type(name) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", name)
                or any(part.casefold() in {".", "..", ".git"} for part in name.split("/"))):
            raise ValueError("Restricted reads require exact repository file paths")
        path = (root / name).resolve()
        if not path.is_relative_to(root) or path != root / name or not path.is_file():
            raise ValueError("A restricted read file is missing or resolves outside its approved location")
        files[name] = path
    return files


def _restricted_read_observations(payload: bytes, checkout: Path, files: dict[str, Path]) -> dict:
    if len(payload) > MAX_ANSWER_LOG_BYTES:
        raise WorkerScopeViolation("Restricted worker output exceeded the observation limit")
    completed = dict.fromkeys(files, 0)
    failed_calls = 0
    failed_reads = 0
    names = {path: name for name, path in files.items()}
    for line in payload.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if type(event) is not dict or event.get("type") != "tool_use":
            continue
        part = event.get("part")
        state = part.get("state") if isinstance(part, dict) else None
        if not isinstance(state, dict) or state.get("status") not in {"completed", "error"}:
            raise WorkerScopeViolation("Restricted worker reported an incomplete tool outcome")
        if state["status"] == "error":
            failed_calls += 1
            failed_reads += part.get("tool") == "read"
            continue
        parameters = state.get("input")
        file_path = parameters.get("filePath") if isinstance(parameters, dict) else None
        if part.get("tool") != "read" or not isinstance(file_path, str):
            raise WorkerScopeViolation("Restricted worker completed a tool call outside its read permissions")
        try:
            name = names.get((checkout / file_path).resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkerScopeViolation("Restricted worker reported an invalid read path") from exc
        if name is None:
            raise WorkerScopeViolation("Restricted worker read a file outside its approved set")
        completed[name] += 1
    return {"completed_reads": completed, "failed_reads": failed_reads, "failed_tool_calls": failed_calls}


@dataclass(frozen=True)
class WorkerTask:
    project_id: str
    task_id: str
    checkout: Path
    repository: str
    branch: str
    objective: str
    acceptance_criteria: tuple[str, ...] = ()
    required_source_paths: tuple[str, ...] = ()
    repair_paths: tuple[str, ...] = ()
    carry_from: str | None = None
    checkpoint_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerResult:
    task: WorkerTask
    status: str
    model: str | None
    reason: str | None = None
    retry_at: float | None = None
    detail: str | None = None


def _origin_repository(url: str) -> str:
    if url.startswith("git@github.com:"):
        return url.removeprefix("git@github.com:").removesuffix(".git").lower()
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.netloc.lower() == "github.com" and not parsed.query and not parsed.fragment:
        return parsed.path.lstrip("/").removesuffix(".git").lower()
    raise ValueError("Pilot checkout must use a GitHub origin")


def _git(path: Path, *args: str, strip: bool = True) -> str:
    output = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, encoding="utf-8",
        timeout=10, check=True,
    ).stdout
    return output.strip() if strip else output


def _check_checkout(task: WorkerTask, state: Path) -> Path:
    path = task.checkout.resolve()
    if state.is_relative_to(path) or path.is_relative_to(state):
        raise ValueError("Worker state and checkout must be separate")
    if not REPOSITORY.fullmatch(task.repository) or not task.objective.strip():
        raise ValueError("Worker needs a registered repository and objective")

    if Path(_git(path, "rev-parse", "--show-toplevel")).resolve() != path:
        raise ValueError("Worker checkout must be its Git worktree root")
    if _origin_repository(_git(path, "remote", "get-url", "origin")) != task.repository.lower():
        raise ValueError("Git origin does not match the registered repository")
    if _git(path, "symbolic-ref", "--short", "HEAD") != task.branch:
        raise ValueError("Worker checkout is on a different branch")
    for source in task.required_source_paths:
        tracked = _git(path, "--literal-pathspecs", "ls-tree", "HEAD", "--", source)
        if not tracked.startswith(("100644 blob ", "100755 blob ")) or not (path / source).is_file():
            ignored = subprocess.run(["git", "-C", str(path), "check-ignore", "-q", "--", source],
                                     check=False, timeout=10).returncode == 0
            cause = "ignored by Git" if ignored else "absent from the tracked checkout"
            raise ValueError(f"Required source {source} is {cause}")
    return path


class CodePreflightError(ValueError):
    """An approved code task could not pass its pre-launch checks."""


def check_code_checkout(task: WorkerTask, state: Path) -> Path:
    if not task.checkout.is_dir():
        raise CodePreflightError("Restore or select the project checkout before starting this code task.")
    try:
        path = _check_checkout(task, state.resolve())
        for approved in task.checkpoint_paths:
            item = path / approved
            if item.resolve() != item or item.is_dir():
                raise ValueError("Approved edits must point to exact files in the checkout.")
        return path
    except (ValueError, RuntimeError) as exc:
        raise CodePreflightError(str(exc)) from None
    except (OSError, subprocess.SubprocessError):
        raise CodePreflightError("Check that Git can open the checkout with its registered remote and branch.") from None


def check_clean_code_checkout(path: Path) -> None:
    try:
        index = _git(path, "ls-files", "-v", "-z", strip=False)
        dirty = _git(path, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError):
        raise CodePreflightError("Git could not verify that the project checkout is clean.") from None
    if any(row[0] == "S" or row[0].islower() for row in index.split("\0") if row):
        raise CodePreflightError("Git is hiding some tracked files from change detection. Check the project checkout.")
    if dirty:
        raise CodePreflightError("The checkout has existing edits. Save those edits or use a clean checkout first.")


class OperatorStopped(Exception):
    pass


class WorkerTimedOut(Exception):
    pass


class WorkerScopeViolation(Exception):
    pass


class IncompleteTaskEvidence(ValueError):
    """The implementation or its test evidence needs corrective review."""


def _draft_snapshot(task: WorkerTask, baseline: str) -> dict:
    checkout = task.checkout.resolve()
    if (_git(checkout, "rev-parse", "HEAD") != baseline
            or _git(checkout, "symbolic-ref", "--short", "HEAD") != task.branch):
        raise ValueError("Cannot carry a draft after the checkout baseline changed")
    if _git(checkout, "diff", "--cached", "--name-only", "--ita-visible-in-index"):
        raise ValueError("Cannot carry a draft with staged changes")
    index = _git(checkout, "ls-files", "-v", "-z", strip=False)
    if any(row[0] == "S" or row[0].islower() for row in index.split("\0") if row):
        raise ValueError("Cannot carry a draft with hidden index paths")

    files = {}
    changed = _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", strip=False)
    for row in changed.split("\0"):
        if not row:
            continue
        name = row[3:]
        if name not in task.repair_paths or row[:2] not in {" M", " D", "??"}:
            raise ValueError("Cannot carry a draft with changes outside its approved files")
        path = checkout / name
        if path.resolve() != path or path.is_symlink():
            raise ValueError("Cannot carry a draft containing symlinks or redirected paths")
        if row[:2] == " D":
            files[name] = None
            continue
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_size > MAX_FILE:
            raise ValueError("Cannot carry a draft containing non-regular or oversized files")
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE + 1)
        if len(data) != info.st_size:
            raise ValueError("Cannot carry a draft that is changing")
        files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "mode": stat.S_IMODE(info.st_mode)}
    if task.repair_paths:
        ignored = subprocess.run(
            ["git", "-C", str(checkout), "check-ignore", "--", *task.repair_paths],
            capture_output=True, timeout=10,
        )
        if ignored.returncode != 1:
            raise ValueError("Cannot carry a draft with ignored approved files")
    return {"baseline": baseline, "paths": list(task.repair_paths), "files": files}


def save_approved_edits(task: WorkerTask, folder: Path, baseline: str) -> None:
    """Keep the last verified draft outside the checkout as a recovery zip."""
    if not task.checkpoint_paths:
        return
    target = folder / SAVED_EDITS
    temp = None
    try:
        scoped = replace(task, repair_paths=task.checkpoint_paths)
        snapshot = _draft_snapshot(scoped, baseline)
        if not snapshot["files"]:
            return
        if target.is_file():
            try:
                with ZipFile(target) as prior:
                    manifest = json.loads(prior.read("manifest.json"))
                    if isinstance(manifest, dict) and manifest.get("snapshot") == snapshot:
                        return
            except (OSError, BadZipFile, KeyError, ValueError):
                pass
        with NamedTemporaryFile(dir=folder, delete=False) as stream:
            temp = Path(stream.name)
            with ZipFile(stream, "w", ZIP_DEFLATED) as bundle:
                size = 0
                for name, record in snapshot["files"].items():
                    if record is None:
                        continue
                    with (task.checkout / name).open("rb") as edited:
                        data = edited.read(MAX_FILE + 1)
                    size += len(data)
                    if (size > SAVED_EDITS_LIMIT or len(data) > MAX_FILE
                            or hashlib.sha256(data).hexdigest() != record["sha256"]):
                        raise ValueError("Draft exceeds the checkpoint limit or changed while saving")
                    bundle.writestr("files/" + name, data)
                bundle.writestr("manifest.json", json.dumps({
                    "project": task.project_id, "task": task.task_id, "saved_at": upstream.utc_now(), "snapshot": snapshot,
                }, indent=2))
            if _draft_snapshot(scoped, baseline) != snapshot:
                raise ValueError("Draft changed while saving")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Keep the latest verified copy and leave publication/reconciliation to the normal path.
        pass
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


class WorkerRunner:
    def __init__(self, state_dir: Path, *, timeout: int = 1800, model_attempts: int | None = None,
                 mode: Callable[[str], ProjectMode] = lambda _project: ProjectMode.RUNNING,
                 stop_generation: Callable[[str], int] = lambda _project: 0,
                 on_worker_start: Callable[[WorkerTask, str], None] | None = None) -> None:
        if not 1 <= timeout <= 86400 or (model_attempts is not None and model_attempts < 1):
            raise ValueError("Worker timeout or model attempts is out of range")
        self.state_dir = state_dir.resolve()
        self.timeout = timeout
        self.model_attempts = model_attempts
        self.mode = mode
        self.stop_generation = stop_generation
        self.on_worker_start = on_worker_start

    def execute(self, task: WorkerTask, models: OpenCodeModels, *,
                publish: Callable[[WorkerTask, Path], None] | None = None) -> WorkerResult:
        if not TASK.fullmatch(task.project_id) or not TASK.fullmatch(task.task_id):
            raise ValueError("Invalid project or task ID")
        if task.carry_from is not None and (
                not TASK.fullmatch(task.carry_from) or task.carry_from == task.task_id or not task.repair_paths):
            raise ValueError("Invalid draft source task")
        path = (check_code_checkout(task, self.state_dir) if task.checkpoint_paths
                else _check_checkout(task, self.state_dir))
        project = self.state_dir / task.project_id
        folder = project / task.task_id
        folder.mkdir(parents=True, exist_ok=True)
        checkout_key = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
        lock_dir = self.state_dir / "checkout-locks"
        lock_dir.mkdir(exist_ok=True)
        with desktop_lock(project / "worker.lock"), desktop_lock(lock_dir / f"{checkout_key}.lock"):
            checkpoint = folder / "checkpoint.json"
            if publish and checkpoint.is_file():
                previous = json.loads(checkpoint.read_text(encoding="utf-8"))
                if previous.get("status") == "succeeded":
                    return self._publish_result(task, folder, previous["model"], publish)
            result = self._execute(task, models, path, folder)
            if publish and result.status == "succeeded":
                return self._publish_result(task, folder, result.model, publish)
            return result

    def _publish_result(self, task: WorkerTask, folder: Path, model: str | None,
                        publish: Callable[[WorkerTask, Path], None]) -> WorkerResult:
        if self.mode(task.project_id) != ProjectMode.RUNNING:
            return WorkerResult(task, "publication_wait", model, "project_not_running")
        diagnosis = folder / "publication_diagnosis.json"
        if diagnosis.is_file():
            previous = json.loads(diagnosis.read_bytes())
            return WorkerResult(task, "evidence_missing", model, "publication_evidence_incomplete",
                                detail=previous["detail"])
        retry_path = folder / "publication_retry.json"
        attempts = 0
        if retry_path.is_file():
            retry = json.loads(retry_path.read_text(encoding="utf-8"))
            attempts = retry["attempts"]
            if retry["retry_at"] is None:
                return WorkerResult(task, "blocked", model, "publication_retries_exhausted")
            if retry["retry_at"] > time.time():
                return WorkerResult(task, "publication_wait", model, retry["reason"], retry["retry_at"])
        try:
            publish(task, folder)
        except TransientGitHubError as exc:
            attempts += 1
            retry_at = time.time() + 5 * 2 ** (attempts - 1) if attempts <= 3 else None
            upstream.atomic_write_json(retry_path, {"attempts": attempts, "retry_at": retry_at, "reason": str(exc)})
            return WorkerResult(task, "publication_wait" if retry_at else "blocked", model,
                                str(exc) if retry_at else "publication_retries_exhausted", retry_at)
        except IncompleteTaskEvidence as exc:
            detail = upstream.redact_secrets(str(exc))[:500]
            repair = None
            if task.repair_paths and not (folder / "publication.json").exists():
                terminal = json.loads((folder / "checkpoint.json").read_bytes())
                repair = self._try_repair_snapshot(task, terminal["identity"]["baseline"], terminal.get("stop_generation"))
            upstream.atomic_write_json(diagnosis, {"detail": detail, "observed_at": upstream.utc_now(),
                                                   "repair_snapshot": repair})
            return WorkerResult(task, "evidence_missing", model, "publication_evidence_incomplete", detail=detail)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
            upstream.atomic_write_json(folder / "publication_phase.json",
                                       {"state": "blocked", "observed_at": upstream.utc_now()})
            raise
        retry_path.unlink(missing_ok=True)
        return WorkerResult(task, "review_queued", model)

    def _try_repair_snapshot(self, task: WorkerTask, baseline: str, generation: int | None) -> dict | None:
        if generation is None or generation != self.stop_generation(task.project_id):
            return None
        try:
            draft = _draft_snapshot(task, baseline)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        return {**draft, "stop_generation": generation}

    def _verify_previous_draft(self, task: WorkerTask, folder: Path, identity: dict,
                               generation: int) -> dict:
        source = folder.parent / task.carry_from
        try:
            checkpoint = json.loads((source / "checkpoint.json").read_bytes())
            previous = checkpoint["identity"]
            baseline = identity["baseline"]
            coordinates = ("project", "checkout", "repository", "branch", "baseline", "repair_paths")
            if (previous["task"] != task.carry_from
                    or any(previous.get(key) != identity.get(key) for key in coordinates)):
                raise ValueError("The draft belongs to a different checkout or scope")
            if checkpoint["status"] == "succeeded":
                diagnosis = json.loads((source / "publication_diagnosis.json").read_bytes())
                saved = diagnosis.get("repair_snapshot")
            elif checkpoint["status"] in {"failed", "evidence_missing"}:
                saved = checkpoint.get("repair_snapshot")
            else:
                saved = None
            current = {**_draft_snapshot(task, baseline), "stop_generation": generation}
            if saved != current:
                raise ValueError("The failed task draft changed or needs manual reconciliation")
            return current
        except (OSError, KeyError, subprocess.SubprocessError) as exc:
            raise ValueError("The failed task has no verifiable draft checkpoint") from exc

    def _execute(self, task: WorkerTask, models: OpenCodeModels, path: Path, folder: Path) -> WorkerResult:
        checkpoint = folder / "checkpoint.json"
        try:
            old = json.loads(checkpoint.read_text(encoding="utf-8"))
        except FileNotFoundError:
            old = None
        recoveries = 0
        head = _git(path, "rev-parse", "HEAD")
        identity = {"project": task.project_id, "task": task.task_id, "checkout": str(path), "baseline": head,
                    "repository": task.repository.lower(), "branch": task.branch, "objective": task.objective}
        if task.acceptance_criteria:
            identity["acceptance_criteria"] = list(task.acceptance_criteria)
        if task.repair_paths:
            identity["repair_paths"] = list(task.repair_paths)
        if task.carry_from is not None:
            identity["carry_from"] = task.carry_from
        if old is not None:
            if type(old) is not dict or old.get("identity") != identity:
                raise ValueError("Task already ran or needs crash reconciliation")
            if (old.get("status") in {"failed", "crashed", "interrupted", "evidence_missing"}
                    and old.get("reason") != "operator_stop_needs_reconciliation"
                    and models.settings.get("require_worker_report") is True):
                return WorkerResult(task, old["status"], old["model"], old["reason"], detail=old.get("detail"))
            recoveries = old.get("crash_recoveries", 0)
            if old.get("status") not in {"provider_wait", "switching_models"}:
                owned = old.get("worker_process") or {}
                state, fingerprint = process_identity(owned.get("pid"))
                recorded_identity = owned.get("identity")
                same_generation = (old.get("status") == "running" and recorded_identity
                                   and old.get("stop_generation") == self.stop_generation(task.project_id))
                exited = (same_generation and (state == "gone" or
                          (state == "live" and fingerprint and fingerprint != recorded_identity)))
                if same_generation and state == "live" and fingerprint == recorded_identity:
                    recorded_deadline = old.get("worker_deadline_at")
                    deadline = recorded_deadline
                    if deadline is None:
                        last_heartbeat = upstream.moment(old.get("updated_at"))
                        if last_heartbeat is not None:
                            deadline = last_heartbeat + self.timeout
                    now = time.time()
                    if type(deadline) in (int, float) and math.isfinite(deadline) and now < deadline:
                        return WorkerResult(task, "worker_recovery_wait", old["model"],
                                            "prior_worker_still_running", min(now + 3, deadline))
                    if self.mode(task.project_id) != ProjectMode.RUNNING:
                        return WorkerResult(task, "blocked", old["model"], "project_not_running")
                    if (type(recorded_deadline) in (int, float) and math.isfinite(recorded_deadline)
                            and models.settings.get("opencode_readonly") is True and recoveries < 2
                            and not _git(path, "status", "--porcelain")
                            and self.mode(task.project_id) == ProjectMode.RUNNING
                            and old["stop_generation"] == self.stop_generation(task.project_id)):
                        exited = stop_expired_worker(owned["pid"], recorded_identity)
                    if not exited:
                        return WorkerResult(task, "blocked", old["model"], "prior_worker_exit_unconfirmed")
                clean_retry = (exited and models.settings.get("opencode_readonly") is True and recoveries < 2
                               and not _git(path, "status", "--porcelain"))
                if not clean_retry:
                    if exited and models.settings.get("require_worker_report") is True:
                        return WorkerResult(task, "crashed", old["model"], "worker_crash_needs_reconciliation")
                    raise ValueError("Task already ran or needs crash reconciliation")
                if old.get("report_recovery") == "started":
                    detail = "The controller stopped during the bounded read-only report follow-up."
                    return WorkerResult(task, "evidence_missing", old["model"], "worker_report_missing",
                                        detail=detail)
                recoveries += 1
        waiting_draft = None
        admitted_generation = self.stop_generation(task.project_id) if task.repair_paths else None
        if old is None:
            if task.checkpoint_paths and task.carry_from is None:
                check_clean_code_checkout(path)
            if task.carry_from is not None:
                waiting_draft = self._verify_previous_draft(task, folder, identity, admitted_generation)
            elif task.repair_paths:
                draft = _draft_snapshot(task, head)
                if draft["files"]:
                    raise ValueError("A new task needs a clean pilot worktree")
                waiting_draft = {**draft, "stop_generation": admitted_generation}
            elif not task.checkpoint_paths and _git(path, "status", "--porcelain"):
                raise ValueError("A new task needs a clean pilot worktree")
        elif task.repair_paths and old["status"] in {"provider_wait", "switching_models"}:
            current = _draft_snapshot(task, head)
            waiting_draft = {**current, "stop_generation": admitted_generation}
            if old.get("waiting_draft") != waiting_draft:
                raise ValueError("The worktree or stop generation changed during the retry wait")

        started_at = old.get("started_at") if old else None
        elapsed = old.get("worker_seconds", 0.0) if old else 0.0
        switches = list(old.get("model_failures", [])) if old else []
        tried = set(old.get("sweep_tried", [])) if old and old["status"] == "switching_models" else set()
        owned = None
        worker_deadline_at = None
        generation = None
        report_recovery = None

        def save(state: str, model: str | None, reason: str | None = None,
                 retry_at: float | None = None, *, detail: str | None = None) -> WorkerResult:
            record = {
                "identity": identity, "status": state, "model": model,
                "reason": reason, "retry_at": retry_at, "updated_at": upstream.utc_now(),
                "started_at": started_at, "worker_seconds": elapsed, "model_failures": switches,
                "sweep_tried": sorted(tried),
                "crash_recoveries": recoveries,
            }
            if report_recovery is not None:
                record["report_recovery"] = report_recovery
            if detail is not None:
                record["detail"] = detail
            answer = folder / WORKER_ANSWER
            if state == "succeeded" and models.settings.get("capture_worker_answer") is True and answer.is_file():
                record["worker_answer_sha256"] = hashlib.sha256(answer.read_bytes()).hexdigest()
            if state == "succeeded" and models.settings.get("opencode_read_paths") is not None:
                observation = upstream.read_json(folder / "read-observations.json", None)
                if observation is not None:
                    record["read_observations"] = observation
            if state == "running" and owned:
                record["worker_process"] = owned
                record["worker_deadline_at"] = worker_deadline_at
            if generation is not None:
                record["stop_generation"] = generation
            if task.repair_paths and state in {"failed", "evidence_missing"} and reason != "worker_launch_failed":
                record["repair_snapshot"] = self._try_repair_snapshot(task, head, generation)
            if task.repair_paths and state in {"provider_wait", "switching_models"}:
                record["waiting_draft"] = waiting_draft
            upstream.atomic_write_json(checkpoint, record)
            return WorkerResult(task, state, model, reason, retry_at, detail)

        legacy_quota = bool(old and old.get("reason") == "opencode_free_usage_limit" and old.get("model"))
        if old and not legacy_quota and old.get("retry_at") is not None and time.time() < old["retry_at"]:
            return WorkerResult(task, "provider_wait", old["model"], old["reason"], old["retry_at"])

        if legacy_quota:
            tried.add(old["model"])
            if (old.get("retry_at") or 0) > time.time():
                models.record_model_failure(
                    old["model"], upstream.ModelFailure("opencode_free_usage_limit", FREE_LIMIT_MESSAGE,
                                                         None, "stderr", ""),
                    now=old["retry_at"] - 300,
                )
        while True:
            if self.model_attempts is not None and len(tried) >= self.model_attempts:
                return save("provider_wait", None, "model_switch_limit", time.time() + 60)
            try:
                model, _reason = models.select(tried=tried)
            except upstream.ProviderUnavailable as exc:
                return save("provider_wait", None, exc.reason, exc.retry_at or (time.time() + 60))
            except upstream.ModelDiscoveryError:
                return save("provider_wait", None, "model_discovery_failed", time.time() + 60)
            model_id = model.qualified_id
            if model_id in tried:
                return save("provider_wait", None, "all_ready_free_models_tried", time.time() + 60)
            generation = self.stop_generation(task.project_id)
            if task.repair_paths and waiting_draft != {**_draft_snapshot(task, head), "stop_generation": generation}:
                raise ValueError("The worktree or stop generation changed before the worker could start")
            if self.mode(task.project_id) != ProjectMode.RUNNING:
                if tried or old:
                    return save("provider_wait", model_id, "project_scheduling_paused")
                return WorkerResult(task, "blocked", None, "project_not_running")
            save("starting", model_id)
            run_started = None
            next_checkpoint = time.monotonic() + 30

            def mark_running(pid):
                nonlocal started_at, run_started, owned, worker_deadline_at, next_checkpoint
                started_at = started_at or upstream.utc_now()
                first_heartbeat = run_started is None
                if run_started is None:
                    run_started = time.monotonic()
                    worker_deadline_at = time.time() + self.timeout
                    _, fingerprint = process_identity(pid)
                    owned = {"pid": pid, "identity": fingerprint}
                save("running", model_id)
                if task.checkpoint_paths and time.monotonic() >= next_checkpoint:
                    save_approved_edits(task, folder, head)
                    next_checkpoint = time.monotonic() + 30
                if first_heartbeat and self.on_worker_start:
                    self.on_worker_start(task, model_id)

            def finish_runtime():
                nonlocal elapsed
                if run_started is not None:
                    elapsed += time.monotonic() - run_started
                    save_approved_edits(task, folder, head)

            try:
                exit_code, failure = self._run(task, models, path, folder, model_id,
                                               bool(tried or old or task.carry_from), generation, mark_running)
            except WorkerScopeViolation as exc:
                finish_runtime()
                return save("failed", model_id, "worker_read_scope_unverified", detail=str(exc))
            except OperatorStopped:
                finish_runtime()
                return save("interrupted", model_id, "operator_stop_needs_reconciliation")
            except WorkerTimedOut as exc:
                finish_runtime()
                result = save("interrupted", model_id, str(exc))
                # The process has exited. Cool this model without replaying the interrupted task.
                # A timeout alone does not establish an account quota or provider outage.
                models.record_model_failure(model_id, upstream.ModelFailure(
                    "worker_timeout", "OpenCode exceeded its execution deadline", source="worker"))
                return result
            except subprocess.TimeoutExpired:
                finish_runtime()
                return save("interrupted", model_id, "worker_timeout_needs_reconciliation")
            except OSError:
                finish_runtime()
                return save("failed", model_id, "worker_launch_failed")
            finish_runtime()
            if failure is None:
                if exit_code < 0 or (os.name == "nt" and exit_code >= 0xC0000000):
                    return save("crashed" if models.settings.get("require_worker_report") is True else "failed",
                                model_id, f"OpenCode exit code {exit_code}")
                if (exit_code == 0 and models.settings.get("require_worker_report") is True
                        and not (folder / WORKER_ANSWER).is_file()):
                    read_only = models.settings.get("opencode_readonly") is True and not task.repair_paths
                    draft = self._try_repair_snapshot(task, head, generation) if read_only or task.repair_paths else None
                    if (draft and (read_only or draft["files"])
                            and self.mode(task.project_id) == ProjectMode.RUNNING):
                        report_recovery = "started"
                        save("running", model_id)
                        run_started = None
                        try:
                            collected = self._recover_report(task, models, path, folder, model_id, generation,
                                                             mark_running, draft)
                        except OperatorStopped:
                            finish_runtime()
                            return save("interrupted", model_id, "operator_stop_needs_reconciliation")
                        finish_runtime()
                        report_recovery = "collected" if collected else "missing"
                        if collected:
                            return save("succeeded", model_id)
                    detail = upstream.read_json(folder / "report-diagnostic.json", {}).get("detail")
                    if report_recovery == "missing":
                        detail = (detail + " " if detail else "") + "The read-only follow-up also produced no usable report."
                    return save("evidence_missing", model_id, "worker_report_missing", detail=detail)
                return save("succeeded" if not exit_code else "failed", model_id,
                            None if not exit_code else f"OpenCode exit code {exit_code}")
            models.record_model_failure(model, failure)
            switches.append({"model": model_id, "reason": failure.kind, "at": upstream.utc_now()})
            tried.add(model_id)
            if task.repair_paths:
                waiting_draft = self._try_repair_snapshot(task, head, generation)
            save("switching_models", model_id, failure.kind)

    def _recover_report(self, task: WorkerTask, models: OpenCodeModels, path: Path, folder: Path,
                        model: str, generation: int, on_start: Callable[[int], None], draft: dict) -> bool:
        """Collect one read-only report for the verified checkout snapshot."""
        evidence = folder / "report-recovery"
        evidence.mkdir()
        scope = (f"Inspect only these approved files: {', '.join(task.repair_paths)}. " if task.repair_paths
                 else "Inspect only tracked files relevant to the original read-only objective. ")
        prompt = (
            "Read-only evidence recovery. The previous worker ended without a written report. "
            f"{scope}Do not modify files or run commands. "
            "Return a substantive plain-text report of the file contents relevant to the task, "
            "what you could directly verify, and anything still missing. "
            "Avoid copying full file contents or any sensitive values. "
            "Do not claim to have performed the earlier edits or run tests. "
            "End with your report in the final response.\n"
            f"Original objective, provided only as context: {task.objective}"
        )
        try:
            if self.stop_generation(task.project_id) != generation:
                raise OperatorStopped
            if self.mode(task.project_id) != ProjectMode.RUNNING:
                return False
            result, failure = self._run(replace(task, objective=prompt), models, path, evidence, model,
                                        False, generation, on_start, report_only=True)
        except (OSError, WorkerTimedOut, WorkerScopeViolation, subprocess.SubprocessError):
            result, failure = None, None
        if self.stop_generation(task.project_id) != generation:
            raise OperatorStopped
        if self._try_repair_snapshot(task, draft["baseline"], generation) != draft:
            raise ValueError("The draft changed during read-only report recovery. Review the checkout before continuing.")
        if failure is not None or result != 0:
            return False
        report = evidence / WORKER_ANSWER
        if not report.is_file():
            return False
        upstream.atomic_write_text(
            folder / WORKER_ANSWER,
            "Read-only follow-up report. The initial worker returned no written report.\n\n"
            + report.read_text(encoding="utf-8"),
        )
        return True

    def _run(self, task: WorkerTask, models: OpenCodeModels, path: Path, folder: Path,
             model: str, resumed: bool, generation: int, on_start: Callable[[int], None], *,
             report_only: bool = False):
        # Permission configuration helps constrain OpenCode. The pilot is scoped
        # to operator-approved sandbox worktrees; this is not an OS sandbox.
        edit_permission = "deny" if report_only or models.settings.get("opencode_readonly") is True else "allow"
        if task.repair_paths and edit_permission == "allow":
            edit_permission = {"*": "deny", **dict.fromkeys(task.repair_paths, "allow")}
        provider, _, selected = model.partition("/")
        local_settings = {
            "model": model, "small_model": model, "enabled_providers": [provider],
            "permission": {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow",
                           "list": "allow", "edit": edit_permission, "external_directory": "deny"},
        }
        read_paths = models.settings.get("opencode_read_paths")
        files = None
        if read_paths is not None:
            if edit_permission != "deny":
                raise WorkerScopeViolation("Restricted reads require a read-only worker")
            try:
                files = _restricted_read_files(path, read_paths)
            except ValueError as exc:
                raise WorkerScopeViolation(str(exc)) from exc
            # OpenCode releases match either an exact checkout-relative path
            # or the resolved absolute path. Include both representations.
            allowed = {pattern: "allow" for name, file in files.items()
                       for pattern in (name, str(Path(name)), str(file), file.as_posix())}
            # OpenCode merges agent rules after global rules. Keep the exact
            # read exception in that layer so reordering the global wildcard
            # cannot cancel it.
            local_settings["permission"] = {"*": "deny", "external_directory": "deny"}
            local_settings["agent"] = {"autodev-restricted-read": {
                "mode": "primary", "permission": {"read": {"*": "deny", **allowed}},
            }}
        base_env = models.settings.get("opencode_environment", os.environ)
        if files is not None:
            overrides = {"OPENCODE_PERMISSION", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"}
            base_env = {key: value for key, value in base_env.items() if key.upper() not in overrides}
            base_env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
        if provider == ollama.PROVIDER:
            local_settings["provider"] = {provider: ollama.provider_config(selected)}
            no_proxy = ",".join(filter(None, (base_env.get("NO_PROXY"), base_env.get("no_proxy"), "127.0.0.1")))
            base_env = {**base_env, "NO_PROXY": no_proxy, "no_proxy": no_proxy,
                        "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
        env = {**base_env, "OPENCODE_CONFIG_CONTENT": json.dumps(local_settings)}
        # Popen sets the checkout as cwd. Older OpenCode releases lack --dir.
        command = [str(models.settings["opencode_executable"]), "run",
                   "--model", model, "--format", "json", "--", task.objective]
        if files is not None:
            command[2:2] = ["--agent", "autodev-restricted-read"]
            command[-1] += ("\nCall the read tool directly with the absolute path of each approved file: "
                            + ", ".join(str(file) for file in files.values()))
        if task.acceptance_criteria:
            command[-1] += "\nAcceptance criteria. Report evidence for each item and flag gaps:\n"
            command[-1] += "\n".join(f"- {item}" for item in task.acceptance_criteria)
        if models.settings.get("require_worker_report") is True:
            command[-1] += ("\nAfter using any tools, give a substantive written final response with your "
                            "actual work, checks and outcomes. Clearly identify checks you did not run.")
        if provider == "opencode" or models.settings.get("opencode_diagnostics") is True:
            command[1:1] = ["--print-logs", "--log-level", "INFO"]
        if resumed:
            command[-1] += "\nContinue from the existing worktree. Preserve partial changes and avoid repeating completed work."
        stdout_path, stderr_path = folder / "stdout.log", folder / "stderr.log"
        with (stdout_path.open("a+b") as stdout, stderr_path.open("a+b") as stderr,
              stderr_path.open("rb") as diagnostic, stdout_path.open("rb") as progress_stream):
            offsets = (stdout.tell(), stderr.tell())
            diagnostic.seek(offsets[1])
            diagnostic_tail = b""

            def check_free_usage_limit():
                nonlocal diagnostic_tail
                if provider != "opencode":
                    return None
                for _ in range(8):
                    chunk = diagnostic.read(32768)
                    if not chunk:
                        break
                    combined = diagnostic_tail + chunk
                    if FREE_LIMIT_RECORD.search(combined):
                        return upstream.ModelFailure("opencode_free_usage_limit", FREE_LIMIT_MESSAGE,
                                                     None, "stderr", "")
                    diagnostic_tail = combined[-8192:]
                return None

            deadline = time.monotonic() + self.timeout
            # Some OpenCode versions read non-TTY stdin to EOF even with a task argument.
            with subprocess.Popen(command, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                  stdout=stdout, stderr=stderr) as process:
                def stop_process():
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()

                try:
                    progress = WorkerProgress(folder, process.pid, offsets[0])
                    on_start(process.pid)
                    next_heartbeat = time.monotonic() + 5
                    while process.poll() is None:
                        if (self.mode(task.project_id) == ProjectMode.STOPPED
                                or self.stop_generation(task.project_id) != generation):
                            raise OperatorStopped
                        failure = check_free_usage_limit()
                        if failure is not None:
                            stop_process()
                            return process.returncode, failure
                        now = time.monotonic()
                        remaining = deadline - now
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, self.timeout)
                        if now >= next_heartbeat:
                            try:
                                progress.poll(progress_stream)
                            except OSError:
                                pass
                            on_start(process.pid)
                            next_heartbeat = now + 5
                        try:
                            process.wait(timeout=min(0.4, remaining))
                        except subprocess.TimeoutExpired:
                            continue
                except BaseException as exc:
                    stop_process()
                    if isinstance(exc, subprocess.TimeoutExpired):
                        sizes = [max(0, os.fstat(stream.fileno()).st_size - offset)
                                 for stream, offset in zip((stdout, stderr), offsets)]
                        stderr.seek(offsets[1] + max(0, sizes[1] - 32768))
                        stages = re.findall(rb"\bservice=(config|plugin|provider|session\.prompt|llm)(?=\s|$)",
                                            stderr.read(), re.MULTILINE)
                        stage = stages[-1].decode("ascii") if stages else "unknown"
                        raise WorkerTimedOut(
                            f"Worker timed out after {self.timeout}s. Model {model}. "
                            f"Last startup stage: {stage}. Output bytes: {sizes[0]}. Diagnostic bytes: {sizes[1]}."
                        ) from None
                    raise
                exit_code = process.returncode
            failure = check_free_usage_limit()
            if failure is not None:
                return exit_code, failure
            scanner = upstream.ProviderErrorScanner()
            for name, stream, offset in zip(("stdout", "stderr"), (stdout, stderr), offsets):
                stream.seek(offset)
                for chunk in iter(lambda: stream.read(65536), b""):
                    failure = scanner.feed(name, chunk)
                    if failure is not None:
                        return exit_code, failure
            failure = scanner.finish()
            if exit_code == 0 and failure is None and (
                    files is not None or models.settings.get("capture_worker_answer") is True):
                stdout.seek(offsets[0])
                payload = stdout.read(MAX_ANSWER_LOG_BYTES + 1)
                if files is not None:
                    observation = _restricted_read_observations(payload, path, files)
                    upstream.atomic_write_json(folder / "read-observations.json", observation)
                    if not all(observation["completed_reads"].values()) and not report_only:
                        missing = [name for name, count in observation["completed_reads"].items() if not count]
                        raise WorkerScopeViolation(
                            f"No completed read for {', '.join(missing)}. "
                            f"Tool stream recorded {observation['failed_reads']} failed read calls "
                            f"and {observation['failed_tool_calls']} failed tool calls total."
                        )
            if exit_code == 0 and failure is None and models.settings.get("capture_worker_answer") is True:
                answer = _final_answer(payload)
                if answer is not None and not (
                        models.settings.get("require_worker_report") is True
                        and answer.strip().casefold().rstrip(".!") in {"done", "ok", "completed", "success", "n/a", "todo", "tbd"}
                ):
                    upstream.atomic_write_text(folder / WORKER_ANSWER, answer)
                else:
                    (folder / WORKER_ANSWER).unlink(missing_ok=True)
                    if models.settings.get("require_worker_report") is True:
                        upstream.atomic_write_json(folder / "report-diagnostic.json",
                                                   {"detail": _report_diagnostic(payload)})
            return exit_code, failure

    def run_batch(self, tasks: Iterable[tuple[WorkerTask, OpenCodeModels]],
                  *, max_workers: int,
                  publishers: dict[str, Callable[[WorkerTask, Path], None]] | None = None) -> list[WorkerResult]:
        if not 1 <= max_workers <= 16:
            raise ValueError("Worker limit must be between 1 and 16")
        entries = list(tasks)
        identifiers = {task.project_id for task, _ in entries}
        paths = {task.checkout.resolve() for task, _ in entries}
        if len(identifiers) != len(entries) or len(paths) != len(entries):
            raise ValueError("A batch must have at most one worker per project and checkout")
        def execute_one(task: WorkerTask, models: OpenCodeModels) -> WorkerResult:
            try:
                if publishers and task.project_id in publishers:
                    return self.execute(task, models, publish=publishers[task.project_id])
                return self.execute(task, models)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                return WorkerResult(task, "blocked", None, str(exc))

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(execute_one, task, models) for task, models in entries]
            return [future.result() for future in futures]
