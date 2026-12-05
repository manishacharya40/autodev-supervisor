"""Export and restore trusted AutoDev configuration and checkpoint state."""

from contextlib import ExitStack, closing
import io
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import os
from tempfile import TemporaryDirectory
import zipfile

from .github import IssueReceiptReader, _repository
from .model_failover import atomic_write_json
from .opencode_models import model_preferences_file, validate_ranking
from .routing import COMMIT, TASK, conversation_identity, desktop_lock

MAX_ARCHIVE = 32 * 1024 * 1024
STATE_PATH = re.compile(
    r"state/(?:reviews\.sqlite3|model-health/[0-9a-f]{64}\.json|handover-records/[0-9a-f]{64}\.json|"
    r"dispatch/(?:pending/)?[A-Za-z0-9_.-]+\.json|"
    r"model-preferences/[A-Za-z0-9_.-]+\.json|"
    r"workers/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:checkpoint\.json|publication(?:_retry|_diagnosis)?\.json|"
    r"checks\.json|worker_answer\.txt))"
)


def export_projects(config: Path) -> bytes:
    doc = json.loads(config.read_text(encoding="utf-8-sig"))
    root = (config.parent / doc["state"]).resolve()
    buffer = io.BytesIO()
    size = 0
    with ExitStack() as context:
        root.mkdir(parents=True, exist_ok=True)
        context.enter_context(desktop_lock(root / "reviews.desktop.lock"))
        for project in doc["projects"]:
            key = project["id"]
            if not TASK.fullmatch(key):
                raise ValueError("Invalid project ID")
            directory = root / "workers" / key
            directory.mkdir(parents=True, exist_ok=True)
            context.enter_context(desktop_lock(directory / "worker.lock"))
        database = root / "reviews.sqlite3"
        temporary = Path(context.enter_context(TemporaryDirectory(prefix="autodev-export-")))
        backup = temporary / "reviews.sqlite3"
        if database.exists():
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(backup)) as target:
                    source.backup(target)
        # Copy only explicit project configuration, without environment overrides or secret values.
        for project in doc["projects"]:
            settings = project.get("opencode", {}).get("settings", {})
            for key in list(settings):
                if key != "opencode_executable" and not key.startswith("model_"):
                    settings.pop(key)
            checkout = (config.parent / project["checkout"]).resolve()
            project["checkout"] = str(checkout)
        doc["state"] = "runtime"
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("projects.json", json.dumps(doc, ensure_ascii=False, indent=2))
            files = list(root.glob("workers/*/*/*.json")) + list(root.glob("workers/*/*/worker_answer.txt"))
            files += list(root.glob("model-health/*.json")) + list(root.glob("handover-records/*.json"))
            files += list(root.glob("dispatch/*.json"))
            files += list(root.glob("dispatch/pending/*.json"))
            files += list(root.glob("model-preferences/*.json"))
            if backup.exists():
                files.append(backup)
            for path in sorted(files):
                name = "state/reviews.sqlite3" if path == backup else f"state/{path.relative_to(root).as_posix()}"
                if path.is_symlink() or not _valid_state_name(name):
                    continue
                size += path.stat().st_size
                if size > MAX_ARCHIVE:
                    raise ValueError("Project state exceeds the portable archive limit")
                archive.write(path, name)
    return buffer.getvalue()


def _valid_state_name(name: str) -> bool:
    return STATE_PATH.fullmatch(name) is not None and not any(
        part in {".", ".."} for part in name.split("/")
    )


def import_projects(config: Path, raw: bytes) -> None:
    if len(raw) > MAX_ARCHIVE:
        raise ValueError("Project archive is too large")
    with desktop_lock(config.with_suffix(".setup.lock")):
        current = json.loads(config.read_text(encoding="utf-8-sig"))
        if current["projects"]:
            raise ValueError("Import requires an empty installation to preserve existing projects")
        root = (config.parent / current["state"]).resolve()
        if root.exists() and any(root.iterdir()):
            raise ValueError("Import requires an empty state folder")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if (len(names) != len(entries) or "projects.json" not in names
                    or sum(entry.file_size for entry in entries) > MAX_ARCHIVE
                    or any(not _valid_state_name(name) for name in names - {"projects.json"})):
                raise ValueError("Invalid AutoDev project archive")
            doc = json.loads(archive.read("projects.json"))
            seen = set()
            for project in doc["projects"]:
                key = project["id"]
                if key in seen or not TASK.fullmatch(key):
                    raise ValueError("Invalid or duplicate project ID")
                seen.add(key)
                _repository(project["repository"])
                conversation_identity(project["conversation_url"])
                IssueReceiptReader(**project["receipts"])
            projects_by_file = {f"state/{model_preferences_file(Path(), project['id']).as_posix()}": project
                                for project in doc["projects"]}
            for name in names:
                if not name.startswith("state/model-preferences/"):
                    continue
                project = projects_by_file.get(name)
                stored = json.loads(archive.read(name))
                if not project or not project.get("opencode") or not isinstance(stored, dict):
                    raise ValueError("Invalid project model preferences in archive")
                rankings = stored.get("rankings")
                tasks = {entry["task_id"] for entry in project.get("approved_readonly_plan", [])}
                if (type(stored.get("ollama_fallback")) is not bool or not isinstance(rankings, dict)
                        or any(task != "" and task not in tasks for task in rankings)):
                    raise ValueError("Model preferences in archive do not match the approved plan")
                for ranking in rankings.values():
                    validate_ranking(ranking, project["opencode"]["provider"])
            root.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix=".autodev-import-", dir=root.parent) as temp:
                state = Path(temp) / "state"
                state.mkdir()
                for name in names - {"projects.json"}:
                    path = state / name.removeprefix("state/")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(archive.read(name))
                database = state / "reviews.sqlite3"
                if database.is_file():
                    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                            raise ValueError("The review database did not pass integrity verification")
                if root.exists():
                    root.rmdir()
                state.rename(root)
            doc["state"] = current["state"]
            atomic_write_json(config, doc)


