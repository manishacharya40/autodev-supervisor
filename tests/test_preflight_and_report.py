from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from autodev.code_preflight import inspect
from autodev.routing import Delivery, Receipt, ReviewRouter
from autodev.run_report import build_report
from autodev.sandbox import sandbox_conversation
from autodev.worker import CodePreflightError, WorkerRunner, WorkerTask, _git


class PreflightAndReportTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_code_preflight_runs_before_the_worker_and_leaves_files_untouched(self):
        path = self.root / "checkout"
        path.mkdir()
        _git(path, "init", "-b", "development")
        _git(path, "remote", "add", "origin", "https://github.com/owner/fixture.git")
        (path / "README.md").write_text("original")
        _git(path, "add", "--", "README.md")
        _git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-m", "fixture")
        project = {"id":"sample", "checkout":str(path), "repository":"owner/fixture", "branch":"development",
                   "publish_changes":True, "publish_readonly":True, "approved_code_paths":["README.md"],
                   "approved_checks":[["python", "-m", "unittest"]]}
        task = {"task_id":"ONE", "objective":"Edit the README", "publish_paths":["README.md"]}
        self.assertTrue(inspect(project, task, self.root, self.root / "workers")["ready"])
        clean = inspect({**project, "approved_checks":[]}, task, self.root, self.root / "workers")
        self.assertIn("Add an approved test command", clean["message"])
        wrong_branch = inspect({**project, "branch":"work"}, task, self.root, self.root / "workers")
        self.assertIn("different branch", wrong_branch["message"])
        (path / "README.md").write_text("existing user edits")
        checked = inspect(project, task, self.root, self.root / "workers")
        self.assertFalse(checked["ready"])
        self.assertIn("existing edits", checked["message"])
        runner = WorkerRunner(self.root / "workers")
        worker_task = WorkerTask("sample", "ONE", path, "owner/fixture", "development", "Edit README",
                                 checkpoint_paths=("README.md",))
        models = Mock()
        with self.assertRaisesRegex(CodePreflightError, "existing edits"):
            runner.execute(worker_task, models)
        models.select.assert_not_called()
        self.assertEqual((path / "README.md").read_text(), "existing user edits")

    def test_download_report_includes_only_selected_project_and_real_receipt_links(self):
        database = self.root / "reviews.sqlite3"
        router = ReviewRouter(database)
        source = "github:owner/receipts:7:2:3"
        router.register("sample", "Fixture", "owner/fixture", sandbox_conversation(1, "fixture"), source)
        router.register("other", "Other", "owner/other", sandbox_conversation(2, "other"), source)
        item = router.enqueue("sample", "TASK-CORRECTION", "owner/fixture", "c" * 40)
        router.pump_one(Mock(submit=Mock(return_value=Delivery.SUBMITTED)))
        router.record_receipt(Receipt(item, source, "1234", "pass"))
        router.enqueue("other", "ANOTHER-PROJECT", "owner/other", "d" * 40)
        router.record_dispatch("sample", "provider_wait", task_id=item.task_id, reason="Free model cooldown")
        row = {"id":"sample", "name":"Fixture | report", "repository":"owner/fixture", "branch":"development",
               "supervisor":{"mode":"running"}, "dispatch":{"state":"plan_complete", "completion":{
                   "passed":0, "corrections_passed":1, "pending_reviews":0,
               }}}
        report = build_report(database, {"observed_at":"2026-12-04T23:00:00Z"}, row)
        self.assertIn("Fixture \\| report", report)
        self.assertIn("https://github.com/owner/receipts/issues/7#issuecomment-1234", report)
        self.assertIn("Correction approvals 1", report)
        self.assertIn("Free model cooldown", report)
        self.assertNotIn("ANOTHER-PROJECT", report)
