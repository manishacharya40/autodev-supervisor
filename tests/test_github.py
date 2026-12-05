from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from autodev.github import Evidence, GitHubReader, IssueReceiptReader, REQUIRED, _review_digest
from autodev.routing import ReviewRouter
from autodev.sandbox import SimulatedDesktop, sandbox_conversation


class GitHubEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        self.git("init", "-q", "-b", "development")
        self.git("config", "user.name", "AutoDev Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("commit", "-qm", "Code revision", "--allow-empty")
        self.code = self.git("rev-parse", "HEAD")
        self.router = ReviewRouter(root / "reviews.sqlite3")
        self.evidence = Evidence("sandbox/repository", "development", self.checkout, "exchange")
        self.reader = IssueReceiptReader("sandbox/receipts", 11, 991, 992)
        self.router.register("sample", "Sample project", self.evidence.repository,
                             sandbox_conversation(1, "sample"), self.reader.source)
        self.path = self.checkout / "exchange/tasks/BUILD-1"
        self.path.mkdir(parents=True)
        self.status = {"task_id": "BUILD-1", "status": "COMPLETED", "review_branch": "development",
                       "evidence_path": "exchange/tasks/BUILD-1", "commit_after": self.code}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.checkout), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def publish_fixture(self, *, tamper=False, extra=False, test_content=b"Fixture content\n"):
        for file in REQUIRED:
            (self.path / file).write_bytes(b"Fixture content\n")
        (self.path / "status.json").write_text(json.dumps(self.status), encoding="utf-8")
        (self.path / "commit_hash.txt").write_text(self.code + "\n", encoding="utf-8")
        (self.path / "test_results.md").write_bytes(test_content)
        entries = []
        for file in sorted(self.path.iterdir()):
            data = file.read_bytes()
            entries.append({"path": file.name, "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest()})
        manifest = {"files": entries, "file_count": len(entries)}
        (self.path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        if tamper:
            (self.path / "test_results.md").write_bytes(b"Altered content\n")
        if extra:
            (self.path / "unlisted.md").write_bytes(b"Unlisted\n")
        self.git("add", "--all")
        self.git("commit", "-qm", "Published evidence")
        return self.git("rev-parse", "HEAD")

    def enqueue(self, sha, gh):
        return self.evidence.enqueue(self.router, gh, "sample", "BUILD-1", sha)

    @staticmethod
    def gh(sha):
        return Mock(spec=GitHubReader, **{"get.return_value": {"object": {"type": "commit", "sha": sha}}})

    def test_pinned_evidence_and_connector_receipt_close_review(self):
        sha = self.publish_fixture()
        gh = self.gh(sha)
        result = self.enqueue(sha, gh)
        self.assertEqual(self.enqueue(sha, gh), result)
        self.router.pump_one(SimulatedDesktop())

        prompt = self.reader.review_prompt(result, "exchange")
        self.assertIn(f"/tree/{sha}/exchange/tasks/BUILD-1", prompt)
        self.assertNotIn(result.conversation_url, prompt)
        self.assertNotIn('"binding"', prompt)
        self.assertIn("Use reject with a correction when the evidence shows a scope violation", prompt)
        self.assertIn("Use withhold when safe corrective work cannot proceed", prompt)
        comment = {
            "id": 76,
            "issue_url": "https://api.github.com/repos/sandbox/receipts/issues/11",
            "user": {"id": 991},
            "performed_via_github_app": {"id": 992},
            "body": re.search(r"```autodev-receipt[\s\S]*", prompt)[0].replace('"withhold"', '"pass"'),
        }
        gh.get.return_value = comment
        receipt = self.reader.read(gh, result, 76)
        self.assertTrue(self.router.record_receipt(receipt))
        self.assertEqual(self.router.activity()[-1]["state"], "reviewed")

        for update in ({"user": {"id": 123}},
                       {"performed_via_github_app": None},
                       {"issue_url": "https://api.github.com/repos/sandbox/receipts/issues/12"}):
            gh.get.return_value = {**comment, **update}
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, "Unexpected receipt"):
                self.reader.read(gh, result, 76)
        gh.get.return_value = {**comment, "body": comment["body"].replace(result.request_id, "wrong-request")}
        with self.assertRaisesRegex(ValueError, "exact review request"):
            self.reader.read(gh, result, 76)

    def test_rejects_evidence_outside_published_branch(self):
        sha = self.publish_fixture()
        gh = self.gh("f" * 40)
        gh.get.side_effect = [
            {"object": {"type": "commit", "sha": "f" * 40}},
            {"status": "diverged", "merge_base_commit": {"sha": self.code}},
        ]
        with self.assertRaisesRegex(ValueError, "outside the configured published branch"):
            self.enqueue(sha, gh)
        self.assertEqual(self.router.activity(), [])

    def test_accepts_immutable_ancestor_of_current_branch_head(self):
        sha = self.publish_fixture()
        gh = self.gh("f" * 40)
        gh.get.side_effect = [
            {"object": {"type": "commit", "sha": "f" * 40}},
            {"status": "ahead", "merge_base_commit": {"sha": sha}},
        ]
        self.assertEqual(self.enqueue(sha, gh).evidence_commit, sha)

    def test_rejects_placeholder_test_report_even_when_manifest_matches(self):
        sha = self.publish_fixture(test_content=b"TODO\n")
        with self.assertRaisesRegex(ValueError, "placeholder: test_results.md"):
            self.enqueue(sha, self.gh(sha))
        self.assertFalse(self.router.activity())

    def test_failure_review_receipt_with_correction_is_verified_on_the_configured_issue(self):
        review = self.router.enqueue("sample", "BUILD-1", self.evidence.repository, "", failure="evidence missing")
        prompt = self.reader.review_prompt(review, "exchange")
        self.assertIn("No evidence commit is asserted", prompt)
        self.assertIn("Do not direct the worker to look for local supervisor logs outside that checkout", prompt)
        self.assertNotIn("/tree/", prompt)
        self.router.pump_one(SimulatedDesktop())
        payload = {"request_id": review.request_id, "verdict": "reject",
                   "correction": "Read the previous result and provide the missing test report."}
        comment = {"id": 42, "issue_url": "https://api.github.com/repos/sandbox/receipts/issues/11",
                   "user": {"id": 991}, "performed_via_github_app": {"id": 992},
                   "body": f"Diagnosed.\n```autodev-receipt\n{json.dumps(payload)}\n```"}
        unrelated = {**comment, "id": 43, "body": comment["body"].replace(
            "Diagnosed.", f"Earlier review {review.request_id} was diagnosed."
        ).replace(json.dumps(payload), json.dumps({**payload, "request_id": "ar2-other-request"}))}
        gh = Mock(spec=GitHubReader, **{"get.return_value": [unrelated, comment]})
        receipt = self.reader.find(gh, review)
        gh.get.return_value = [comment, {**comment, "id": 44}]
        with self.assertRaisesRegex(ValueError, "Multiple authenticated comments"):
            self.reader.find(gh, review)
        self.assertTrue(self.router.record_receipt(receipt))
        self.assertEqual(receipt.correction, payload["correction"])
        self.assertEqual(self.router.dispatch_snapshot("sample")[2]["BUILD-1"]["correction"], payload["correction"])

    def test_saved_legacy_review_still_requires_its_exact_digest(self):
        review = self.router.enqueue("sample", "BUILD-1", self.evidence.repository, "a" * 40)
        legacy = replace(review, request_id="c" * 32)
        prompt = self.reader.review_prompt(legacy, "exchange")
        digest = _review_digest(legacy)
        self.assertIn(digest, prompt)
        comment = {"id": 76, "issue_url": "https://api.github.com/repos/sandbox/receipts/issues/11",
                   "user": {"id": 991}, "performed_via_github_app": {"id": 992},
                   "body": re.search(r"```autodev-receipt[\s\S]*", prompt)[0].replace('"withhold"', '"pass"')}
        gh = Mock(spec=GitHubReader, **{"get.return_value": comment})
        self.assertEqual(self.reader.read(gh, legacy, 76).review, legacy)
        payload = {"request_id": legacy.request_id, "verdict": "pass"}
        gh.get.return_value = {**comment, "body": f"```autodev-receipt\n{json.dumps(payload)}\n```"}
        with self.assertRaisesRegex(ValueError, "exact review request"):
            self.reader.read(gh, legacy, 76)

    def test_rejects_manifest_hash_mismatch(self):
        sha = self.publish_fixture(tamper=True)
        with self.assertRaisesRegex(ValueError, "Evidence hash mismatch"):
            self.enqueue(sha, self.gh(sha))
        self.assertEqual(self.router.activity(), [])

    def test_rejects_unlisted_file_even_if_listed_hashes_match(self):
        sha = self.publish_fixture(extra=True)
        with self.assertRaisesRegex(ValueError, "complete evidence tree"):
            self.enqueue(sha, self.gh(sha))
        self.assertEqual(self.router.activity(), [])

    def test_cli_adapter_uses_read_only_method(self):
        with patch("autodev.github.subprocess.run") as run:
            run.return_value.stdout = b'{"id": 76}'
            self.assertEqual(GitHubReader().get("repos/sandbox/receipts/issues/comments/76"), {"id": 76})
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--hostname", "github.com", "--method", "GET",
            "repos/sandbox/receipts/issues/comments/76",
        ])
