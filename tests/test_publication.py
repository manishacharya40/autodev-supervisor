import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from autodev.publication import _normalize_json_whitespace, publish_readonly
from autodev.routing import ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.worker import WorkerTask


class PublicationTests(unittest.TestCase):
    def test_json_whitespace_fix_changes_no_values_and_preserves_other_paths(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            valid = b'{\r\n  "value": "  test  "  \r\n} \r\n\r\n'
            invalid = b'{"bad": "something  \n"}   \n'
            files = {"approved.json": valid, "other.json": valid, "invalid.json": invalid,
                     "README.md": b"Keep the Markdown hard break.  \n"}
            for name, content in files.items():
                (root / name).write_bytes(content)
            _normalize_json_whitespace(root, ["approved.json", "invalid.json", "README.md"])
            fixed = (root / "approved.json").read_bytes()
            self.assertEqual(fixed, b'{\r\n  "value": "  test  "\r\n}\r\n')
            self.assertEqual(json.loads(fixed), json.loads(valid))
            for name in files.keys() - {"approved.json"}:
                self.assertEqual((root / name).read_bytes(), files[name])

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
            git(checkout, "remote", "add", "origin", "https://github.com/sandbox/demo.git")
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

            third = completed("JOB-3")
            worker_file = third[1] / "checkpoint.json"
            worker = json.loads(worker_file.read_text(encoding="utf-8"))
            answer_path = third[1] / "worker_answer.txt"
            answer_path.write_bytes(b"The README title is original.\n")
            with self.assertRaisesRegex(ValueError, "No final OpenCode answer"):
                publish_readonly(*third, "exchange", router, PublishedRef(), include_answer=True)
            worker["worker_answer_sha256"] = hashlib.sha256(answer_path.read_bytes()).hexdigest()
            worker_file.write_text(json.dumps(worker), encoding="utf-8")
            published = publish_readonly(*third, "exchange", router, PublishedRef(), include_answer=True)
            self.assertEqual(
                git(remote, "show", f"{published.evidence_commit}:exchange/tasks/JOB-3/worker_answer.txt"),
                "The README title is original.",
            )
            answer_path.write_bytes(b"unverified replacement")
            with self.assertRaisesRegex(ValueError, "does not match"):
                publish_readonly(*third, "exchange", router, PublishedRef(), include_answer=True)

            fourth = completed("JOB-4")
            (checkout / "README.md").write_text("approved update\n", encoding="utf-8")
            command = ((sys.executable, "-c", "from pathlib import Path; assert 'approved' in Path('README.md').read_text()"),)
            with self.assertRaisesRegex(ValueError, "unapproved"):
                publish_readonly(*fourth, "exchange", router, PublishedRef(), approved_paths=("other.txt",))
            (checkout / "README.md").write_text("approved update \n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "staged whitespace check"):
                publish_readonly(*fourth, "exchange", router, PublishedRef(),
                                 approved_paths=("README.md",), checks=command)
            self.assertEqual((checkout / "README.md").read_text(encoding="utf-8"), "approved update \n")
            self.assertFalse((fourth[1] / "checks.json").exists())
            (checkout / "README.md").write_text("approved update\n", encoding="utf-8")
            code_review = publish_readonly(*fourth, "exchange", router, PublishedRef(),
                                           approved_paths=("README.md",), checks=command)
            self.assertEqual(git(remote, "show", f"{code_review.evidence_commit}:README.md"), "approved update")
            status = json.loads(git(remote, "show",
                                    f"{code_review.evidence_commit}:exchange/tasks/JOB-4/status.json"))
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), status["commit_after"])
            self.assertEqual(git(checkout, "status", "--porcelain"), "")
            self.assertIn("locally approved checks",
                          git(remote, "show", f"{code_review.evidence_commit}:exchange/tasks/JOB-4/test_results.md"))
            self.assertEqual(json.loads((fourth[1] / "checks.json").read_text())["results"][0]["exit_code"], 0)
            self.assertEqual(publish_readonly(*fourth, "exchange", router, PublishedRef(),
                                             approved_paths=("README.md",), checks=command), code_review)
