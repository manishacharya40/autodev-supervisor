"""Run one sandbox evidence-to-receipt test using the existing review pipeline."""

import ctypes
import json
import os
from pathlib import Path
import subprocess
import time

from .desktop import WindowsDesktop
from .github import Evidence, GitHubReader, IssueReceiptReader, _repository
from .routing import ReviewRouter, desktop_lock


def preflight_reader(github: GitHubReader, fixture: dict) -> IssueReceiptReader:
    repo = _repository(fixture["repository"])
    comment_id = fixture["preflight_comment"]
    comment = github.get(f"repos/{repo}/issues/comments/{comment_id}")
    app_id = (comment.get("performed_via_github_app") or {}).get("id")
    author_id = (comment.get("user") or {}).get("id")
    issue = fixture["issue"]
    if (comment.get("id") != comment_id
            or comment.get("issue_url") != f"https://api.github.com/repos/{repo}/issues/{issue}"
            or comment.get("body", "").strip() != "AUTODEV PREFLIGHT OK"
            or author_id != fixture["preflight_author"]):
        raise ValueError("The GitHub preflight comment no longer matches the sandbox setup.")
    if type(app_id) is not int or app_id <= 0:
        raise ValueError("GitHub did not identify the app that posted the preflight comment.")
    return IssueReceiptReader(repo, issue, author_id, app_id)


def checkout_evidence(fixture: dict, checkout: Path) -> None:
    repo = _repository(fixture["repository"])
    branch = fixture["branch"]
    remote = f"https://github.com/{repo}.git"
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"}
    git = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    subprocess.run([*git, "check-ref-format", f"refs/heads/{branch}"], check=True, timeout=10, env=env)
    if not checkout.exists():
        subprocess.run([*git, "clone", "--branch", branch, "--single-branch", "--", remote, str(checkout)],
                       check=True, timeout=90, env=env)
        return
    result = subprocess.run([*git, "-C", str(checkout), "remote", "get-url", "origin"],
                            check=True, capture_output=True, text=True, timeout=10, env=env)
    if result.stdout.strip() != remote:
        raise ValueError("The existing sandbox checkout belongs to another repository.")


def run(fixture: dict, root: Path) -> bool:
    if os.name != "nt":
        raise RuntimeError("Run this pilot from the signed-in Windows desktop.")
    github = GitHubReader()
    reader = preflight_reader(github, fixture)
    print("Verified the GitHub connector's preflight identity.", flush=True)
    root.mkdir(parents=True, exist_ok=True)
    checkout = root / "checkout"
    with desktop_lock(root / "acceptance.lock"):
        checkout_evidence(fixture, checkout)
        router = ReviewRouter(root / "reviews.sqlite3")
        project = "sandbox-acceptance"
        existing = next(iter(router.status()), None)
        if existing is None:
            url = WindowsDesktop.discover_open_chat()
            confirm = ctypes.windll.user32.MessageBoxW(
                None, "Is the open ChatGPT conversation your dedicated AutoDev test chat?",
                "AutoDev sandbox review", 0x124,
            )
            if confirm != 6:
                print("Sandbox review cancelled.")
                return False
            router.register(project, "AutoDev Sandbox", reader.repository, url, reader.source)
        elif existing["receipt_source"] != reader.source:
            raise ValueError("The saved sandbox receipt identity has changed.")

        evidence = Evidence(reader.repository, fixture["branch"], checkout, fixture["evidence_root"])
        review = evidence.enqueue(router, github, project, fixture["task"], fixture["commit"])
        print("Verified the published evidence.", flush=True)
        desktop = WindowsDesktop(lambda item: reader.review_prompt(item, fixture["evidence_root"]))
        if router.status()[0]["state"] == "blocked":
            router.retry_known_block(review.request_id)
        router.pump_one(desktop)
        state = router.status()[0]
        if state["state"] == "blocked":
            print("Stopped before Send. See the diagnostic above.")
            return False
        if state["state"] == "reviewed":
            print(f"Already verified a GitHub receipt. Verdict: {state['verdict']}.")
            return True
        print("Waiting for ChatGPT's GitHub receipt.", flush=True)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            receipt = reader.find(github, review)
            if receipt:
                router.record_receipt(receipt)
                print(f"Verified GitHub receipt {receipt.receipt_id}. Verdict: {receipt.verdict}.")
                return True
            time.sleep(5)
        print("No matching receipt yet. Rerun to resume checking without submitting a duplicate.")
        return False


def main() -> int:
    fixture_path = Path("sandbox-review.json")
    try:
        fixture = json.loads(fixture_path.read_text(encoding="utf-8-sig"))
        return 0 if run(fixture, Path("sandbox-review-state").resolve()) else 1
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Sandbox test stopped. {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
