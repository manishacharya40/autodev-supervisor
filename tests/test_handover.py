import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from autodev.github import IssueReceiptReader
from autodev.handover import HandoverService
from autodev.routing import Delivery, ReviewRouter, desktop_lock
from autodev.sandbox import sandbox_conversation


class HandoverTests(unittest.TestCase):
    def test_verified_snapshot_and_acknowledgment_rebind_the_project_once(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            router = ReviewRouter(root / "reviews.sqlite3")
            reader = IssueReceiptReader("owner/reviews", 1, 20, 30)
            original = sandbox_conversation(1, "test")
            next_url = sandbox_conversation(2, "test")
            router.register("demo", "Test", "owner/repo", original, reader.source)
            service = HandoverService(root, router)
            project = {"id": "demo", "repository": "owner/repo", "branch": "development",
                       "project_memory": {"accepted": ["Phase 1"]}}
            plan = service.prepare(project, next_url)
            self.assertTrue(router.dispatch_snapshot("demo")[1])
            desktop = Mock()
            desktop.send_text.return_value = Delivery.SUBMITTED
            with desktop_lock(router.lock_path):
                self.assertEqual(router.claim_handover(), plan)
                outcome = service.submit(plan, reader, desktop)
                router.finish_handover_send(plan, outcome)
                self.assertIsNone(router.claim_handover())
            url, prompt = desktop.send_text.call_args.args
            self.assertEqual(url, next_url)
            self.assertIn("Phase 1", prompt)
            comment = {"id": 44, "issue_url": "https://api.github.com/repos/owner/reviews/issues/1",
                       "user": {"id": 20}, "performed_via_github_app": {"id": 30},
                       "body": "```autodev-handover\n" + json.dumps(
                           {"challenge": plan.challenge, "snapshot": plan.snapshot_digest}) + "\n```"}
            github = Mock()
            github.get.return_value = [{**comment, "user": {"id": 99}}]
            self.assertFalse(service.acknowledge(plan, reader, github))
            github.get.return_value = [comment]
            self.assertTrue(service.acknowledge(plan, reader, github))
            self.assertTrue(router.has_conversation_binding("demo", original))
            self.assertEqual(router.status()[0]["conversation_url"], next_url)
            self.assertFalse(router.awaiting_handovers())
