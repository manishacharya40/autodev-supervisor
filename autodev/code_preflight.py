"""Read-only readiness checks for a scoped code task."""

from pathlib import Path
import re

from .github import _safe_path
from .worker import CodePreflightError, WorkerTask, check_code_checkout, check_clean_code_checkout


def code_policy(project: dict, job: dict) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    approved = project.get("approved_code_paths", [])
    requested = job.get("publish_paths", [])
    try:
        valid_paths = (isinstance(approved, list) and isinstance(requested, list)
                       and all(isinstance(path, str) and _safe_path(path) == path for path in approved + requested))
    except ValueError:
        valid_paths = False
    if not valid_paths:
        raise CodePreflightError("Use exact file paths relative to the project checkout.")
    if not requested:
        return (), ()
    if project.get("publish_changes") is not True or not set(requested).issubset(approved):
        raise CodePreflightError("The project has not approved all files this task requests to edit.")
    if project.get("publish_readonly") is not True:
        raise CodePreflightError("Enable evidence publication for this code task.")
    if project["branch"].casefold() in {"main", "master"}:
        raise CodePreflightError("Choose a dedicated development branch for code publication.")
    evidence = project.get("evidence_root", "exchange").casefold()
    if any(".git" in path.casefold().split("/") or path.casefold() == evidence
           or path.casefold().startswith(evidence + "/") for path in requested):
        raise CodePreflightError("Keep Git metadata and the evidence folder out of the approved edits.")
    if project.get("allow_dynamic_code_corrections") is True and any(
            not re.fullmatch(r"[A-Za-z0-9_. /-]+", path) for path in requested):
        raise CodePreflightError("Automated code corrections require literal source file paths.")
    checks = project.get("approved_checks", [])
    if (not isinstance(checks, list) or not checks or any(not isinstance(command, list) or not command
            or any(not isinstance(arg, str) or not arg for arg in command) or not command[0].strip()
            for command in checks)):
        raise CodePreflightError("Add an approved test command as an argument list before starting this code task.")
    return tuple(sorted(set(requested))), tuple(tuple(command) for command in checks)


def inspect(project: dict, job: dict, config_dir: Path, state: Path) -> dict:
    try:
        paths, checks = code_policy(project, job)
        if not paths:
            raise CodePreflightError("Choose a task with an approved code-edit scope.")
        task = WorkerTask(project["id"], job["task_id"], config_dir / project["checkout"], project["repository"],
                          project["branch"], job["objective"], required_source_paths=tuple(
                              project.get("required_source_paths", [])), checkpoint_paths=paths)
        check_clean_code_checkout(check_code_checkout(task, state))
    except CodePreflightError as exc:
        return {"ready": False, "message": str(exc)}
    return {"ready": True, "message": "Checkout, branch, approved files, and test commands are ready for a fresh run.",
            "paths": paths, "checks": checks}
