"""Run isolated eight-hour Windows acceptance checks using the portable AutoDev acceptance build."""
import argparse
from collections import Counter
from contextlib import ExitStack
import ctypes
import hashlib
from types import SimpleNamespace
from unittest.mock import patch
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import uuid4

from autodev import phone_alerts, pilot as pilot_module, worker as worker_module
from autodev.dashboard import snapshot as dashboard_snapshot
from autodev.desktop import WindowsDesktop
from autodev.github import GitHubReader, TransientGitHubError
from autodev.model_failover import atomic_write_json, read_json, utc_now
from autodev.process_identity import process_identity, stop_expired_worker
from autodev.routing import ReviewRouter, conversation_identity, desktop_lock
from autodev.sandbox_review import checkout_evidence, find_opencode, preflight_reader
from autodev.standing import StandingPlan
from autodev.worker import WORKER_ANSWER, WorkerRunner

PROJECT = "windows-endurance-hardened"
PREVIEW_PROJECT = "windows-backup-handover"
PREVIEW_FOLDER = "AutoDev-Backup-Chats-Preview"
SANDBOX_REPOSITORY = "manishacharya40/autodev-sandbox"
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
PACKAGE = Path(__file__).resolve().parent
METADATA = read_json(PACKAGE / "release.json", {})
RELEASE = METADATA.get("release")
COMMIT = METADATA.get("commit")
SOURCE_HASH = METADATA.get("source_sha256")
SEED = "4152b41da07b66522e0c67f343de94a7350b0c80"
SEED_BRANCH = "autodev-windows-endurance-rc11"
BRANCH = ""
MINUTES = (0, 2, 4, 6, 8, 10, *range(30, 480, 30))
TASKS = tuple(f"ENDURANCE-{index:02d}" for index in range(1, len(MINUTES) + 1))
DURATION = 8 * 3600
TIMEOUT_SAMPLE = TASKS[6]
TERMINAL_BLOCKERS = {"blocked", "correction_limit_exhausted", "no_scoped_correction",
                     "no_approved_correction", "review_withheld"}
REQUIRED_FAULTS = {"worker-exit", "missing-report", "github-interruption",
                   "sqlite-writer-held", "sqlite-writer-released", "controller-restart",
                   "forced-timeout"}


def fault(data, name, **values):
    target = data / "faults" / f"{name}.json"
    atomic_write_json(target, {"at": utc_now(), **values})


def has_fault(data, name):
    return (data / "faults" / f"{name}.json").is_file()


def child(data, preview):
    from autodev.application import run

    fixture = read_json(data / "fixture.json", {})
    if fixture.get("project") != PROJECT or len(fixture.get("arrivals", {})) != len(TASKS):
        raise RuntimeError("The child needs the isolated endurance configuration.")
    database = data / "runtime" / "reviews.sqlite3"
    original_next = StandingPlan.next_task
    original_run = WorkerRunner._run
    original_publish = pilot_module.publish_readonly
    real_popen = subprocess.Popen

    def hold_writer():
        with sqlite3.connect(database, timeout=5, isolation_level=None) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                fault(data, "sqlite-writer-held")
                time.sleep(7)
            finally:
                db.execute("ROLLBACK")
        fault(data, "sqlite-writer-released")

    def paced_next(plan, router, project):
        entry, reason = original_next(plan, router, project)
        if project != PROJECT or entry is None:
            return entry, reason
        task_id = entry["task_id"]
        if time.time() < fixture["arrivals"].get(task_id, 0):
            return None, "fixture_waiting_for_arrival"
        if task_id == TASKS[4] and not has_fault(data, "sqlite-writer-attempt"):
            fault(data, "sqlite-writer-attempt")
            threading.Thread(target=hold_writer, daemon=True).start()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not has_fault(data, "sqlite-writer-held"):
                time.sleep(0.05)
        return entry, reason

    def with_missing_report(runner, task, models, checkout, folder, *args, **kwargs):
        result = original_run(runner, task, models, checkout, folder, *args, **kwargs)
        if (task.project_id == PROJECT and task.task_id == TASKS[2] and folder.name == TASKS[2]
                and result == (0, None) and not has_fault(data, "missing-report")):
            answer = folder / WORKER_ANSWER
            if answer.is_file():
                answer.replace(folder / "fixture-withheld-answer.txt")
                fault(data, "missing-report")
        return result

    def with_github_interruption(task, *args, **kwargs):
        if task.project_id == PROJECT and task.task_id == TASKS[3] and not has_fault(data, "github-interruption"):
            fault(data, "github-interruption")
            raise TransientGitHubError("Endurance fixture: temporary GitHub publication interruption")
        return original_publish(task, *args, **kwargs)

    def with_timeout(runner, task, models, checkout, folder, model, *args, **kwargs):
        injection = (task.project_id == PROJECT and task.task_id == TIMEOUT_SAMPLE and folder.name == TIMEOUT_SAMPLE
                     and not has_fault(data, "forced-timeout"))
        if task.project_id == PROJECT:
            with (data / "model-selections.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": utc_now(), "task": task.task_id,
                                         "model": model, "injected": injection}) + "\n")
        if not injection:
            return with_missing_report(runner, task, models, checkout, folder, model, *args, **kwargs)

        executable = str(models.settings["opencode_executable"])
        def launch_fixture(command, *positional, **options):
            if isinstance(command, list) and command[0] == executable and "--format" in command and "run" in command:
                process = real_popen([sys.executable, "-c", "import time; time.sleep(90)"],
                                     *positional, **options)
                fault(data, "forced-timeout", pid=process.pid, selected_model=model)
                return process
            return real_popen(command, *positional, **options)

        timeout = runner.timeout
        runner.timeout = 12
        try:
            scoped_subprocess = SimpleNamespace(**{**vars(subprocess), "Popen": launch_fixture})
            with patch.object(worker_module, "subprocess", scoped_subprocess):
                return with_missing_report(runner, task, models, checkout, folder, model, *args, **kwargs)
        finally:
            runner.timeout = timeout

    StandingPlan.next_task = paced_next
    WorkerRunner._run = with_timeout
    pilot_module.publish_readonly = with_github_interruption
    return run(data, phone_settings_data=preview)


