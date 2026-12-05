from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from autodev import first_run, ollama_models
from autodev.github import IssueReceiptReader
from autodev.model_failover import ModelInfo, atomic_write_json
from autodev.routing import Delivery, Receipt, ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.worker import WORKER_ANSWER, WorkerResult, _git

prepare_local_checkout = first_run.prepare_checkout


class FirstRunTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.config = self.data / "projects.json"
        self.project = {
            "id": "example", "repository": "example/live", "receipts": {"repository": "example/live"},
            "conversation_url": sandbox_conversation(1, "example"),
            "opencode": {"provider": "opencode", "credential_profile": "example", "settings": {}},
        }
        self.write_config([self.project])

    def write_config(self, projects):
        atomic_write_json(self.config, {"projects": projects, "state": "runtime"})

    def successful_worker(self, task, models, *, publish):
        checkout = task.checkout
        if not checkout.exists():
            first_run.prepare_checkout(checkout, None, task.branch)
        folder = self.data / first_run.STATE / "mock-worker"
        folder.mkdir(exist_ok=True)
        (folder / WORKER_ANSWER).write_text("I read the file and found `DRAFT`.\n", encoding="utf-8")
        atomic_write_json(folder / "checkpoint.json", {
            "identity": {"baseline": _git(checkout, "rev-parse", "HEAD")},
            "read_observations": {"completed_reads": {first_run.FILE: 1}},
        })
        publish(task, folder)
        return WorkerResult(task, "review_queued", "opencode/free")

    def test_waits_until_linking_then_runs_once_and_uses_a_separate_checkout(self):
        self.write_config([])
        with patch.object(first_run.WorkerRunner, "execute", side_effect=self.successful_worker) as worker:
            first_run.Verification(self.data, None, Event()).run(self.config)
            worker.assert_not_called()
            self.assertIsNone(first_run.status(self.data))
            self.write_config([self.project])
            first_run.Verification(self.data, None, Event()).run(self.config)
            first_run.Verification(self.data, None, Event()).run(self.config)
        worker.assert_called_once()
        result = first_run.status(self.data)
        self.assertTrue(result["complete"])
        self.assertEqual({key: check["state"] for key, check in result["checks"].items()}, {
            "opencode": "passed", "chatgpt": "unavailable", "telegram": "unavailable", "ollama": "unavailable",
        })
        target = self.data / first_run.STATE / "checkout"
        self.assertEqual(_git(target, "show", "HEAD:RECOVERY_TEST.txt"), "DRAFT")
        self.assertFalse((self.data / "runtime" / "reviews.sqlite3").exists())

    def test_linking_a_chat_starts_checks_without_creating_a_live_project(self):
        self.write_config([])
        first_run.link(self.data, self.project["conversation_url"])
        with patch.object(first_run, "find_opencode", return_value=Path("opencode.exe")), \
                patch.object(first_run.WorkerRunner, "execute", side_effect=self.successful_worker) as worker:
            first_run.Verification(self.data, None, Event()).run(self.config)
        worker.assert_called_once()
        self.assertTrue(first_run.status(self.data)["complete"])
        self.assertFalse((self.data / "runtime" / "reviews.sqlite3").exists())

    def test_rechecks_saved_installation_after_an_answer_format_failure(self):
        root = self.data / first_run.STATE
        folder = root / "workers" / first_run.PROJECT / first_run.TASK
        folder.mkdir(parents=True)
        prepare_local_checkout(root / "checkout", None, "autodev-install-previous")
        (folder / WORKER_ANSWER).write_bytes(b"The file contains **DRAFT**.\r\n")
        atomic_write_json(folder / "checkpoint.json", {
            "status": "succeeded", "model": "opencode/free",
            "identity": {"baseline": _git(root / "checkout", "rev-parse", "HEAD"),
                         "objective": first_run.LEGACY_OBJECTIVE},
            "read_observations": {"completed_reads": {first_run.FILE: 1}},
        })
        atomic_write_json(root / "status.json", {
            "run": "previous", "conversation_url": self.project["conversation_url"], "complete": True,
            "checks": {
                "opencode": {"state": "failed", "detail": first_run.ANSWER_MISMATCH},
                "chatgpt": {"state": "unavailable"},
                "telegram": {"state": "unavailable"},
                "ollama": {"state": "unavailable"},
            },
        })
        with patch.object(first_run.WorkerRunner, "_execute") as execute:
            first_run.Verification(self.data, None, Event()).run(self.config)
            execute.assert_not_called()
        result = first_run.status(self.data)
        self.assertTrue(result["complete"])
        self.assertEqual(result["checks"]["opencode"]["state"], "passed")

    def test_installation_still_requires_a_recorded_read_and_unmodified_checkout(self):
        checkout = self.data / "checkout"
        prepare_local_checkout(checkout, None, "install-fixture")
        task = SimpleNamespace(checkout=checkout)
        verification = first_run.Verification(self.data, None, Event())
        checkpoint = {"identity": {"baseline": _git(checkout, "rev-parse", "HEAD")},
                      "read_observations": {"completed_reads": {first_run.FILE: 0}}}
        atomic_write_json(self.data / "checkpoint.json", checkpoint)
        with self.assertRaisesRegex(ValueError, "verify that OpenCode read"):
            verification.validate_worker(task, self.data)
        checkpoint["read_observations"]["completed_reads"][first_run.FILE] = 1
        atomic_write_json(self.data / "checkpoint.json", checkpoint)
        (checkout / first_run.FILE).write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "checkout contains changes"):
            verification.validate_worker(task, self.data)

    def test_sandbox_review_uses_isolated_queue_and_requires_bound_receipt(self):
        origin = self.data / "fixture-origin"
        prepare_local_checkout(origin, None, "fixture")
        fixture = {"repository": "example/sandbox", "branch": "fixture", "seed_commit": _git(origin, "rev-parse", "HEAD"),
                   "issue": 1, "preflight_author": 2, "preflight_comment": 3}
        reader = IssueReceiptReader(fixture["repository"], 1, 2, 4)
        stop = Event()

        def actual_fixture(checkout, _fixture, branch):
            subprocess.run(["git", "clone", str(origin), str(checkout)], check=True, capture_output=True)
            _git(checkout, "switch", "-c", branch)

        def publish(task, folder, root, router, github, **kwargs):
            return router.enqueue(task.project_id, task.task_id, task.repository, "a" * 40)

        with patch.object(first_run, "prepare_checkout", side_effect=actual_fixture), \
                patch.object(first_run, "preflight_reader", return_value=reader), \
                patch.object(first_run, "ensure_branch"), \
                patch.object(first_run.WorkerRunner, "execute", side_effect=self.successful_worker), \
                patch.object(first_run, "publish_readonly", side_effect=publish), \
                patch.object(first_run.WindowsDesktop, "submit", return_value=Delivery.SUBMITTED) as submit, \
                patch.object(IssueReceiptReader, "find", side_effect=lambda _, review: Receipt(
                    review, reader.source, "42", "pass")), patch.object(stop, "wait", return_value=False):
            first_run.Verification(self.data, fixture, stop).run(self.config)
        submit.assert_called_once()
        status = first_run.status(self.data)
        self.assertEqual(status["checks"]["chatgpt"]["state"], "passed")
        self.assertIn("42", status["checks"]["chatgpt"]["detail"])
        isolated = ReviewRouter(self.data / first_run.STATE / "reviews.sqlite3")
        self.assertEqual(isolated.status()[0]["verdict"], "pass")
        self.assertFalse((self.data / "runtime" / "reviews.sqlite3").exists())

    def test_ollama_generation_uses_preferred_local_model(self):
        preferred = ModelInfo.from_payload("ollama-local/second", {}, "local")
        first = ModelInfo.from_payload("ollama-local/first", {}, "local")
        with patch.object(ollama_models, "local_models", return_value=[first, preferred]), \
                patch.object(ollama_models, "_json_request", return_value={"done": True, "response": "OK"}) as api:
            self.assertEqual(ollama_models.test_generation([preferred.qualified_id]), preferred.qualified_id)
        self.assertEqual(api.call_args.args[0], "/api/generate")
        self.assertEqual(api.call_args.args[1]["model"], "second")

    def test_checkout_uses_pinned_seed_after_the_sandbox_branch_advances(self):
        origin = self.data / "origin"
        prepare_local_checkout(origin, None, "fixture")
        seed = _git(origin, "rev-parse", "HEAD")
        (origin / first_run.FILE).write_text("A later change\n", encoding="utf-8")
        _git(origin, "-c", "user.name=AutoDev", "-c", "user.email=autodev@localhost",
             "commit", "-am", "Advance the fixture branch")
        with patch.object(first_run, "checkout_evidence", side_effect=lambda _, path: subprocess.run(
                ["git", "clone", "--branch", "fixture", str(origin), str(path)], check=True, capture_output=True)):
            checkout = self.data / "isolated"
            first_run.prepare_checkout(checkout, {"seed_commit": seed}, "autodev-install-fixture")
        self.assertEqual(_git(checkout, "rev-parse", "HEAD"), seed)
        self.assertEqual((checkout / first_run.FILE).read_text(encoding="utf-8").strip(), "DRAFT")
