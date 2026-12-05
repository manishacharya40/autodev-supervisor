from datetime import UTC, datetime
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from zipfile import ZipFile

from autodev.dashboard import snapshot
from autodev.model_failover import atomic_write_json, iso_at, utc_now
from autodev.phone_alerts import needed_alerts
from autodev.project_templates import ProjectTemplates, project_model_defaults
from autodev.routing import ProjectMode, ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.worker import SAVED_EDITS, WorkerProgress, WorkerTask, _git, save_approved_edits


class OperationalImprovementsTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_worker_progress_ignores_failed_calls_and_repeated_output(self):
        progress = WorkerProgress(self.root, 717, 0)
        failed = b'{"type":"tool_use","part":{"tool":"read","state":{"status":"error"}}}\n'
        okay = b'{"type":"tool_use","part":{"tool":"read","state":{"status":"completed","input":{"file":"x"}}}}\n'
        with BytesIO(failed + okay[:-1]) as stream:
            progress.poll(stream)
            self.assertFalse(progress.recent)
            stream.seek(0, 2)
            stream.write(b"\n" + okay)
            progress.poll(stream)
            self.assertEqual(len(progress.recent), 1)

    def test_stall_alert_uses_last_progress_and_ignores_project_pause(self):
        config = self.root / "projects.json"
        url = sandbox_conversation(1, "fixture")
        router = ReviewRouter(self.root / "runtime" / "reviews.sqlite3")
        router.register("fixture", "Fixture", "owner/fixture", url, "source")
        atomic_write_json(config, {"state":"runtime", "projects":[
            {"id":"fixture","name":"Fixture","repository":"owner/fixture","branch":"test","conversation_url":url}
        ]})
        worker = self.root / "runtime" / "workers" / "fixture" / "TASK"
        atomic_write_json(worker / "checkpoint.json", {
            "identity":{"project":"fixture","task":"TASK"}, "status":"running",
            "updated_at":utc_now(), "worker_process":{"pid":717},
        })
        atomic_write_json(worker / "worker-progress.json", {"pid":717,"observed_at":iso_at(time.time() - 150)})
        state = snapshot(config)
        self.assertTrue(state["projects"][0]["worker"]["progress_stalled"])
        self.assertIn("fixture:TASK:stalled", dict(needed_alerts(state, datetime.now(UTC))))
        router.control("pause", ["fixture"])
        self.assertNotIn("fixture:TASK:stalled", dict(needed_alerts(snapshot(config), datetime.now(UTC))))

    def test_approved_checkpoints_preserve_edits_and_deletions_without_touching_checkout(self):
        checkout = self.root / "checkout"
        state = self.root / "task"
        checkout.mkdir()
        state.mkdir()
        _git(checkout, "init", "-b", "development")
        (checkout / "tracked.txt").write_text("baseline")
        (checkout / "delete.txt").write_text("delete later")
        _git(checkout, "add", "--", "tracked.txt", "delete.txt")
        _git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-m", "baseline")
        head = _git(checkout, "rev-parse", "HEAD")
        task = WorkerTask("fixture", "TASK", checkout, "owner/sandbox", "development", "Change file",
                          checkpoint_paths=("tracked.txt", "delete.txt"))
        (checkout / "tracked.txt").write_text("verified edit")
        (checkout / "delete.txt").unlink()
        before = _git(checkout, "status", "--porcelain")
        save_approved_edits(task, state, head)
        path = state / SAVED_EDITS
        with ZipFile(path) as bundle:
            self.assertEqual(bundle.read("files/tracked.txt"), b"verified edit")
            manifest = json.loads(bundle.read("manifest.json"))
            self.assertIsNone(manifest["snapshot"]["files"]["delete.txt"])
            self.assertEqual(manifest["snapshot"]["baseline"], head)
        self.assertEqual(_git(checkout, "status", "--porcelain"), before)
        original = path.read_bytes()
        (checkout / "outside.txt").write_text("outside scope")
        save_approved_edits(task, state, head)
        self.assertEqual(path.read_bytes(), original)

    def test_templates_only_copy_workflow_and_keep_model_preferences_by_task(self):
        project = {"id":"source", "repository":"private/repo", "conversation_url":"private url",
                   "checkout":"private path", "project_memory":{"secret":"secret"},
                   "publish_changes":True, "approved_code_paths":["README.md"],
                   "approved_checks":[["python","-m","unittest"]],
                   "approved_readonly_plan":[{"task_id":"ONE","objective":"Edit README"}],
                   "opencode":{"provider":"opencode", "credential_profile":"private account",
                               "settings":{"opencode_environment":{"TOKEN":"secret"},
                                           "model_preferred":["opencode/free"], "ollama_fallback":True}}}
        atomic_write_json(self.root / "model-preferences" / "source.json", {
            "rankings":{"ONE":["opencode/worker"],"obsolete":["opencode/other"]}, "ollama_fallback":False,
        })
        templates = ProjectTemplates(self.root)
        saved = templates.save("My Workflow", project, self.root)
        self.assertEqual(templates.list(), [saved])
        template = templates.load(saved["id"])
        for private in ("private", "secret", "TOKEN"):
            self.assertNotIn(private, json.dumps(template))
        self.assertEqual(project_model_defaults(template, project), {
            "rankings":{"":["opencode/free"],"ONE":["opencode/worker"]},"ollama_fallback":True,
        })

    def test_reopened_database_preserves_pause_and_stop(self):
        database = self.root / "reviews.sqlite3"
        router = ReviewRouter(database)
        for index, project in enumerate(("paused", "stopped"), 1):
            router.register(project, project, "owner/fixture", sandbox_conversation(index, "fixture"), "source")
        router.control("pause", ["paused"])
        router.control("stop", ["stopped"])
        reopened = ReviewRouter(database)
        self.assertEqual(reopened.project_mode("paused"), ProjectMode.PAUSED)
        self.assertEqual(reopened.project_mode("stopped"), ProjectMode.STOPPED)