def restore_checkout(config: Path, key: str) -> Path:
    """Re-clone a missing checkout at the last portable task baseline."""
    if not TASK.fullmatch(key):
        raise ValueError("Invalid project ID")
    with desktop_lock(config.with_suffix(".setup.lock")):
        doc = json.loads(config.read_text(encoding="utf-8-sig"))
        project = next((row for row in doc["projects"] if row["id"] == key), None)
        if project is None:
            raise ValueError("Project is not configured.")
        old = (config.parent / project["checkout"]).resolve()
        if old.exists():
            raise ValueError("The configured checkout still exists. It was left unchanged.")
        root = (config.parent / doc["state"]).resolve()
        worktree = config.parent / "workspaces" / key
        if worktree.exists():
            raise ValueError("The destination already contains a checkout.")
        workers = root / "workers" / key
        workers.mkdir(parents=True, exist_ok=True)
        worktree.parent.mkdir(parents=True, exist_ok=True)
        with desktop_lock(workers / "worker.lock"):
            with TemporaryDirectory(prefix=".autodev-clone-", dir=worktree.parent) as temp:
                clone = Path(temp) / "checkout"
                branch = project["branch"]
                repo = _repository(project["repository"])
                env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
                git = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
                subprocess.run([*git, "check-ref-format", f"refs/heads/{branch}"],
                               check=True, capture_output=True, env=env, timeout=10)
                subprocess.run([*git, "clone", "--single-branch", "--branch", branch, "--",
                                f"https://github.com/{repo}.git", str(clone)],
                               check=True, capture_output=True, env=env, timeout=90)
                rewrites = []
                baselines = set()
                for checkpoint in workers.glob("*/checkpoint.json"):
                    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
                    state = saved["status"]
                    identity = saved["identity"]
                    if identity["project"] != key or identity["task"] != checkpoint.parent.name:
                        raise ValueError("The imported worker checkpoint has an unexpected identity.")
                    if state in {"starting", "running", "interrupted"}:
                        raise ValueError("An interrupted worker must be reconciled from the original checkout.")
                    publication = checkpoint.with_name("publication.json")
                    if publication.is_file():
                        pending = json.loads(publication.read_text(encoding="utf-8"))
                        commit = pending["commit"]
                        if not COMMIT.fullmatch(commit) or subprocess.run(
                                [*git, "-C", str(clone), "cat-file", "-e", f"{commit}^{{commit}}"],
                                capture_output=True, env=env, timeout=10).returncode:
                            raise ValueError("An unpublished commit must be restored from the original checkout.")
                    if state in {"provider_wait", "switching_models"}:
                        baseline = identity["baseline"]
                        if not COMMIT.fullmatch(baseline):
                            raise ValueError("The saved worker baseline is invalid.")
                        baselines.add(baseline)
                        identity["checkout"] = str(worktree)
                        rewrites.append((checkpoint, saved))
                if len(baselines) > 1:
                    raise ValueError("More than one saved worker baseline needs reconciliation.")
                if baselines:
                    baseline = baselines.pop()
                    subprocess.run([*git, "-C", str(clone), "merge-base", "--is-ancestor", baseline, "HEAD"],
                                   check=True, capture_output=True, env=env, timeout=10)
                    subprocess.run([*git, "-C", str(clone), "checkout", "-B", branch, baseline],
                                   check=True, capture_output=True, env=env, timeout=30)
                clone.rename(worktree)
            for path, saved in rewrites:
                atomic_write_json(path, saved)
            project["checkout"] = str(worktree)
            atomic_write_json(config, doc)
            return worktree
