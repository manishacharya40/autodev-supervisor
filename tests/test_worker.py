from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from autodev.model_failover import DiscoveryResult, ModelInfo, ProviderUnavailable, utc_now
from autodev.github import TransientGitHubError
from autodev.opencode_models import FREE_LIMIT_MESSAGE, OpenCodeModels
from autodev.pilot import Pilot
from autodev.process_identity import process_identity, stop_expired_worker
from autodev.routing import Delivery, Receipt, ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.standing import StandingPlan
from autodev.worker import (
    IncompleteTaskEvidence, WorkerRunner, WorkerScopeViolation, WorkerTask, _report_diagnostic,
    _restricted_read_files, _restricted_read_observations,
)


WORKER = """import json, os, sys, time
from pathlib import Path
config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
model = sys.argv[sys.argv.index("--model") + 1]
assert config["model"] == config["small_model"] == model
assert config["permission"]["*"] == "deny"
started = time.time()
if "check-read-scope" in sys.argv[-1]:
    assert config["permission"] == {"*": "deny", "external_directory": "deny"}
    agent = sys.argv[sys.argv.index("--agent") + 1]
    assert config["agent"][agent] == {"mode": "primary", "permission": {
        "read": {"*": "deny", "run": "allow", str(Path("run").resolve()): "allow",
                 Path("run").resolve().as_posix(): "allow"},
    }}
    assert "OPENCODE_PERMISSION" not in os.environ
    assert os.environ["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    part = {"tool": "grep" if "unexpected-tool" in sys.argv[-1] else "read",
            "state": {"status": "completed", "input": {"filePath": "run"}, "output": "local contents"}}
    print(json.dumps({"type": "tool_use", "part": part}))
    sys.exit(0)
if "check-local-provider" in sys.argv[-1]:
    assert config["enabled_providers"] == ["ollama-local"]
    assert config["provider"]["ollama-local"]["options"]["baseURL"] == "http://127.0.0.1:11434/v1"
    assert config["permission"]["edit"] == "deny"
    assert "127.0.0.1" in os.environ["NO_PROXY"].split(",")
if sys.argv[-1].startswith("Read-only evidence recovery."):
    assert config["permission"]["edit"] == "deny"
    if "test-read-only-empty-final" in sys.argv[-1]:
        assert "Inspect only tracked files" in sys.argv[-1]
        final_text = "I inspected the tracked fixture during this follow-up."
    else:
        assert Path("draft.txt").read_bytes() == b"tool-only edit"
        final_text = "The approved draft file contains tool-only edit."
    if "test-missing-follow-up" not in sys.argv[-1]:
        for kind, part_type, fields in (
            ("step_start", "step-start", {}),
            ("text", "text", {"id": "final", "text": final_text}),
            ("step_finish", "step-finish", {"reason": "stop"}),
        ):
            part = {"type": part_type, "messageID": "m", "sessionID": "s", **fields}
            print(json.dumps({"type": kind, "sessionID": "s", "part": part}))
    sys.exit(0)
if "test-read-only-empty-final" in sys.argv[-1]:
    assert config["permission"]["edit"] == "deny"
    if "test-dirty-checkout" in sys.argv[-1]:
        Path("unexpected.txt").touch()
    for message, kind, part_type, fields in (
        ("m1", "step_start", "step-start", {}),
        ("m1", "text", "text", {"id": "early", "text": "I will inspect the fixture."}),
        ("m1", "tool_use", "tool", {}),
        ("m1", "step_finish", "step-finish", {"reason": "tool-calls"}),
        ("m2", "step_start", "step-start", {}),
        ("m2", "step_finish", "step-finish", {"reason": "stop"}),
    ):
        part = {"type": part_type, "messageID": message, "sessionID": "s", **fields}
        print(json.dumps({"type": kind, "sessionID": "s", "part": part}))
    sys.exit(0)
if "test-tool-only-edit" in sys.argv[-1]:
    assert config["permission"]["edit"] == {"*": "deny", "draft.txt": "allow"}
    path = Path("draft.txt")
    assert not path.exists(), "The edit task ran twice"
    path.write_bytes(b"tool-only edit")
    for kind, part_type, fields in (
        ("step_start", "step-start", {}),
        ("tool_use", "tool", {}),
        ("step_finish", "step-finish", {"reason": "stop"}),
    ):
        part = {"type": part_type, "messageID": "m", "sessionID": "s", **fields}
        print(json.dumps({"type": kind, "sessionID": "s", "part": part}))
    sys.exit(0)
if "check-overlap" in sys.argv[-1]:
    launch_dir = Path.cwd().parent / "overlap-fixture"
    (launch_dir / Path.cwd().name).touch()
    deadline = time.monotonic() + 5
    while len(list(launch_dir.iterdir())) < 3:
        assert time.monotonic() < deadline, "Worker processes did not overlap"
        time.sleep(0.02)
if "finish-code-draft" in sys.argv[-1] or "create-code-draft" in sys.argv[-1]:
    assert config["permission"]["edit"] == {"*": "deny", "draft.txt": "allow"}
    target = Path("draft.txt")
    if "finish-code-draft" in sys.argv[-1]:
        assert target.read_bytes() == b"first fragment"
        assert "Continue from the existing worktree" in sys.argv[-1]
        target.write_bytes(b"first fragment plus correction")
        for kind, part_type, fields in (
            ("step_start", "step-start", {}),
            ("text", "text", {"id": "final", "text": "I kept the original fragment and completed the approved change."}),
            ("step_finish", "step-finish", {"reason": "stop"}),
        ):
            part = {"type": part_type, "messageID": "m", "sessionID": "s", **fields}
            print(json.dumps({"type": kind, "sessionID": "s", "part": part}))
        sys.exit(0)
    assert not target.exists()
    target.write_bytes(b"first fragment")
    sys.exit(9)
if "check-stdin-eof" in sys.argv[-1]:
    assert sys.stdin.read() == ""
if "capture-answer" in sys.argv[-1]:
    assert config["permission"]["edit"] == "deny"
    def emit(kind, part_type, **extra):
        part = {"type":part_type, "messageID":"message-1", "sessionID":"session-1", **extra}
        print(json.dumps({"type":kind, "sessionID":"session-1", "part":part}))
    emit("step_start", "step-start")
    emit("text", "text", id="draft", text="This preliminary text stays local.")
    emit("tool_use", "tool", output="This tool output stays local.")
    emit("step_finish", "step-finish", reason="tool-calls")
    emit("step_start", "step-start")
    emit("text", "text", id="answer", text="The README title is Demo. token=private")
    emit("step_finish", "step-finish", reason="stop")
if "diagnostic-timeout" in sys.argv[-1]:
    assert os.environ["XDG_CONFIG_HOME"] == "sandbox-profile"
    print("service=session.prompt private-value-not-for-report", file=sys.stderr, flush=True)
    time.sleep(10)
if "free-usage-limit" in sys.argv[-1]:
    line = 'timestamp=2026-12-02T06:53:08Z level=ERROR message="stream error" providerID=opencode '
    line += 'error.error="AI_APICallError: Free usage limit reached. Free models work in OpenCode"'
    print(line, file=sys.stderr, flush=True)
    time.sleep(10)
if "wait-for-stop" in sys.argv[-1]:
    Path("started").write_text("working")
    time.sleep(10)
if "failover" in sys.argv[-1] and model == "fixture/first":
    Path("partial.txt").write_text("saved fragment")
    print(json.dumps({"type":"error","error":{"name":"InsufficientQuotaError","message":"out of credits"}}))
    sys.exit(1)
if "failover" in sys.argv[-1]:
    assert Path("partial.txt").read_text() == "saved fragment"
time.sleep(0.18)
print(json.dumps({"start": started, "end": time.time(), "model": model}))
"""


