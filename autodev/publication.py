"""Publish approved checkout changes and immutable evidence to a development branch."""

import hashlib
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote

from .github import MAX_FILE, TRANSIENT_NETWORK, Evidence, GitHubReader, TransientGitHubError, _repository, _safe_path
from .model_failover import atomic_write_json, utc_now
from .routing import COMMIT, TASK, Review, ReviewRouter
from .worker import (
    IncompleteTaskEvidence, MAX_ANSWER_BYTES, WORKER_ANSWER, WorkerTask, _git, _origin_repository,
    save_approved_edits,
)


def publish_readonly(task: WorkerTask, folder: Path, evidence_root: str,
                     router: ReviewRouter, github: GitHubReader, *, include_answer: bool = False,
                     approved_paths: tuple[str, ...] = (), checks: tuple[tuple[str, ...], ...] = ()) -> Review:
    repo = _repository(task.repository)
    if not TASK.fullmatch(task.task_id):
        raise ValueError("Invalid publication task ID")
    if task.branch.casefold() in {"main", "master"}:
        raise ValueError("Automatic publication requires a dedicated development branch")
    _git(task.checkout, "check-ref-format", f"refs/heads/{task.branch}")
    root = _safe_path(evidence_root)
    bundle = f"{root}/tasks/{task.task_id}"
    source = json.loads((folder / "checkpoint.json").read_text(encoding="utf-8"))
    baseline = source["identity"]["baseline"]
    expected = {"project": task.project_id, "task": task.task_id, "checkout": str(task.checkout.resolve()),
                "baseline": baseline, "repository": repo, "branch": task.branch, "objective": task.objective}
    if task.acceptance_criteria:
        expected["acceptance_criteria"] = list(task.acceptance_criteria)
    if task.repair_paths:
        expected["repair_paths"] = list(task.repair_paths)
    if task.carry_from is not None:
        expected["carry_from"] = task.carry_from
    if source["status"] != "succeeded" or source["identity"] != expected or not COMMIT.fullmatch(baseline):
        raise ValueError("Read-only publication requires the matching successful worker checkpoint")
    if approved_paths:
        if (_origin_repository(_git(task.checkout, "config", "--get", "remote.origin.url")) != repo
                or _git(task.checkout, "symbolic-ref", "--short", "HEAD") != task.branch):
            raise ValueError("Code publication requires the approved checkout and branch")
        for path in approved_paths:
            if (_safe_path(path) != path or ".git" in path.casefold().split("/")
                    or path == root or path.startswith(root + "/")):
                raise ValueError("Code publication cannot modify Git metadata or reserved evidence")
        save_approved_edits(replace(task, checkpoint_paths=approved_paths), folder, baseline)
    current = _git(task.checkout, "rev-parse", "HEAD")
    answer = None
    answer_digest = None
    if include_answer:
        answer_digest = source.get("worker_answer_sha256")
        if not isinstance(answer_digest, str):
            raise IncompleteTaskEvidence("No final OpenCode answer was captured for this completion")
        with (folder / WORKER_ANSWER).open("rb") as stream:
            answer = stream.read(2 * MAX_ANSWER_BYTES + 1)
        if not answer or len(answer) > 2 * MAX_ANSWER_BYTES or hashlib.sha256(answer).hexdigest() != answer_digest:
            raise IncompleteTaskEvidence("The saved OpenCode answer does not match the completed worker checkpoint")

    reference = f"refs/heads/{task.branch}"
    remote = f"https://github.com/{repo}.git"
    endpoint = f"repos/{repo}/git/ref/heads/{quote(task.branch, safe='/')}"
    head = github.get(endpoint)["object"]
    if head["type"] != "commit" or not COMMIT.fullmatch(head["sha"]):
        raise ValueError("GitHub did not report an immutable branch head")
    checkpoint = folder / "publication.json"
    phase_file = folder / "publication_phase.json"

    def phase(state: str) -> None:
        atomic_write_json(phase_file, {"state": state, "observed_at": utc_now()})

    policy = {"paths": list(approved_paths), "checks": [list(command) for command in checks]}
    if checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        if (saved["task"] != expected or saved["bundle"] != bundle or saved.get("answer_digest") != answer_digest
                or saved.get("code_policy", {"paths": [], "checks": []}) != policy):
            raise ValueError("Publication checkpoint belongs to a different task")
        commit = saved["commit"]
        parent = saved["parent"]
        code = saved.get("code_commit", baseline)
        if not all(COMMIT.fullmatch(value) for value in (commit, parent, code)):
            raise ValueError("Invalid saved publication commit")
    else:
        if current != baseline:
            raise ValueError("The checkout has moved since OpenCode completed")
        parent = head["sha"]
        _check_base(task.checkout, baseline, parent, root)
        if _git(task.checkout, "--literal-pathspecs", "ls-tree", parent, "--", bundle):
            raise ValueError("The evidence path already exists")
        changes = _worktree_changes(task.checkout, approved_paths)
        if approved_paths and not changes:
            raise IncompleteTaskEvidence("The checkout contains no code diff to publish")
        if approved_paths and not checks:
            raise IncompleteTaskEvidence("Code publication requires an approved check")
        if changes:
            _normalize_json_whitespace(task.checkout, changes)
            changes = _worktree_changes(task.checkout, approved_paths)
            if not changes:
                raise IncompleteTaskEvidence("No source changes remain after formatting validation")
            _stage_code(task.checkout, parent, changes, task.task_id, tree_only=True)
        if checks:
            phase("testing")
        test_result = _run_checks(task.checkout, checks, folder / "checks.json")
        phase("staging_evidence")
        changes = _worktree_changes(task.checkout, approved_paths)
        code = parent
        if changes:
            code = _stage_code(task.checkout, parent, changes, task.task_id)
        diff = None
        if changes:
            diff = subprocess.check_output(["git", "-C", str(task.checkout), "diff", "--binary",
                                            "--no-ext-diff", parent, code], timeout=15)
            if len(diff) > MAX_FILE:
                raise ValueError("The approved code diff exceeds the evidence size limit")
        commit = _stage_bundle(task, bundle, code if approved_paths else baseline, code,
                               source["model"], answer, changes, test_result, diff,
                               source.get("started_at"), source.get("updated_at"),
                               read_observations=source.get("read_observations"))
        atomic_write_json(checkpoint, {"task": expected, "bundle": bundle, "commit": commit, "parent": parent,
                                       "answer_digest": answer_digest, "code_commit": code if approved_paths else baseline,
                                       "code_policy": policy})

    _check_base(task.checkout, baseline, parent, root)
    evidence_parent = code if approved_paths else parent
    if _git(task.checkout, "rev-list", "--parents", "-n", "1", commit).split() != [commit, evidence_parent]:
        raise ValueError("Saved publication is not based on the approved revision")
    if not _only_under(task.checkout, evidence_parent, commit, bundle):
        raise ValueError("Publication includes changes outside the task evidence bundle")
    if approved_paths and code != parent:
        if _git(task.checkout, "rev-list", "--parents", "-n", "1", code).split() != [code, parent]:
            raise ValueError("The saved code commit has an unexpected parent")
        if not set(_changed_paths(task.checkout, parent, code)).issubset(approved_paths):
            raise ValueError("The saved code commit includes unapproved files")
    if current not in {baseline, code}:
        raise ValueError("The checkout has moved since OpenCode completed")
    if approved_paths and current == code and current != baseline:
        _restore_published_evidence(task.checkout, root)
    changes = _worktree_changes(task.checkout, approved_paths if current == baseline else ())
    if approved_paths and current == baseline:
        worktree_tree = _stage_code(task.checkout, parent, changes, task.task_id, tree_only=True)
        if worktree_tree != _git(task.checkout, "rev-parse", f"{code}^{{tree}}"):
            raise ValueError("The worktree no longer matches the checkpointed code")
    if head["sha"] == parent:
        # No force. A competing update wins and is reconciled on the next attempt.
        phase("publishing_evidence")
        try:
            subprocess.run(
                ["git", "-C", str(task.checkout), "-c", "credential.helper=",
                 "-c", "credential.helper=!gh auth git-credential",
                 "push", remote, f"{commit}:{reference}"],
                check=True, capture_output=True, timeout=90,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"},
            )
        except subprocess.TimeoutExpired:
            raise TransientGitHubError("GitHub push timed out. The staged commit was retained.") from None
        except subprocess.CalledProcessError as exc:
            if TRANSIENT_NETWORK.search(exc.stderr or b""):
                raise TransientGitHubError("GitHub push encountered a transient network failure") from None
            raise
    evidence = Evidence(repo, task.branch, task.checkout, root)
    phase("verifying_evidence")
    if not approved_paths:
        review = evidence.enqueue(router, github, task.project_id, task.task_id, commit)
        phase("review_queued")
        return review
    evidence.verify(github, task.task_id, commit)
    if current != code:
        # The index was verified clean and the working files were verified against this tree.
        # Fast-forward the checkout metadata without replacing its working files.
        _git(task.checkout, "reset", "--mixed", code)
        _restore_published_evidence(task.checkout, root)
    review = router.enqueue(task.project_id, task.task_id, repo, commit)
    phase("review_queued")
    return review


