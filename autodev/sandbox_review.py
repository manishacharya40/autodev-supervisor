"""Run one sandbox evidence-to-receipt test using the existing review pipeline."""

import ctypes
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import time

from .desktop import WindowsDesktop
from .github import Evidence, GitHubReader, IssueReceiptReader, _repository
from .opencode_models import OpenCodeModels
from .publication import publish_readonly
from .routing import ReviewRouter, desktop_lock
from .worker import FREE_LIMIT_MESSAGE, WorkerRunner, WorkerTask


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


def find_opencode(fixture: dict) -> Path:
    home = Path.home()
    candidates = [os.environ.get("AUTODEV_OPENCODE_EXE"), shutil.which("opencode.exe")]
    previous_config = fixture.get("opencode_installation_config")
    if previous_config:
        config_path = home / previous_config
        try:
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            supplied = config.get("opencode_executable")
            if isinstance(supplied, str):
                candidates.append(str(config_path.parent / os.path.expandvars(supplied)))
        except (OSError, ValueError):
            pass

    candidates.extend((str(home / ".opencode/bin/opencode.exe"), str(home / ".local/bin/opencode.exe")))
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(str(Path(local_app_data) / "Programs/OpenCode/opencode.exe"))

    # npm can place only a .cmd shim on PATH. Find its native package without running the shim.
    shim = shutil.which("opencode.cmd")
    npm_roots = [Path(value).parent for value in (*candidates, shim)
                 if value and Path(value).suffix.casefold() == ".cmd"]
    if os.environ.get("APPDATA"):
        npm_roots.append(Path(os.environ["APPDATA"]) / "npm")
    arch = "arm64" if platform.machine().casefold() in {"arm64", "aarch64"} else "x64"
    package_names = [f"opencode-windows-{arch}"]
    if arch == "x64":
        package_names.append("opencode-windows-x64-baseline")
    for npm in npm_roots:
        modules = npm / "node_modules"
        for package in package_names:
            for parent in (modules, modules / "opencode-ai/node_modules"):
                candidates.append(str(parent / package / "bin/opencode.exe"))

    for value in candidates:
        if value:
            path = Path(value)
            if path.suffix.casefold() == ".exe" and path.is_file():
                return path.resolve()
    raise ValueError("OpenCode was not found on PATH, in its standard install folders, or in the supplied installation config. No model was started.")


def run_worker(fixture: dict, root: Path, checkout: Path, project: str,
               router: ReviewRouter, github: GitHubReader):
    profile = root / "opencode"
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("OPENCODE_")}
    environment.update({
        "XDG_CONFIG_HOME": str(profile / "config"),
        "XDG_DATA_HOME": str(profile / "data"),
        "XDG_CACHE_HOME": str(profile / "cache"),
        "XDG_STATE_HOME": str(profile / "state"),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    })
    settings = {"opencode_executable": str(find_opencode(fixture)), "opencode_environment": environment,
                "opencode_diagnostics": True, "opencode_readonly": True,
                "model_denylist": fixture.get("exclude_test_models", [])}
    include_answer = fixture.get("publish_worker_answer") is True
    settings["capture_worker_answer"] = include_answer
    models = OpenCodeModels(root / "model-health", "opencode", "sandbox-local", settings)
    task = WorkerTask(project, fixture["task"], checkout, fixture["repository"], fixture["branch"], fixture["objective"])
    runner = WorkerRunner(root / "workers", timeout=300, mode=router.project_mode,
                          stop_generation=router.stop_generation,
                          on_worker_start=lambda _, model: print(f"OpenCode started with {model}.", flush=True))
    review = None

    def publish(completed, folder):
        nonlocal review
        print("OpenCode finished. Publishing the read-only evidence.", flush=True)
        review = publish_readonly(completed, folder, fixture["evidence_root"], router, github,
                                  include_answer=include_answer)

    print("Checking OpenCode for a verified free model.", flush=True)
    max_retries = 3
    for attempt in range(max_retries + 1):
        result = runner.execute(task, models, publish=publish)
        if result.status != "provider_wait" or not result.retry_at or attempt == max_retries:
            break
        delay = max(0, result.retry_at - time.time())
        reason = FREE_LIMIT_MESSAGE if result.reason == "opencode_free_usage_limit" else result.reason
        print(f"Waiting for a free model. {reason or 'Provider unavailable'}. "
              f"Retry {attempt + 1} of {max_retries} in {delay:.0f}s.", flush=True)
        time.sleep(delay)
    if result.status != "review_queued" or review is None:
        if result.reason == "opencode_free_usage_limit":
            detail = FREE_LIMIT_MESSAGE
        else:
            detail = result.reason or result.status
        if result.retry_at:
            detail += f". Retry time: {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(result.retry_at))}"
        raise RuntimeError(f"OpenCode did not complete the sandbox task. {detail}")
    return review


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

        if fixture.get("objective"):
            review = run_worker(fixture, root, checkout, project, router, github)
        else:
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
        state = "sandbox-workflow-state" if fixture.get("objective") else "sandbox-review-state"
        return 0 if run(fixture, Path(state).resolve()) else 1
    except KeyboardInterrupt:
        print("Sandbox test stopped. Saved progress was retained.")
        return 130
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Sandbox test stopped. {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