class RestrictedReadTests(unittest.TestCase):
    def test_restricted_read_evidence_rejects_successful_out_of_scope_tools(self):
        with TemporaryDirectory() as folder:
            checkout = Path(folder).resolve()
            (checkout / "fixture.txt").write_text("DRAFT\n", encoding="utf-8")
            files = _restricted_read_files(checkout, ["fixture.txt"])

            def event(tool, status, path):
                return json.dumps({"type": "tool_use", "part": {"tool": tool, "state": {
                    "status": status, "input": {"filePath": path}, "output": "private output",
                }}}).encode() + b"\n"

            payload = event("grep", "error", "private.txt") + event("read", "completed", "fixture.txt")
            self.assertEqual(_restricted_read_observations(payload, checkout, files),
                             {"completed_reads": {"fixture.txt": 1}, "failed_reads": 0, "failed_tool_calls": 1})
            for tool, path in (("grep", "fixture.txt"), ("read", "private.txt")):
                with self.subTest(tool=tool), self.assertRaises(WorkerScopeViolation):
                    _restricted_read_observations(event(tool, "completed", path), checkout, files)
            for path in ("*.txt", "../fixture.txt", ".git/config", "sub/../fixture.txt"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    _restricted_read_files(checkout, [path])


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runner = WorkerRunner(self.root / "state")

    def setup_task(self, key, objective="Test fixture"):
        checkout = self.root / key
        checkout.mkdir()
        (checkout / "run").write_text(WORKER, encoding="utf-8")
        for args in (("init", "-qb", "sandbox"), ("config", "user.name", "Fixture"),
                     ("config", "user.email", "fixture@example.invalid"), ("add", "run"),
                     ("commit", "-qm", "Fixture"), ("remote", "add", "origin", f"https://github.com/test/{key}.git")):
            subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)
        task = WorkerTask(key, "TASK-1", checkout, f"test/{key}", "sandbox", objective)
        models = Mock()
        models.provider = "fixture"
        models.settings = {"opencode_executable": sys.executable}
        models.select.return_value = (SimpleNamespace(qualified_id="fixture/first"), "")
        return task, models

    def test_three_worker_processes_overlap_with_independent_logs(self):
        (self.root / "overlap-fixture").mkdir()
        batch = [self.setup_task(f"project-{number}", "check-overlap") for number in range(3)]
        results = self.runner.run_batch(batch, max_workers=3)
        self.assertEqual([result.status for result in results], ["succeeded"] * 3)
        intervals = [json.loads((self.root / "state" / task.project_id / "TASK-1" / "stdout.log").read_text())
                     for task, _ in batch]
        self.assertLess(max(entry["start"] for entry in intervals), min(entry["end"] for entry in intervals))
        with self.assertRaisesRegex(ValueError, "already ran"):
            self.runner.execute(*batch[0])

    def test_model_switch_preserves_worktree_and_logs(self):
        task, models = self.setup_task("switch", "Test failover")
        models.select.side_effect = [(SimpleNamespace(qualified_id="fixture/first"), ""),
                                      (SimpleNamespace(qualified_id="fixture/second"), "")]
        result = self.runner.execute(task, models)
        self.assertEqual((result.status, result.model), ("succeeded", "fixture/second"))
        self.assertEqual(models.record_model_failure.call_args.args[1].kind, "quota")
        self.assertEqual((task.checkout / "partial.txt").read_text(), "saved fragment")
        self.assertEqual(len((self.root / "state/switch/TASK-1/stdout.log").read_text().splitlines()), 2)
        checkpoint = json.loads((self.root / "state/switch/TASK-1/checkpoint.json").read_text())
        self.assertEqual(checkpoint["model_failures"][0]["model"], "fixture/first")
        self.assertGreater(checkpoint["worker_seconds"], 0)
        self.assertIsNotNone(checkpoint["started_at"])

    def test_local_worker_launch_uses_loopback_and_preserves_read_only_permissions(self):
        task, pool = self.setup_task("ollama-launch", "check-local-provider")
        pool.select.return_value = (SimpleNamespace(qualified_id="ollama-local/qwen:4b"), "local_ollama")
        pool.settings["opencode_readonly"] = True
        result = self.runner.execute(task, pool)
        self.assertEqual((result.status, result.model), ("succeeded", "ollama-local/qwen:4b"))

    def test_restricted_worker_launch_records_scope_and_refuses_an_unexpected_completed_tool(self):
        for key, objective in (("scope-allowed", "check-read-scope"),
                               ("scope-rejected", "check-read-scope unexpected-tool")):
            task, pool = self.setup_task(key, objective)
            pool.settings.update(opencode_readonly=True, opencode_read_paths=["run"],
                                 opencode_environment={**os.environ, "OPENCODE_PERMISSION": '{"read":"deny"}'})
            result = self.runner.execute(task, pool)
            checkpoint = json.loads((self.root / "state" / key / "TASK-1" / "checkpoint.json").read_text())
            if key == "scope-allowed":
                self.assertEqual(result.status, "succeeded")
                self.assertEqual(checkpoint["read_observations"],
                                 {"completed_reads": {"run": 1}, "failed_reads": 0, "failed_tool_calls": 0})
            else:
                self.assertEqual((result.status, result.reason), ("failed", "worker_read_scope_unverified"))
                self.assertNotIn("read_observations", checkpoint)

    def test_provider_wait_is_checkpointed_and_does_not_launch(self):
        task, models = self.setup_task("waiting")
        models.select.side_effect = ProviderUnavailable("account_quota_exhausted", retry_at=4_000_000_000)
        self.assertEqual(self.runner.execute(task, models).retry_at, 4_000_000_000)
        models.select.reset_mock()
        self.assertEqual(self.runner.execute(task, models).status, "provider_wait")
        models.select.assert_not_called()
        self.assertFalse((self.root / "state/waiting/TASK-1/stdout.log").exists())

    def test_worker_gets_eof_even_when_the_parent_input_pipe_is_open(self):
        task, models = self.setup_task("noninteractive", "check-stdin-eof")
        real_popen = subprocess.Popen
        started = Mock()
        runner = WorkerRunner(self.root / "state", timeout=4, on_worker_start=started)
        with real_popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                        stdin=subprocess.PIPE) as open_pipe:
            def spawn(*args, **kwargs):
                if args[0][1] == "run":
                    kwargs.setdefault("stdin", open_pipe.stdin)
                    self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                return real_popen(*args, **kwargs)

            try:
                with patch("autodev.worker.subprocess.Popen", side_effect=spawn):
                    result = runner.execute(task, models)
            finally:
                open_pipe.stdin.close()
        self.assertEqual(result.status, "succeeded")
        started.assert_called_once_with(task, "fixture/first")

    def test_zero_exit_without_report_retains_logs_and_does_not_repeat_after_restart(self):
        task, models = self.setup_task("missing-report")
        models.settings.update(capture_worker_answer=True, require_worker_report=True)
        publisher = Mock()
        first = self.runner.execute(task, models, publish=publisher)
        self.assertEqual((first.status, first.reason), ("evidence_missing", "worker_report_missing"))
        logs = self.root / "state/missing-report/TASK-1/stdout.log"
        self.assertTrue(logs.read_bytes())
        restart = WorkerRunner(self.root / "state")
        self.assertEqual(restart.execute(task, models, publish=publisher), first)
        models.select.assert_called_once()
        publisher.assert_not_called()

    def test_tool_only_edit_collects_report_once_without_repeating_the_edit(self):
        for has_report in (True, False):
            with self.subTest(has_report=has_report):
                task, models = self.setup_task(f"report-recovery-{has_report}")
                objective = "test-tool-only-edit" + ("" if has_report else " test-missing-follow-up")
                task = replace(task, objective=objective, repair_paths=("draft.txt",))
                models.settings.update(capture_worker_answer=True, require_worker_report=True)
                publish = Mock()
                result = self.runner.execute(task, models, publish=publish)
                folder = self.root / "state" / task.project_id / task.task_id
                checkpoint = json.loads((folder / "checkpoint.json").read_bytes())
                self.assertTrue((folder / "report-recovery/stdout.log").is_file())
                self.assertEqual((task.checkout / "draft.txt").read_bytes(), b"tool-only edit")
                self.assertEqual((folder / "stdout.log").read_bytes().count(b'"type": "tool_use"'), 1)
                if has_report:
                    self.assertEqual(result.status, "review_queued")
                    self.assertEqual(checkpoint["report_recovery"], "collected")
                    self.assertIn("initial worker returned no written report",
                                  (folder / "worker_answer.txt").read_text())
                    publish.assert_called_once()
                else:
                    self.assertEqual(result.status, "evidence_missing")
                    self.assertEqual(checkpoint["report_recovery"], "missing")
                    self.assertIn("0 nonempty text events", result.detail)
                    publish.assert_not_called()
                models.select.assert_called_once()

    def test_missing_report_diagnostics_omit_raw_tool_errors_and_paths(self):
        event = {"type": "tool_use", "part": {"tool": "write", "state": {
            "status": "error", "error": "Permission denied for secret fixture path",
        }}}
        diagnostic = _report_diagnostic(json.dumps(event).encode())
        self.assertEqual(diagnostic, "Worker emitted 0 nonempty text events. Tool outcomes: write permission error (1).")

    def test_read_only_empty_final_requests_one_fresh_report_on_a_clean_checkout(self):
        for suffix, expected, recovered in (("", "succeeded", "collected"),
                                            (" test-missing-follow-up", "evidence_missing", "missing"),
                                            (" test-dirty-checkout", "evidence_missing", None)):
            with self.subTest(suffix=suffix):
                task, models = self.setup_task(f"read-only-report-{expected}-{recovered}")
                task = replace(task, objective="test-read-only-empty-final" + suffix)
                models.settings.update(opencode_readonly=True, capture_worker_answer=True, require_worker_report=True)
                result = self.runner.execute(task, models)
                self.assertEqual(result.status, expected)
                folder = self.root / "state" / task.project_id / task.task_id
                saved = json.loads((folder / "checkpoint.json").read_bytes())
                self.assertEqual(saved.get("report_recovery"), recovered)
                self.assertEqual((folder / "report-recovery").is_dir(), recovered is not None)
                answer = folder / "worker_answer.txt"
                if recovered == "collected":
                    self.assertIn("I inspected the tracked fixture during this follow-up.", answer.read_text())
                    self.assertNotIn("I will inspect the fixture.", answer.read_text())
                else:
                    self.assertFalse(answer.exists())
                models.select.assert_called_once()

    def test_authenticated_correction_preserves_draft_across_restart_and_publishes_once(self):
        net_task, _ = self.setup_task("repair")
        checkout = net_task.checkout
        remote = self.root / "remote.git"

        def git(path, *args):
            return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

        git(self.root, "init", "-q", "--bare", "-b", "sandbox", str(remote))
        endpoint = f"https://github.com/{net_task.repository}.git"
        git(checkout, "config", f"url.{remote.as_uri()}.pushInsteadOf", endpoint)
        git(checkout, "push", endpoint, "HEAD:refs/heads/sandbox")
        base = git(checkout, "rev-parse", "HEAD")

        class PublishedRef:
            def get(self, route):
                if route.endswith("/git/ref/heads/sandbox"):
                    return {"object": {"type": "commit", "sha": git(remote, "rev-parse", "refs/heads/sandbox")}}
                raise AssertionError(route)

        key = net_task.project_id
        entries = [{"task_id": "TASK-1", "objective": "create-code-draft", "publish_paths": ["draft.txt"],
                    "on_pass": "NEXT"},
                   {"task_id": "NEXT", "objective": "Check the final task"}]
        config = self.root / "pilot.json"
        check = [sys.executable, "-c", "from pathlib import Path; assert Path('draft.txt').read_bytes() "
                 "== b'first fragment plus correction'"]
        config.write_text(json.dumps({"state": "pilot", "projects": [{
            "id": key, "name": key, "repository": net_task.repository, "branch": "sandbox", "checkout": key,
            "evidence_root": "exchange", "publish_readonly": True, "publish_changes": True,
            "publish_worker_answer": True, "allow_dynamic_code_corrections": True,
            "approved_code_paths": ["draft.txt"], "approved_checks": [check],
            "conversation_url": sandbox_conversation(1, key),
            "receipts": {"repository": "owner/reviews", "issue": 1, "author_id": 2, "app_id": 3},
            "opencode": {"provider": "fixture", "credential_profile": "fixture",
                         "settings": {"opencode_executable": sys.executable}},
        }]}))
        pilot = Pilot(config)
        pilot.register()
        plan = StandingPlan(entries, code_corrections=True)
        started = []

        def job(app, entry):
            app.github = PublishedRef()
            return app._worker_job(key, {**entry, "publish_readonly": True, "publish_worker_answer": True,
                                        "require_worker_report": True}, standing=True)

        def runner(app, **options):
            return WorkerRunner(app.root / "workers", on_worker_start=lambda task, _: started.append(task.task_id),
                                **options)

        with patch.object(OpenCodeModels, "select", return_value=(SimpleNamespace(qualified_id="fixture/free"), "")):
            task, models, publish = job(pilot, plan.next_task(pilot.router, key)[0])
            failed = runner(pilot).execute(task, models, publish=publish)
            self.assertEqual(failed.status, "failed")
            draft = checkout / "draft.txt"
            self.assertEqual(draft.read_bytes(), b"first fragment")
            self.assertEqual(git(remote, "rev-parse", "refs/heads/sandbox"), base)
            restarted = Pilot(config)
            restarted.register()
            self.assertEqual(runner(restarted).execute(task, models, publish=publish), failed)
            request = restarted._queue_diagnosis(failed)
            desktop = Mock()
            desktop.submit.return_value = Delivery.SUBMITTED
            restarted.router.pump_one(desktop)
            restarted.router.record_receipt(Receipt(request, request.receipt_source, "diag", "reject",
                                                    "finish-code-draft"))
            self.assertEqual(StandingPlan(entries).next_task(restarted.router, key),
                             (None, "no_approved_correction"))
            static = StandingPlan([
                {**entries[0], "on_reject": "STATIC"},
                {"task_id": "STATIC", "objective": "Correct the draft", "publish_paths": ["draft.txt"]},
                entries[1],
            ], code_corrections=True)
            self.assertEqual(static.next_task(restarted.router, key)[0]["carry_from"], "TASK-1")
            correction, _ = plan.next_task(restarted.router, key)
            self.assertEqual(correction["carry_from"], "TASK-1")
            new, models, publish = job(restarted, correction)
            self.assertEqual(new.repair_paths, ("draft.txt",))
            draft.write_bytes(b"manual replacement")
            with self.assertRaisesRegex(ValueError, "draft changed"):
                runner(restarted).execute(new, models, publish=publish)
            draft.write_bytes(b"first fragment")
            unrelated = checkout / "unrelated.txt"
            unrelated.touch()
            with self.assertRaisesRegex(ValueError, "outside its approved files"):
                runner(restarted).execute(new, models, publish=publish)
            unrelated.unlink()
            git(checkout, "add", "draft.txt")
            with self.assertRaisesRegex(ValueError, "staged changes"):
                runner(restarted).execute(new, models, publish=publish)
            git(checkout, "reset", "-q", "--", "draft.txt")
            with self.assertRaisesRegex(ValueError, "draft changed"):
                runner(restarted, stop_generation=lambda _: 1).execute(new, models, publish=publish)
            self.assertEqual(runner(restarted).execute(new, models, publish=publish).status, "review_queued")
            self.assertEqual(runner(restarted).execute(new, models, publish=publish).status, "review_queued")
        self.assertEqual(started, ["TASK-1", new.task_id])
        outcome = restarted.router.pump_one(desktop)
        self.assertEqual(outcome.task_id, new.task_id)
        self.assertEqual(git(remote, "show", f"{outcome.evidence_commit}:draft.txt"), "first fragment plus correction")
        instruction = json.loads(git(remote, "show", f"{outcome.evidence_commit}:exchange/tasks/{new.task_id}/instruction.json"))
        self.assertEqual(instruction["corrects_task"], "TASK-1")
        restarted.router.record_receipt(Receipt(outcome, outcome.receipt_source, "fixed", "pass"))
        self.assertEqual(plan.next_task(restarted.router, key)[0]["task_id"], "NEXT")

    def test_ignored_required_source_is_reported_before_launch(self):
        task, models = self.setup_task("required-source")
        (task.checkout / "data").mkdir()
        (task.checkout / "data/module.py").write_text("# source\n")
        (task.checkout / ".git/info/exclude").write_text("data/\n")
        with self.assertRaisesRegex(ValueError, "Required source data/module.py is ignored by Git"):
            self.runner.execute(replace(task, required_source_paths=("data/module.py",)), models)
        models.select.assert_not_called()
        self.assertTrue((task.checkout / "data/module.py").is_file())

    def test_publication_failure_can_resume_without_running_opencode_twice(self):
        task, models = self.setup_task("publish")
        publisher = Mock(side_effect=[OSError("Publication interrupted"), None])
        first = self.runner.run_batch([(task, models)], max_workers=1, publishers={"publish": publisher})
        self.assertEqual(first[0].status, "blocked")
        folder = self.root / "state/publish/TASK-1"
        checkpoint = json.loads((folder / "checkpoint.json").read_text())
        self.assertEqual(checkpoint["status"], "succeeded")

        restarted = WorkerRunner(self.root / "state")
        second = restarted.run_batch([(task, models)], max_workers=1, publishers={"publish": publisher})
        self.assertEqual(second[0].status, "review_queued")
        models.select.assert_called_once()
        self.assertEqual([call.args for call in publisher.call_args_list], [(task, folder), (task, folder)])
        self.assertEqual(len((folder / "stdout.log").read_text().splitlines()), 1)

    def test_publication_network_wait_does_not_retry_before_its_checkpoint_time(self):
        task, models = self.setup_task("network")
        publisher = Mock(side_effect=[TransientGitHubError("Temporary failure"), None])
        first = self.runner.execute(task, models, publish=publisher)
        self.assertEqual(first.status, "publication_wait")
        restarted = WorkerRunner(self.root / "state")
        self.assertEqual(restarted.execute(task, models, publish=publisher).retry_at, first.retry_at)
        publisher.assert_called_once()
        with patch("autodev.worker.time.time", return_value=first.retry_at + 1):
            self.assertEqual(restarted.execute(task, models, publish=publisher).status, "review_queued")
        models.select.assert_called_once()

    def test_publication_diagnosis_survives_restart_without_retesting(self):
        task, models = self.setup_task("failed-check")
        publisher = Mock(side_effect=IncompleteTaskEvidence("Approved check 2 exited. Exit code 1."))
        result = self.runner.execute(task, models, publish=publisher)
        self.assertEqual(result.status, "evidence_missing")
        self.assertIn("Exit code 1", result.detail)
        restarted = WorkerRunner(self.root / "state")
        self.assertEqual(restarted.execute(task, models, publish=publisher), result)
        publisher.assert_called_once()
        models.select.assert_called_once()

    def test_capture_prepublication_draft_only_before_a_commit_is_prepared(self):
        for prepared in (False, True):
            with self.subTest(prepared=prepared):
                task, models = self.setup_task(f"prepublish-{prepared}")
                task = replace(task, repair_paths=("draft.txt",))
                draft = task.checkout / "draft.txt"

                def write_draft(*_):
                    draft.write_bytes(b"first fragment")
                    return 0, None

                def incomplete(_task, folder):
                    if prepared:
                        (folder / "publication.json").write_text("{}")
                    raise IncompleteTaskEvidence("Evidence is incomplete.")

                with patch.object(self.runner, "_run", side_effect=write_draft):
                    self.assertEqual(self.runner.execute(task, models, publish=incomplete).status,
                                     "evidence_missing")
                correction = replace(task, task_id="FIX", objective="finish-code-draft", carry_from=task.task_id)
                restarted = WorkerRunner(self.root / "state")
                if prepared:
                    with self.assertRaisesRegex(ValueError, "manual reconciliation"):
                        restarted.execute(correction, models)
                    self.assertEqual(draft.read_bytes(), b"first fragment")
                else:
                    self.assertEqual(restarted.execute(correction, models).status, "succeeded")
                    self.assertEqual(draft.read_bytes(), b"first fragment plus correction")

    def test_timeout_keeps_a_sanitized_startup_stage(self):
        import os
        task, models = self.setup_task("diagnostics", "diagnostic-timeout")
        models.settings["opencode_environment"] = {**os.environ, "XDG_CONFIG_HOME": "sandbox-profile"}
        result = WorkerRunner(self.root / "state", timeout=1).execute(task, models)
        self.assertEqual(result.status, "interrupted")
        self.assertIn("Last startup stage: session.prompt", result.reason)
        self.assertIn("Output bytes: 0.", result.reason)
        self.assertNotIn("private-value-not-for-report", result.reason)

    def test_timeout_cools_the_model_for_the_next_correction_without_cooling_the_provider(self):
        task, _ = self.setup_task("timeout-fallback", "diagnostic-timeout")
        settings = {"opencode_executable": sys.executable, "model_preferred": ["fixture/first"],
                    "opencode_environment": {**os.environ, "XDG_CONFIG_HOME": "sandbox-profile"},
                    "opencode_readonly": True}
        catalog = [ModelInfo.from_payload(f"fixture/{name}", {
            "id": name, "providerID": "fixture",
            "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}},
            "limit": {"context": 200000}, "capabilities": {"toolcall": True},
        }, "verbose") for name in ("first", "second")]
        fresh = DiscoveryResult(models=catalog, source="verbose", refreshed=True, command=[],
                                refresh_error=None, attempted_refresh=True, discovered_at=utc_now())
        runner = WorkerRunner(self.root / "state", timeout=1)
        pool = OpenCodeModels(self.root / "health", "fixture", "fixture-profile", settings)
        with patch("autodev.model_failover.discover_models", return_value=fresh) as discover:
            initial = runner.execute(task, pool)
            self.assertEqual((initial.status, initial.model), ("interrupted", "fixture/first"))
            health = pool.health.load()
            first = health["models"]["fixture/first"]
            self.assertEqual(first["cooldown_reason"], "worker_timeout")
            self.assertGreaterEqual(first["cooldown_seconds"], 300)
            self.assertFalse(health.get("providers"))
            self.assertNotIn("account_quota", health)
            restarted_pool = OpenCodeModels(self.root / "health", "fixture", "fixture-profile", settings)
            discover.return_value = replace(fresh, models=catalog[:1])
            with self.assertRaises(ProviderUnavailable) as wait:
                restarted_pool.select()
            self.assertEqual(wait.exception.reason, "all_free_models_cooling")
            discover.return_value = fresh
            correction = replace(task, task_id="CORRECTION", objective="Read the fixture")
            recovered = runner.execute(correction, restarted_pool)
            self.assertEqual((recovered.status, recovered.model), ("succeeded", "fixture/second"))

    def test_read_only_worker_checkpoints_only_the_final_sanitized_answer(self):
        task, models = self.setup_task("capture", "capture-answer")
        models.settings.update({"capture_worker_answer": True, "opencode_readonly": True})
        result = self.runner.execute(task, models)
        self.assertEqual(result.status, "succeeded")
        folder = self.root / "state/capture/TASK-1"
        path = folder / "worker_answer.txt"
        self.assertEqual(path.read_text(encoding="utf-8"), "The README title is Demo. [REDACTED]\n")
        checkpoint = json.loads((folder / "checkpoint.json").read_text())
        self.assertEqual(checkpoint["worker_answer_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_opencode_free_limit_tries_every_free_model_before_waiting(self):
        task, _ = self.setup_task("quota", "free-usage-limit")
        settings = {"opencode_executable": sys.executable}
        models = OpenCodeModels(self.root / "health", "opencode", "fixture-profile", settings)
        real_popen = subprocess.Popen
        started = Mock()
        free = [f"opencode/fixture-{letter}" for letter in "abcd"]
        catalog = [ModelInfo.from_payload(name, {
            "id": name.split("/")[1], "providerID": "opencode",
            "cost": {"input": cost, "output": 0, "cache": {"read": 0, "write": 0}},
            "limit": {"context": 200000}, "capabilities": {"toolcall": True},
        }, "verbose") for name, cost in [(name, 0) for name in free] + [("opencode/paid", 1)]]
        fresh = DiscoveryResult(models=catalog, source="verbose", refreshed=True, command=[],
                                refresh_error=None, attempted_refresh=True, discovered_at=utc_now())

        def spawn(command, *args, **kwargs):
            if command[1:4] == ["--print-logs", "--log-level", "INFO"]:
                command = [command[0], *command[4:]]
            return real_popen(command, *args, **kwargs)

        runner = WorkerRunner(self.root / "state", timeout=4, on_worker_start=started)
        with (patch("autodev.model_failover.discover_models", return_value=fresh) as discover,
              patch("autodev.worker.subprocess.Popen", side_effect=spawn)):
            result = runner.execute(task, models)
            discover.assert_called_once()
            other_project_pool = OpenCodeModels(self.root / "health", "opencode", "fixture-profile", settings)
            with self.assertRaises(ProviderUnavailable) as queued:
                other_project_pool.select()
        self.assertEqual(result.status, "provider_wait")
        self.assertEqual(result.reason, "all_free_models_cooling")
        self.assertEqual([call.args[1] for call in started.call_args_list], free)
        self.assertNotIn("account_quota", models.health.load())
        self.assertEqual(queued.exception.retry_at, result.retry_at)

    def test_old_model_quota_checkpoint_can_try_an_alternate_immediately(self):
        task, models = self.setup_task("upgrade")
        models.select.side_effect = ProviderUnavailable("setup", retry_at=time.time() + 300)
        self.assertEqual(self.runner.execute(task, models).status, "provider_wait")
        path = self.root / "state/upgrade/TASK-1/checkpoint.json"
        checkpoint = json.loads(path.read_text())
        checkpoint.update({"reason": "opencode_free_usage_limit", "model": "fixture/previous"})
        path.write_text(json.dumps(checkpoint), encoding="utf-8")
        models.select.side_effect = None
        result = self.runner.execute(task, models)
        self.assertEqual(result.status, "succeeded")
        models.select.assert_called_with(tried={"fixture/previous"})
        self.assertEqual(models.record_model_failure.call_args.args[1].message, FREE_LIMIT_MESSAGE)

    def test_clean_read_only_crash_recovers_only_after_the_original_process_is_gone(self):
        task, models = self.setup_task("crash")
        models.select.side_effect = ProviderUnavailable("setup", retry_at=time.time() + 60)
        self.runner.execute(task, models)
        path = self.root / "state/crash/TASK-1/checkpoint.json"
        checkpoint = json.loads(path.read_text())
        checkpoint.update(status="running", retry_at=None, stop_generation=0,
                          worker_process={"pid": 99, "identity": "original"})
        path.write_text(json.dumps(checkpoint), encoding="utf-8")
        models.settings["opencode_readonly"] = True
        models.select.side_effect = None
        models.select.reset_mock()
        with patch("autodev.worker.process_identity", return_value=("live", "original")):
            waiting = self.runner.execute(task, models)
            self.assertEqual(waiting.status, "worker_recovery_wait")
            self.assertGreater(waiting.retry_at, time.time())
            self.assertEqual(json.loads(path.read_text()), checkpoint)
            models.select.assert_not_called()
            with patch("autodev.worker.time.time", return_value=time.time() + self.runner.timeout + 5):
                blocked = self.runner.execute(task, models)
            self.assertEqual((blocked.status, blocked.reason), ("blocked", "prior_worker_exit_unconfirmed"))
            models.select.assert_not_called()
        with patch("autodev.worker.process_identity", return_value=("live", None)):
            with self.assertRaisesRegex(ValueError, "crash reconciliation"):
                self.runner.execute(task, models)
        with patch("autodev.worker.process_identity", return_value=("gone", None)):
            self.assertEqual(self.runner.execute(task, models).status, "succeeded")
        self.assertEqual(json.loads(path.read_text())["crash_recoveries"], 1)

    @unittest.skipUnless(sys.platform in {"linux", "win32"}, "Requires OS process identity support")
    def test_restarted_runner_waits_for_a_real_process_before_selecting_a_model(self):
        task, models = self.setup_task("live-recovery")
        models.select.side_effect = ProviderUnavailable("setup", retry_at=time.time() + 60)
        self.runner.execute(task, models)
        path = self.root / "state/live-recovery/TASK-1/checkpoint.json"
        checkpoint = json.loads(path.read_text())
        models.settings["opencode_readonly"] = True
        models.select.side_effect = None
        models.select.reset_mock()
        restarted = WorkerRunner(self.root / "state")
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as process:
            try:
                state, fingerprint = process_identity(process.pid)
                self.assertEqual(state, "live")
                self.assertIsNotNone(fingerprint)
                checkpoint.update(status="running", retry_at=None, stop_generation=0,
                                  worker_deadline_at=time.time() + 30,
                                  worker_process={"pid": process.pid, "identity": fingerprint})
                path.write_text(json.dumps(checkpoint), encoding="utf-8")
                self.assertEqual(restarted.execute(task, models).status, "worker_recovery_wait")
                self.assertIsNone(process.poll())
                models.select.assert_not_called()
            finally:
                process.terminate()
                process.wait(timeout=5)
        self.assertEqual(restarted.execute(task, models).status, "succeeded")
        models.select.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32" or (sys.platform.startswith("linux") and
                         hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")),
                         "Requires identity-safe process termination")
    def test_restarted_runner_can_stop_only_the_verified_expired_worker(self):
        task, models = self.setup_task("expired-recovery")
        models.select.side_effect = ProviderUnavailable("setup", retry_at=time.time() + 60)
        self.runner.execute(task, models)
        path = self.root / "state/expired-recovery/TASK-1/checkpoint.json"
        checkpoint = json.loads(path.read_text())
        models.select.side_effect = None
        models.select.reset_mock()
        restarted = WorkerRunner(self.root / "state")
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as process:
            try:
                state, identity = process_identity(process.pid)
                self.assertEqual(state, "live")
                self.assertIsNotNone(identity)
                self.assertTrue(stop_expired_worker(process.pid, "different-identity"))
                self.assertIsNone(process.poll())
                checkpoint.update(status="running", retry_at=None, stop_generation=0,
                                  worker_deadline_at=time.time() - 1,
                                  worker_process={"pid": process.pid, "identity": identity})
                path.write_text(json.dumps(checkpoint), encoding="utf-8")
                blocked = restarted.execute(task, models)
                self.assertEqual(blocked.reason, "prior_worker_exit_unconfirmed")
                self.assertIsNone(process.poll())
                models.select.assert_not_called()
                models.settings["opencode_readonly"] = True
                selected_model = models.select.return_value

                def select_after_exit(*args, **kwargs):
                    self.assertNotEqual(process_identity(process.pid)[0], "live")
                    return selected_model

                models.select.side_effect = select_after_exit
                self.assertEqual(restarted.execute(task, models).status, "succeeded")
                models.select.assert_called_once()
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)


    def test_stop_then_immediate_start_still_interrupts_the_owned_worker(self):
        task, models = self.setup_task("stoppable", "wait-for-stop")
        router = ReviewRouter(self.root / "runtime/reviews.sqlite3")
        router.register(task.project_id, task.project_id, task.repository,
                        sandbox_conversation(1, "test"), "fixture")
        runner = WorkerRunner(self.root / "state", timeout=8, mode=router.project_mode,
                              stop_generation=router.stop_generation)
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(runner.execute, task, models)
            deadline = time.monotonic() + 5
            while not (task.checkout / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue((task.checkout / "started").exists())
            router.control("stop", [task.project_id])
            router.control("start", [task.project_id])
            result = work.result(timeout=5)
        self.assertEqual(result.status, "interrupted")
        self.assertEqual(result.reason, "operator_stop_needs_reconciliation")
        with self.assertRaisesRegex(ValueError, "crash reconciliation"):
            runner.execute(task, models)