def _restore_published_evidence(checkout: Path, root: str) -> None:
    output = _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", strip=False)
    missing = [row[3:] for row in output.split("\0") if row.startswith(f" D {root}/tasks/")]
    if missing:
        _git(checkout, "--literal-pathspecs", "restore", "--worktree", "--", *missing)


def _worktree_changes(checkout: Path, approved: tuple[str, ...]) -> list[str]:
    output = _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", strip=False)
    changes = []
    for record in output.split("\0"):
        if not record:
            continue
        path = record[3:]
        if not approved:
            raise IncompleteTaskEvidence("Read-only publication found checkout changes requiring review")
        if record[:2] != "??" and record[0] != " ":
            raise IncompleteTaskEvidence("Publication requires an untouched Git index")
        if path not in approved or (checkout / path).is_symlink():
            raise IncompleteTaskEvidence("Checkout contains an unapproved path or symlink")
        changes.append(path)
    return sorted(changes)


def _stage_code(checkout: Path, parent: str, changes: list[str], task_id: str, *,
                tree_only: bool = False) -> str:
    with TemporaryDirectory(prefix="autodev-code-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "GIT_NO_REPLACE_OBJECTS": "1"}

        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(checkout), "--literal-pathspecs", *args],
                                  check=True, capture_output=True, text=True, timeout=30, env=env).stdout.strip()

        git("read-tree", parent)
        if changes:
            git("add", "-A", "--", *changes)
            try:
                git("diff", "--cached", "--check", parent, "--", *changes)
            except subprocess.CalledProcessError:
                raise IncompleteTaskEvidence("The approved changes failed Git's staged whitespace check") from None
        tree = git("write-tree")
        if tree_only:
            return tree
        for line in git("ls-tree", "-r", tree, "--", *changes).splitlines():
            if not line.startswith(("100644 blob ", "100755 blob ")):
                raise ValueError("Code changes must be regular files")
        return git("-c", "user.name=AutoDev Supervisor", "-c", "user.email=autodev@users.noreply.github.com",
                   "commit-tree", tree, "-p", parent, "-m", f"Implement approved task {task_id}")


