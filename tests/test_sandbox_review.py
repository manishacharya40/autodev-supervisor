from pathlib import Path
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from autodev.desktop import WindowsDesktop
from autodev.sandbox import sandbox_conversation
from autodev.sandbox_review import find_opencode, preflight_reader, run_worker


class SandboxReviewTests(unittest.TestCase):
    def test_preflight_requires_the_pinned_comment_author_and_an_app(self):
        fixture = {"repository": "owner/sandbox", "issue": 1, "preflight_comment": 20, "preflight_author": 30}
        comment = {"id": 20, "issue_url": "https://api.github.com/repos/owner/sandbox/issues/1",
                   "body": "AUTODEV PREFLIGHT OK", "user": {"id": 30}, "performed_via_github_app": {"id": 40}}
        github = Mock()
        github.get.return_value = comment
        self.assertEqual(preflight_reader(github, fixture).source, "github:owner/sandbox:1:30:40")
        github.get.assert_called_once_with("repos/owner/sandbox/issues/comments/20")
        for field, bad in (("performed_via_github_app", None), ("user", {"id": 31}), ("id", 21)):
            with self.subTest(field=field):
                github.get.return_value = {**comment, field: bad}
                with self.assertRaises(ValueError):
                    preflight_reader(github, fixture)

    def test_chat_discovery_requests_only_read_only_route_lookup(self):
        url = sandbox_conversation(1, "example")
        completed = SimpleNamespace(returncode=0, stdout=(url + "\r\n").encode("ascii"))
        with (patch("autodev.desktop.WINDOWS", True),
              patch.object(WindowsDesktop, "_run_helper", return_value=completed) as run):
            self.assertEqual(WindowsDesktop.discover_open_chat(), url)
            run.assert_called_once_with({"discover": True})

    def test_workflow_launcher_publishes_completed_worker_evidence_with_free_provider(self):
        fixture = {"repository": "owner/sandbox", "branch": "pilot", "task": "TASK-1",
                   "objective": "Read only", "evidence_root": "exchange"}
        with (TemporaryDirectory() as temp, patch("autodev.sandbox_review.shutil.which") as which,
              patch.dict("autodev.sandbox_review.os.environ", clear=True),
              patch("autodev.sandbox_review.WorkerRunner") as runner,
              patch("autodev.sandbox_review.OpenCodeModels") as models,
              patch("autodev.sandbox_review.publish_readonly") as publish, patch("builtins.print")):
            root = Path(temp)
            executable = root / "opencode.exe"
            executable.touch()
            which.return_value = str(executable)
            folder = root / "completed"
            router, github = Mock(), Mock()

            def execute(task, pool, *, publish):
                self.assertEqual(task.task_id, "TASK-1")
                self.assertIs(pool, models.return_value)
                publish(task, folder)
                return SimpleNamespace(status="review_queued")

            runner.return_value.execute.side_effect = execute
            result = run_worker(fixture, root, root / "checkout", "demo", router, github)
            self.assertIs(result, publish.return_value)
            self.assertEqual(models.call_args.args[1], "opencode")
            self.assertTrue(models.call_args.args[3]["opencode_diagnostics"])
            self.assertEqual(models.call_args.args[3]["opencode_environment"]["XDG_CONFIG_HOME"],
                             str(root / "opencode" / "config"))
            self.assertEqual(publish.call_args.args[1:], (folder, "exchange", router, github))

    def test_workflow_retries_the_same_task_at_the_recorded_provider_retry_time(self):
        fixture = {"repository": "owner/sandbox", "branch": "pilot", "task": "TASK-1",
                   "objective": "Read only", "evidence_root": "exchange"}
        with (patch("autodev.sandbox_review.find_opencode", return_value=Path("opencode.exe")),
              patch("autodev.sandbox_review.WorkerRunner") as runner,
              patch("autodev.sandbox_review.OpenCodeModels"),
              patch("autodev.sandbox_review.publish_readonly") as publisher,
              patch("autodev.sandbox_review.time.time", return_value=1000),
              patch("autodev.sandbox_review.time.sleep") as sleep, patch("builtins.print")):
            execution = runner.return_value.execute

            def execute(task, _models, *, publish):
                if execution.call_count == 1:
                    return SimpleNamespace(status="provider_wait", reason="opencode_free_usage_limit",
                                           retry_at=1300)
                publish(task, Path("completed"))
                return SimpleNamespace(status="review_queued")

            execution.side_effect = execute
            result = run_worker(fixture, Path("state"), Path("checkout"), "demo", Mock(), Mock())
            self.assertIs(result, publisher.return_value)
            sleep.assert_called_once_with(300)
            self.assertEqual(execution.call_args_list[0].args[0], execution.call_args_list[1].args[0])
            publisher.assert_called_once()
    def test_finds_open_code_from_an_existing_installation_config(self):
        with (TemporaryDirectory() as temp, patch("autodev.sandbox_review.shutil.which", return_value=None),
              patch.dict("autodev.sandbox_review.os.environ", clear=True),
              patch("autodev.sandbox_review.Path.home", return_value=Path(temp))):
            root = Path(temp)
            config = root / "existing.json"
            executable = root / "existing-opencode.exe"
            executable.touch()
            config.write_text(json.dumps({"opencode_executable": str(executable)}), encoding="utf-8-sig")
            self.assertEqual(find_opencode({"opencode_installation_config": config.name}), executable.resolve())

    def test_finds_native_npm_install_without_executing_the_shim(self):
        with (TemporaryDirectory() as temp, patch("autodev.sandbox_review.shutil.which") as which,
              patch.dict("autodev.sandbox_review.os.environ", clear=True),
              patch("autodev.sandbox_review.platform.machine", return_value="AMD64"),
              patch("autodev.sandbox_review.Path.home", return_value=Path(temp))):
            root = Path(temp)
            shim = root / "opencode.cmd"
            which.side_effect = [None, str(shim)]
            executable = root / "node_modules/opencode-ai/node_modules/opencode-windows-x64/bin/opencode.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            self.assertEqual(find_opencode({}), executable.resolve())