def preview_binding(preview):
    alerts = phone_alerts.status(preview)
    if not alerts["enabled"] or alerts.get("provider") != "telegram":
        raise ValueError("Enable and test Telegram in the AutoDev phone alerts preview before running endurance.")
    config = preview / "projects.json"
    if not config.is_file():
        raise ValueError("The AutoDev preview configuration could not be found.")
    project = next((row for row in dashboard_snapshot(config, include_canvas=False)["projects"]
                    if row["id"] == PREVIEW_PROJECT and row["repository"] == SANDBOX_REPOSITORY), None)
    if not project or not project["registered"]:
        raise ValueError("The registered Windows backup handover sandbox could not be found in the preview.")
    url = project["conversation_url"]
    if not conversation_identity(url)[0]:
        raise ValueError("The active sandbox chat must belong to the AutoDev ChatGPT Project.")
    pool = project["supervisor"].get("backup_chats") or {}
    return url, pool.get("available", [])


def configure(args, data, chat_url, backups):
    fixture = {"repository": args.sandbox, "branch": SEED_BRANCH, "issue": args.issue,
               "preflight_comment": args.comment, "preflight_author": args.author,
               "opencode_installation_config": args.opencode_config}
    reader = preflight_reader(GitHubReader(), fixture)
    executable = find_opencode(fixture)
    checkout = data.parent / "checkout"
    checkout_evidence(fixture, checkout)
    git = ["git", "-C", str(checkout), "-c", "credential.helper=",
           "-c", "credential.helper=!gh auth git-credential"]
    subprocess.run([*git, "switch", "-c", BRANCH, SEED], check=True, timeout=20)
    if subprocess.check_output([*git, "show", "HEAD:RECOVERY_TEST.txt"], timeout=15).splitlines() != [b"DRAFT"]:
        raise ValueError("The pinned sandbox fixture is unexpected.")
    subprocess.run([*git, "push", "origin", f"HEAD:refs/heads/{BRANCH}"],
                   check=True, timeout=90,
                   env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"})
    plan = []
    for index, task_id in enumerate(TASKS):
        entry = {"task_id": task_id,
                 "objective": f"For endurance sample {index + 1}, inspect only the tracked file "
                              "RECOVERY_TEST.txt and state its exact line and filename in a substantive "
                              "final written response. Use read directly without glob, grep, listing, edits or terminal commands.",
                 "acceptance_criteria": ["The report identifies RECOVERY_TEST.txt and its exact "
                                         "tracked DRAFT line. No checkout source files changed."]}
        if index + 1 < len(TASKS):
            entry["on_pass"] = TASKS[index + 1]
        plan.append(entry)
    project = {"id": PROJECT, "name": "Windows eight-hour endurance", "repository": args.sandbox,
               "branch": BRANCH, "checkout": str(checkout), "evidence_root": "exchange",
               "conversation_url": chat_url,
               "receipts": {"repository": reader.repository, "issue": reader.issue,
                            "author_id": reader.author_id, "app_id": reader.app_id},
               "opencode": {"provider": "opencode", "credential_profile": "local-open-code",
                            "settings": {"opencode_executable": str(executable),
                                         "opencode_read_paths": ["RECOVERY_TEST.txt"],
                                         "ollama_fallback": True}},
               "publish_readonly": True, "publish_worker_answer": True,
               "allow_dynamic_readonly_corrections": True, "approved_readonly_plan": plan}
    atomic_write_json(data / "projects.json", {"state": "runtime", "worker_timeout_seconds": 300,
                                               "receipt_timeout_seconds": 480, "projects": [project]})
    router = ReviewRouter(data / "runtime" / "reviews.sqlite3")
    router.register(PROJECT, project["name"], args.sandbox, chat_url, reader.source)
    if backups:
        router.set_backup_chats(PROJECT, backups)
    start = time.time()
    arrivals = {task: start + minutes * 60 for task, minutes in zip(TASKS, MINUTES)}
    atomic_write_json(data / "fixture.json", {"project": PROJECT, "started": start, "arrivals": arrivals})
    return start


def launch(data, label):
    with (data / f"{label}.log").open("wb") as log:
        return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--child", str(data)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)


def owned_worker(data, task_id):
    path = data / "runtime" / "workers" / PROJECT / task_id / "checkpoint.json"
    item = read_json(path, {})
    worker = item.get("worker_process") or {}
    token = worker.get("identity")
    if item.get("status") == "running" and token and process_identity(worker.get("pid")) == ("live", token):
        return worker["pid"], token
    return None


def snapshot(data):
    database = data / "runtime" / "reviews.sqlite3"
    if not database.is_file():
        return {}
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3) as db:
        db.row_factory = sqlite3.Row
        reviews = [dict(row) for row in db.execute(
            "SELECT task_id,state,verdict,receipt_id,evidence_commit,request_id FROM reviews WHERE project_id=?",
            (PROJECT,))]
        sends = dict(db.execute(
            "SELECT r.request_id,COUNT(*) FROM events e JOIN reviews r USING(request_id) "
            "WHERE r.project_id=? AND e.state='sending' GROUP BY r.request_id", (PROJECT,)))
        blocked_sends = dict(db.execute(
            "SELECT r.request_id,COUNT(*) FROM events e JOIN reviews r USING(request_id) "
            "WHERE r.project_id=? AND e.state='blocked' GROUP BY r.request_id", (PROJECT,)))
        events = [dict(row) for row in db.execute(
            "SELECT task_id,state,reason,recorded_at FROM dispatch_events WHERE project_id=? ORDER BY sequence",
            (PROJECT,))]
        late = [dict(row) for row in db.execute("""
            SELECT r.task_id, r.request_id
            FROM reviews r JOIN events e USING(request_id)
            WHERE r.project_id=? AND r.state='uncertain' AND e.state='receipt_deadline_exceeded'
        """, (PROJECT,))]
        return {"reviews": reviews, "send_attempts": sends, "pre_send_blocks": blocked_sends,
                "dispatches": events, "late_receipts": late}


