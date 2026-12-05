from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from autodev.github import IssueReceiptReader
from autodev.handover import HandoverService
from autodev.routing import Delivery, ProjectMode, ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.supervisor_briefing import startup_prompt


class SupervisorBriefingTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.router = ReviewRouter(self.root / "reviews.sqlite3")
        self.reader = IssueReceiptReader("owner/sandbox", 1, 2, 3)
        self.primary = sandbox_conversation(1, "sandbox")
        self.backup = sandbox_conversation(2, "sandbox")
        self.project = {"id": "fixture", "repository": "owner/sandbox", "branch": "development",
                        "approved_readonly_plan": [{"task_id": "FIRST-TASK"}]}
        self.router.register("fixture", "Fixture", "owner/sandbox", self.primary, self.reader.source,
                             brief_before_start=True)

    def test_project_waits_for_briefing_before_running(self):
        self.router.control("start", ["fixture"])
        self.assertEqual(self.router.project_mode("fixture"), ProjectMode.STOPPED)
        with self.assertRaisesRegex(ValueError, "Start the primary"):
            HandoverService(self.root, self.router).prepare(self.project, self.backup)
        transport = Mock(side_effect=[Delivery.BLOCKED_BEFORE_SEND, Delivery.SUBMITTED])
        self.router.start_with_briefing("fixture", transport)
        self.assertEqual(self.router.project_mode("fixture"), ProjectMode.STOPPED)
        self.router.start_with_briefing("fixture", transport)
        self.assertEqual(self.router.project_mode("fixture"), ProjectMode.RUNNING)
        self.assertEqual(transport.call_count, 2)
        transport.assert_called_with(self.primary)

    def test_interrupted_delivery_requires_explicit_reconciliation_after_restart(self):
        send = Mock(side_effect=OSError("Desktop process stopped"))
        with self.assertRaises(OSError):
            self.router.start_with_briefing("fixture", send)
        restarted = ReviewRouter(self.root / "reviews.sqlite3")
        with self.assertRaisesRegex(ValueError, "no longer waiting"):
            restarted.start_with_briefing("fixture", send)
        self.assertEqual(restarted.project_mode("fixture"), ProjectMode.STOPPED)
        restarted.start_with_briefing("fixture", send, confirmed=True)
        send.assert_called_once_with(self.primary)
        self.assertEqual(restarted.project_mode("fixture"), ProjectMode.RUNNING)

    def test_handover_contains_shared_workflow_and_preserves_receipt_format(self):
        initial = startup_prompt(self.project)
        self.assertIn("releases the project's initial hold", initial)
        self.assertIn("FIRST-TASK", initial)
        self.router.start_with_briefing("fixture", Mock(return_value=Delivery.SUBMITTED))
        handover = HandoverService(self.root, self.router)
        transfer = handover.prepare(self.project, self.backup)
        desktop = Mock()
        desktop.send_text.return_value = Delivery.SUBMITTED
        handover.submit(transfer, self.reader, desktop, require_open=True)
        args, kwargs = desktop.send_text.call_args
        self.assertEqual(args[0], self.backup)
        self.assertTrue(kwargs["require_active"])
        for component in ("AutoDev", "OpenCode", "GitHub", "Telegram", "Ollama"):
            self.assertIn(component, initial)
            self.assertIn(component, args[1])
        self.assertIn("continue with the next review", args[1])
        self.assertTrue(args[1].endswith("```"))
        self.assertIn("```autodev-handover", args[1])
