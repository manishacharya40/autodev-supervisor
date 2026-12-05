import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from autodev.github import IssueReceiptReader
from autodev.dashboard import snapshot
from autodev.model_failover import atomic_write_json
from autodev.opencode_models import model_preferences, model_preferences_file
from autodev.portable import export_projects, import_projects, restore_checkout
from autodev.routing import ReviewRouter
from autodev.sandbox import sandbox_conversation


class PortableProjectTests(unittest.TestCase):
    def test_portable_copy_keeps_receipt_state_and_omits_worker_logs_and_environment(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            origin = root / "source.json"
            restore = root / "restore.json"
            reader = IssueReceiptReader("owner/repo", 1, 20, 30)
            project = {"id": "demo", "name": "Demo", "repository": "owner/repo", "checkout": str(root / "checkout"),
                       "branch": "development",
                       "conversation_url": sandbox_conversation(1, "demo"),
                       "receipts": {"repository": reader.repository, "issue": reader.issue,
                                    "author_id": reader.author_id, "app_id": reader.app_id},
                       "opencode": {"provider": "opencode", "settings": {"opencode_executable": "local-path",
                                                 "opencode_environment": {"API_KEY": "private-test-value"}}}}
            origin.write_text(json.dumps({"state": "original", "projects": [project]}))
            restore.write_text(json.dumps({"state": "restored", "projects": []}))
            router = ReviewRouter(root / "original/reviews.sqlite3")
            router.register("demo", "Demo", project["repository"], project["conversation_url"], reader.source)
            router.enqueue("demo", "TASK-1", "owner/repo", "a" * 40)
            router.record_dispatch("demo", "running", task_id="TASK-1")
            preferences = {"ollama_fallback": True, "rankings": {"": ["opencode/free", "ollama-local/qwen:4b"]}}
            atomic_write_json(model_preferences_file(root / "original", "demo"), preferences)
            work = root / "original/workers/demo/TASK-1"
            work.mkdir(parents=True)
            (work / "checkpoint.json").write_text("{}")
            (work / "stdout.log").write_text("private log")
            bundle = export_projects(origin)
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
                self.assertNotIn(b"private-test-value", archive.read("projects.json"))
                self.assertNotIn("state/workers/demo/TASK-1/stdout.log", archive.namelist())
            import_projects(restore, bundle)
            self.assertEqual(ReviewRouter(root / "restored/reviews.sqlite3").status()[0]["task_id"], "TASK-1")
            history = snapshot(restore)["projects"][0]["supervisor"]["dispatch_activity"]
            self.assertEqual([(event["task_id"], event["state"]) for event in history], [("TASK-1", "running")])
            self.assertTrue((root / "restored/workers/demo/TASK-1/checkpoint.json").exists())
            self.assertEqual(model_preferences(root / "restored", "demo"), preferences)
            with self.assertRaisesRegex(ValueError, "empty installation"):
                import_projects(restore, bundle)

    def test_import_rejects_archive_path_escape(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "projects.json"
            config.write_text('{"state":"runtime","projects":[]}')
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("projects.json", '{"projects":[]}')
                archive.writestr("state/workers/../../checkpoint.json", "{}")
            with self.assertRaisesRegex(ValueError, "Invalid AutoDev"):
                import_projects(config, buffer.getvalue())
            self.assertFalse((root / "runtime").exists())

    def test_restore_clones_another_checkout_and_rebinds_the_portable_retry(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()

            def git(*args, cwd=source):
                return subprocess.check_output(["git", "-C", str(cwd), *args], text=True,
                                               stderr=subprocess.PIPE).strip()

            git("init", "-b", "development")
            (source / "README.md").write_text("fixture")
            git("add", "README.md")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Initial")
            head = git("rev-parse", "HEAD")
            config = root / "projects.json"
            old = str(root / "missing")
            config.write_text(json.dumps({"state": "runtime", "projects": [
                {"id": "demo", "repository": "owner/repo", "branch": "development", "checkout": old},
            ]}))
            checkpoint = root / "runtime/workers/demo/TASK-1/checkpoint.json"
            checkpoint.parent.mkdir(parents=True)
            checkpoint.write_text(json.dumps({"status": "provider_wait", "identity": {
                "project": "demo", "task": "TASK-1", "checkout": old, "baseline": head,
            }}))
            with patch.dict("autodev.portable.os.environ", {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{source.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/owner/repo.git",
            }):
                restored = restore_checkout(config, "demo")
            self.assertEqual(git("rev-parse", "HEAD", cwd=restored), head)
            self.assertEqual(git("status", "--porcelain", cwd=restored), "")
            self.assertEqual(json.loads(checkpoint.read_text())["identity"]["checkout"], str(restored))
            self.assertEqual(json.loads(config.read_text())["projects"][0]["checkout"], str(restored))