def integrity(data):
    database = data / "runtime" / "reviews.sqlite3"
    if not database.is_file():
        return {"sqlite_integrity": "database missing"}
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10) as db:
        return {"sqlite_integrity": db.execute("PRAGMA integrity_check").fetchone()[0],
                "foreign_key_errors": len(db.execute("PRAGMA foreign_key_check").fetchall())}


def correction_ids(task):
    return tuple("correction-" + hashlib.sha256(
        f"{PROJECT}:{task}:{attempt}".encode()
    ).hexdigest()[:24] for attempt in (1, 2))


def score(summary, models):
    reviews = {review["task_id"]: review for review in summary.get("reviews", [])}
    def approved(review):
        return (review.get("state") == "reviewed" and review.get("verdict") == "pass"
                and COMMIT_SHA.fullmatch(review.get("evidence_commit") or "") is not None)

    cleared = [task for task in TASKS if any(approved(reviews.get(candidate, {}))
               for candidate in (task, *correction_ids(task)))]
    faults = summary["faults"]
    initial = faults.get("forced-timeout", {}).get("selected_model")
    correction_models = [row["model"] for row in models if row["task"] in correction_ids(TIMEOUT_SAMPLE)]
    model_switch = bool(initial and correction_models and correction_models[0] != initial)
    sends = summary.get("send_attempts", {})
    blocked_sends = summary.get("pre_send_blocks", {})
    bad_sends = [row["task_id"] for row in reviews.values()
                 if row["state"] != "reviewed" or not row["receipt_id"]
                 or sends.get(row["request_id"], 0) - blocked_sends.get(row["request_id"], 0) != 1]
    missing_faults = sorted(REQUIRED_FAULTS.difference(faults))
    gates = {"eight_hours": (summary["run_result"] == "eight_hours_elapsed"
                             and summary["elapsed_seconds"] >= DURATION),
             "all_samples_approved": len(cleared) == len(TASKS), "all_faults_injected": not missing_faults,
             "no_duplicate_review_sends": bool(reviews) and not bad_sends,
             "timed_out_model_switched": model_switch,
             "timeout_diagnosed": reviews.get(TIMEOUT_SAMPLE, {}).get("verdict") == "reject"
                                  and any(event["task_id"] == TIMEOUT_SAMPLE and event["state"] == "interrupted"
                                          and "timed out" in (event["reason"] or "")
                                          for event in summary.get("dispatches", [])),
             "controller_restarted_with_live_worker": faults.get("controller-restart", {}).get("worker_still_live") is True,
             "database_integrity": summary.get("sqlite_integrity") == "ok" and summary.get("foreign_key_errors") == 0,
             "no_unreconciled_review": not summary.get("late_receipts"),
             "no_shutdown_reconciliation": "shutdown-reconciliation-needed" not in faults}
    return {"screening_result": "all_checks_met" if all(gates.values()) else "checks_failed",
            "checks": gates, "cleared": cleared, "missing_faults": missing_faults,
            "invalid_review_sends": bad_sends, "timed_out_model": initial,
            "timeout_correction_models": correction_models}


