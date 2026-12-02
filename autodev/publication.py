"""Publish completed read-only task evidence without changing the worker checkout."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote

from .github import Evidence, GitHubReader, _repository, _safe_path
from .model_failover import atomic_write_json
from .routing import COMMIT, TASK, Review, ReviewRouter
from .worker import MAX_ANSWER_BYTES, WORKER_ANSWER, WorkerTask, _git


def publish_readonly(task: WorkerTask, folder: Path, evidence_root: str,
                     router: ReviewRouter, github: GitHubReader, *, include_answer: bool = False) -> Review:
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
    if source["status"] != "succeeded" or source["identity"] != expected or not COMMIT.fullmatch(baseline):
        raise ValueError("Read-only publication requires the matching successful worker checkpoint")
    if _git(task.checkout, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Read-only publication found checkout changes requiring review")
    if _git(task.checkout, "rev-parse", "HEAD") != baseline:
        raise ValueError("The checkout has moved since OpenCode completed")
    answer = None
    answer_digest = None
    if include_answer:
        answer_digest = source.get("worker_answer_sha256")
        if not isinstance(answer_digest, str):
            raise ValueError("No final OpenCode answer was captured for this completion")
        with (folder / WORKER_ANSWER).open("rb") as stream:
            answer = stream.read(2 * MAX_ANSWER_BYTES + 1)
        if not answer or len(answer) > 2 * MAX_ANSWER_BYTES or hashlib.sha256(answer).hexdigest() != answer_digest:
            raise ValueError("The saved OpenCode answer does not match the completed worker checkpoint")

    reference = f"refs/heads/{task.branch}"
    remote = f"https://github.com/{repo}.git"
    endpoint = f"repos/{repo}/git/ref/heads/{quote(task.branch, safe='/')}"
    head = github.get(endpoint)["object"]
    if head["type"] != "commit" or not COMMIT.fullmatch(head["sha"]):
        raise ValueError("GitHub did not report an immutable branch head")
    checkpoint = folder / "publication.json"
    if checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        if saved["task"] != expected or saved["bundle"] != bundle or saved.get("answer_digest") != answer_digest:
            raise ValueError("Publication checkpoint belongs to a different task")
        commit = saved["commit"]
        parent = saved["parent"]
        if not COMMIT.fullmatch(commit) or not COMMIT.fullmatch(parent):
            raise ValueError("Invalid saved publication commit")
    else:
        parent = head["sha"]
        _check_base(task.checkout, baseline, parent, root)
        if _git(task.checkout, "--literal-pathspecs", "ls-tree", parent, "--", bundle):
            raise ValueError("The evidence path already exists")
        commit = _stage_bundle(task, bundle, baseline, parent, source["model"], answer)
        atomic_write_json(checkpoint, {"task": expected, "bundle": bundle, "commit": commit, "parent": parent,
                                       "answer_digest": answer_digest})

    _check_base(task.checkout, baseline, parent, root)
    if _git(task.checkout, "rev-list", "--parents", "-n", "1", commit).split() != [commit, parent]:
        raise ValueError("Saved publication is not based on the approved revision")
    if not _only_under(task.checkout, parent, commit, bundle):
        raise ValueError("Publication includes changes outside the task evidence bundle")
    if head["sha"] == parent:
        # No force. A competing update wins and is reconciled on the next attempt.
        subprocess.run(
            ["git", "-C", str(task.checkout), "-c", "credential.helper=",
             "-c", "credential.helper=!gh auth git-credential",
             "push", remote, f"{commit}:{reference}"],
            check=True, capture_output=True, timeout=90,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"},
        )
    evidence = Evidence(repo, task.branch, task.checkout, root)
    return evidence.enqueue(router, github, task.project_id, task.task_id, commit)


def _only_under(checkout: Path, start: str, end: str, prefix: str) -> bool:
    names = _git(checkout, "diff", "--name-only", "--no-renames", "-z", start, end)
    return all(name.startswith(prefix + "/") for name in names.split("\0") if name)


def _check_base(checkout: Path, baseline: str, parent: str, root: str) -> None:
    try:
        _git(checkout, "merge-base", "--is-ancestor", baseline, parent)
    except subprocess.CalledProcessError:
        raise ValueError("The published branch has moved outside the worker baseline or needs fetching") from None
    if not _only_under(checkout, baseline, parent, f"{root}/tasks"):
        raise ValueError("Project files changed on GitHub since the worker baseline")


def _stage_bundle(task: WorkerTask, bundle: str, baseline: str, parent: str, model: str | None,
                  answer: bytes | None = None) -> str:
    def document(value) -> bytes:
        return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    files = {
        "instruction.json": document({"task_id": task.task_id, "objective": task.objective}),
        "status.json": document({"task_id": task.task_id, "status": "COMPLETED", "review_branch": task.branch,
                                 "evidence_path": bundle, "commit_after": baseline}),
        "commit_hash.txt": (baseline + "\n").encode("ascii"),
        "implementation_summary.md": b"OpenCode completed this read-only task. See worker_result.json for execution metadata.\n",
        "changed_files.txt": b"No project files changed.\n",
        "test_results.md": b"OpenCode exited successfully. No independent tests were run by the publisher.\n",
        "limitations.md": b"Completion records the worker exit status and the unchanged worktree. Technical acceptance requires review.\n",
        "worker_result.json": document({"exit_code": 0, "model": model}),
    }
    if answer is not None:
        files[WORKER_ANSWER] = answer
        files["implementation_summary.md"] += b"The captured final response is in worker_answer.txt.\n"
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
