import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from autodev.publication import publish_readonly
from autodev.routing import ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.worker import WorkerTask


class PublicationTests(unittest.TestCase):
    def test_push_recovers_before_enqueue_and_subsequent_evidence_preserves_checkout(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            checkout = root / "checkout"
            remote = root / "remote.git"

            def git(path, *args):
                return subprocess.check_output(
                    ["git", "-C", str(path), *args], text=True, stderr=subprocess.PIPE,
                ).strip()

            git(root, "init", "-b", "pilot", str(checkout))
            git(root, "init", "--bare", str(remote))
            (checkout / "README.md").write_text("original\n", encoding="utf-8")
            git(checkout, "add", "README.md")
            git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-m", "Initial")
            baseline = git(checkout, "rev-parse", "HEAD")
            git(checkout, "config", f"url.{remote.as_uri()}.insteadOf", "https://github.com/sandbox/demo.git")
            git(checkout, "push", "https://github.com/sandbox/demo.git", "HEAD:refs/heads/pilot")
            router = ReviewRouter(root / "reviews.sqlite3")
            router.register("demo", "Demo", "sandbox/demo", sandbox_conversation(2, "demo"), "fixture")

            class PublishedRef:
                def get(self, endpoint):
                    if endpoint.endswith("/git/ref/heads/pilot"):
                        return {"object": {"type": "commit", "sha": git(remote, "rev-parse", "refs/heads/pilot")}}
                    start, end = endpoint.rsplit("/", 1)[-1].split("...")
                    git(remote, "merge-base", "--is-ancestor", start, end)
                    return {"status": "ahead", "merge_base_commit": {"sha": start}}

            def completed(task_id):
                task = WorkerTask("demo", task_id, checkout, "sandbox/demo", "pilot", "Read the fixture")
                folder = root / task_id
                folder.mkdir()
                worker = {"identity": {"project": "demo", "task": task_id, "checkout": str(checkout.resolve()),
                                       "baseline": baseline, "repository": "sandbox/demo", "branch": "pilot",
                                       "objective": task.objective}, "status": "succeeded", "model": "free/fixture"}
                (folder / "checkpoint.json").write_text(json.dumps(worker), encoding="utf-8")
                return task, folder

            first = completed("JOB-1")
            with patch("autodev.publication.Evidence.enqueue", side_effect=OSError("Interrupted after push")):
                with self.assertRaisesRegex(OSError, "Interrupted"):
                    publish_readonly(*first, "exchange", router, PublishedRef())
            pushed = git(remote, "rev-parse", "refs/heads/pilot")
            self.assertNotEqual(pushed, baseline)
            review = publish_readonly(*first, "exchange", router, PublishedRef())
            self.assertEqual(review.evidence_commit, pushed)
            second = completed("JOB-2")
            (checkout / "scratch.txt").write_text("unapproved edit", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "checkout changes"):
                publish_readonly(*second, "exchange", router, PublishedRef())
            (checkout / "scratch.txt").unlink()
            later = publish_readonly(*second, "exchange", router, PublishedRef())
            self.assertNotEqual(later.evidence_commit, pushed)
            self.assertEqual(publish_readonly(*first, "exchange", router, PublishedRef()), review)
            self.assertEqual(git(remote, "rev-parse", "refs/heads/pilot"), later.evidence_commit)
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), baseline)
            self.assertEqual(git(checkout, "status", "--porcelain"), "")