def _normalize_json_whitespace(checkout: Path, changes: list[str]) -> None:
    """Normalize only valid JSON where physical line endings cannot be inside strings."""
    for changed in changes:
        path = checkout / changed
        if path.suffix.casefold() != ".json" or not path.is_file() or path.stat().st_size > MAX_FILE:
            continue
        content = path.read_bytes()
        normalized = re.sub(rb"[ \t]+(?=\r?$)", b"", content, flags=re.MULTILINE)
        normalized = re.sub(rb"(\r?\n)(?:\r?\n)+\Z", rb"\1", normalized)
        if normalized == content:
            continue
        try:
            json.loads(content.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            continue
        temp = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(normalized)
                stream.flush()
                os.fsync(stream.fileno())
            shutil.copymode(path, temp)
            temp.replace(path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


def _run_checks(checkout: Path, checks: tuple[tuple[str, ...], ...], report: Path) -> str:
    if not checks:
        return "OpenCode exited successfully. No independent tests were run by the publisher."
    results = []
    for index, command in enumerate(checks, 1):
        started = utc_now()
        try:
            completed = subprocess.run(command, cwd=checkout, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            status, exit_code = "exited", completed.returncode
        except subprocess.TimeoutExpired:
            status, exit_code = "timeout", None
        except OSError:
            status, exit_code = "launch_failed", None
        results.append({"approved_check": index, "started_at": started, "finished_at": utc_now(),
                        "status": status, "exit_code": exit_code})
        atomic_write_json(report, {"results": results})
        if exit_code != 0:
            raise IncompleteTaskEvidence(f"Approved check {index} {status}. Exit code {exit_code}.")
    return (f"All {len(checks)} locally approved checks exited successfully.\n\n"
            + "\n".join(f"- Check {row['approved_check']} exited {row['exit_code']} "
                        f"({row['started_at']} – {row['finished_at']})" for row in results))


def _changed_paths(checkout: Path, start: str, end: str) -> list[str]:
    names = _git(checkout, "diff", "--name-only", "--no-renames", "-z", start, end, strip=False)
    return [name for name in names.split("\0") if name]


def _only_under(checkout: Path, start: str, end: str, prefix: str) -> bool:
    return all(name.startswith(prefix + "/") for name in _changed_paths(checkout, start, end))


def _check_base(checkout: Path, baseline: str, parent: str, root: str) -> None:
    try:
        _git(checkout, "merge-base", "--is-ancestor", baseline, parent)
    except subprocess.CalledProcessError:
        raise ValueError("The published branch has moved outside the worker baseline or needs fetching") from None
    if not _only_under(checkout, baseline, parent, f"{root}/tasks"):
        raise ValueError("Project files changed on GitHub since the worker baseline")


def _stage_bundle(task: WorkerTask, bundle: str, baseline: str, parent: str, model: str | None,
                  answer: bytes | None = None, changes: list[str] | None = None,
                  test_result: str = "", diff: bytes | None = None, started: str | None = None,
                  finished: str | None = None, *, read_observations: dict | None = None) -> str:
    def document(value) -> bytes:
        return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    files = {
        "instruction.json": document({"task_id": task.task_id, "objective": task.objective,
                                      "acceptance_criteria": task.acceptance_criteria,
                                      "corrects_task": task.carry_from}),
        "status.json": document({"task_id": task.task_id, "status": "COMPLETED", "review_branch": task.branch,
                                 "evidence_path": bundle, "commit_after": baseline}),
        "commit_hash.txt": (baseline + "\n").encode("ascii"),
        "implementation_summary.md": b"OpenCode completed the task. See worker_result.json for execution metadata.\n",
        "changed_files.txt": ("\n".join(changes or ["No project files changed."]) + "\n").encode(),
        "test_results.md": (test_result + "\n").encode(),
        "limitations.md": b"Completion records checks that ran. Technical acceptance requires independent review.\n",
        "worker_result.json": document({"exit_code": 0, "model": model,
                                        "started_at": started, "finished_at": finished}),
    }
    if answer is not None:
        files[WORKER_ANSWER] = answer
        files["implementation_summary.md"] += b"The captured final response is in worker_answer.txt.\n"
    if diff is not None:
        files["changes.diff"] = diff
    if read_observations is not None:
        files["read_observations.json"] = document(read_observations)
    files["manifest.json"] = document({"file_count": len(files), "files": [
        {"path": name, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        for name, content in sorted(files.items())
    ]})
    with TemporaryDirectory(prefix="autodev-publish-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "GIT_NO_REPLACE_OBJECTS": "1"}

        def git(*args: str, data: bytes | None = None) -> str:
            return subprocess.run(
                ["git", "-C", str(task.checkout), *args], input=data, capture_output=True,
                check=True, timeout=15, env=env,
            ).stdout.decode("ascii").strip()

        git("read-tree", parent)
        rows = []
        for name, content in files.items():
            sha = git("hash-object", "-w", "--stdin", data=content)
            rows.append(f"100644 {sha}\t{bundle}/{name}\0")
        git("update-index", "-z", "--index-info", data="".join(rows).encode("utf-8"))
        tree = git("write-tree")
        return git("-c", "user.name=AutoDev Supervisor", "-c", "user.email=autodev@users.noreply.github.com",
                   "commit-tree", tree, "-p", parent, "-m", f"Publish evidence for {task.task_id}")