def load_model_selections(data):
    trace = data / "model-selections.jsonl"
    if not trace.is_file():
        return []
    rows = []
    for line in trace.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def run_endurance(data):
    process = launch(data, "controller-first")
    last = {}
    samples = Counter()
    result = "eight_hours_elapsed"
    printed_hour = -1
    monitor = data / "monitor.jsonl"
    prior_restart = False
    reported_late = set()
    next_sample = 0
    started = time.monotonic()
    try:
        while time.monotonic() - started < DURATION:
            if process.poll() is not None:
                raise RuntimeError(f"Sandbox controller exited unexpectedly with code {process.returncode}.")
            if not has_fault(data, "worker-exit") and (worker := owned_worker(data, TASKS[1])):
                if not stop_expired_worker(*worker):
                    raise RuntimeError("Could not confirm exit of the designated sandbox fault worker.")
                fault(data, "worker-exit", pid=worker[0])
            if not prior_restart and (worker := owned_worker(data, TASKS[5])):
                identity = read_json(data / "runtime-identity.json", {})
                if (identity.get("pid"), identity.get("release"), identity.get("source_sha256")) != (process.pid, RELEASE, SOURCE_HASH):
                    raise RuntimeError("Could not identify the isolated controller for the restart fault.")
                first_pid = process.pid
                process.terminate()
                process.wait(timeout=10)
                prior_restart = True
                process = launch(data, "controller-restarted")
                fault(data, "controller-restart", first_controller=first_pid, next_controller=process.pid,
                      prior_worker=worker[0], worker_still_live=process_identity(worker[0]) == ("live", worker[1]))
            if time.monotonic() < next_sample:
                time.sleep(0.5)
                continue
            next_sample = time.monotonic() + 5
            try:
                current = snapshot(data)
            except sqlite3.OperationalError:
                samples["database_temporarily_unavailable"] += 1
            else:
                if current:
                    last = current
            recent = (last.get("dispatches") or [{}])[-1]
            for review in last.get("late_receipts", []):
                request_id = review["request_id"]
                if request_id not in reported_late:
                    print(f"Review overdue for {review['task_id']}. Waiting for a verified receipt.", flush=True)
                    reported_late.add(request_id)
            marker = recent.get("state", "startup")
            samples[marker] += 1
            if marker in TERMINAL_BLOCKERS:
                raise RuntimeError(f"The scheduler stopped at {marker} ({recent.get('task_id') or 'project'}).")
            elapsed = time.monotonic() - started
            with monitor.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"elapsed_seconds": round(elapsed), "state": marker,
                    "task": recent.get("task_id"), "controller_pid": process.pid, "at": utc_now()}) + "\n")
            hour = int(elapsed // 3600)
            if hour != printed_hour:
                printed_hour = hour
                print(f"ENDURANCE progress: {hour}h elapsed, {len(last.get('reviews', []))} review records.", flush=True)
            time.sleep(0.5)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result = f"stopped: {exc}"
    finally:
        if process.poll() is None:
            database = data / "runtime" / "reviews.sqlite3"
            if database.exists():
                try:
                    ReviewRouter(database).control("stop", [PROJECT])
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        workers = data / "runtime" / "workers" / PROJECT
                        if not any(owned_worker(data, path.name) for path in workers.iterdir() if path.is_dir()):
                            break
                        time.sleep(0.3)
                except (OSError, ValueError, sqlite3.Error):
                    fault(data, "shutdown-reconciliation-needed")
            process.terminate()
            process.wait(timeout=10)
    try:
        final = snapshot(data) or last
        database_integrity = integrity(data)
    except sqlite3.Error as exc:
        final = last
        database_integrity = {"sqlite_integrity": f"unverified: {type(exc).__name__}"}
    faults = {path.stem: read_json(path, {}) for path in (data / "faults").glob("*.json")}
    summary = {"run_result": result, "elapsed_seconds": round(time.monotonic() - started), "release": RELEASE,
               "commit": COMMIT, "source_sha256": SOURCE_HASH, "scheduled_samples": len(TASKS), "faults": faults,
               "monitor_sample_period_seconds": 5, "monitor_counts": dict(samples), **final, **database_integrity}
    summary["screening"] = score(summary, load_model_selections(data))
    atomic_write_json(data / "endurance-result.json", summary)
    screen = summary["screening"]
    status_text = result.rstrip(".")
    print(f"ENDURANCE {status_text}. {len(screen['cleared'])}/{len(TASKS)} samples cleared. "
          f"Screening: {screen['screening_result']}.", flush=True)
    if screen["screening_result"] == "checks_failed":
        failed = [note for note, passed in screen["checks"].items() if not passed]
        print("Checks needing review: " + ", ".join(failed), flush=True)
    print(f"Result file: {data / 'endurance-result.json'}", flush=True)
    return 0 if screen["screening_result"] == "all_checks_met" else 1


def main():
    global BRANCH
    if os.name != "nt":
        raise ValueError("Run this on the Windows laptop.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--sandbox")
    parser.add_argument("--opencode-config")
    for name in ("issue", "comment", "author"):
        parser.add_argument(f"--{name}", type=int)
    args = parser.parse_args()
    local = Path(os.environ["LOCALAPPDATA"]).resolve()
    preview = local / PREVIEW_FOLDER
    if Path(sys.executable).resolve() != (PACKAGE / "runtime" / "python.exe").resolve() or not SOURCE_HASH:
        raise ValueError("Run this test using the bundled acceptance runtime.")
    if args.child:
        data = args.child.resolve()
        if (data.parent.parent != local or not data.parent.name.startswith("AutoDev-Endurance-Hardened-")
                or data.name != "data"):
            raise ValueError("Unexpected endurance child folder.")
        BRANCH = "autodev-endurance-" + data.parent.name.rsplit("-", 1)[-1]
        return child(data, preview)
    if not all((args.issue, args.author, args.comment)) or args.sandbox != SANDBOX_REPOSITORY:
        parser.error("Provide the designated sandbox and receipt identity.")
    if not preview.is_dir():
        raise ValueError("The AutoDev phone alerts preview data folder could not be found.")
    with ExitStack() as locks:
        try:
            locks.enter_context(desktop_lock(preview / "application.lock"))
        except OSError as exc:
            if exc.filename is not None:
                raise
            raise ValueError("Close the AutoDev preview command window, then run this launcher again.") from None
        return run_from_preview(args, local, preview)


def run_from_preview(args, local, preview):
    global BRANCH
    chat_url, backups = preview_binding(preview)
    print(f"Telegram is enabled. The endurance test will start with {len(backups)} saved backup chats.", flush=True)
    print("Within 8 seconds, bring the active sandbox supervisor chat to the front in ChatGPT Classic.", flush=True)
    time.sleep(8)
    if conversation_identity(WindowsDesktop.discover_open_chat()) != conversation_identity(chat_url):
        raise ValueError("ChatGPT Classic must show the active supervisor chat from the Windows backup handover preview.")
    data = local / f"AutoDev-Endurance-Hardened-{uuid4().hex[:12]}" / "data"
    BRANCH = "autodev-endurance-" + data.parent.name.rsplit("-", 1)[-1]
    (data / "faults").mkdir(parents=True)
    print(f"Isolated endurance data: {data}", flush=True)
    configure(args, data, chat_url, backups)
    # Keep this session awake only while the test runs.
    execution_state = ctypes.windll.kernel32.SetThreadExecutionState
    execution_state(0x80000003)
    try:
        return run_endurance(data)
    finally:
        execution_state(0x80000000)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Endurance stopped: {error}")
