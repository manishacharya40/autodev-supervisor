from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from autodev.routing import Delivery, Receipt, ReviewRouter
from autodev.sandbox import SimulatedDesktop, demonstrate, sandbox_conversation


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "reviews.sqlite3"
        self.router = ReviewRouter(self.path)
        for number, project in enumerate(("one", "two", "three"), start=1):
            self.router.register(project, "Same display name", f"sandbox/{project}",
                                 sandbox_conversation(number, project), "trusted-reader")
        self.desktop = SimulatedDesktop()

    def enqueue(self, project="one", task="TASK-1", commit="a" * 40):
        return self.router.enqueue(project, task, f"sandbox/{project}", commit)

    @staticmethod
    def receipt(review, *, source="trusted-reader", receipt_id="receipt-one"):
        return Receipt(review, source, receipt_id, "pass")

    def test_three_project_demonstration(self):
        result = demonstrate()
        self.assertTrue(result["wrong_route_rejected"])
        self.assertEqual(result["submissions"], 3)
        reviewed = {event["project_id"] for event in result["events"] if event["state"] == "reviewed"}
        self.assertEqual(reviewed, {"sample-1", "sample-2", "sample-3"})

    def test_concurrent_deduplication_and_colliding_task_id_across_projects(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            requests = list(pool.map(self.enqueue, ("one", "two", "three", "one", "three", "two")))
        self.assertEqual(len({review.request_id for review in requests}), 3)
        with self.assertRaisesRegex(ValueError, "different evidence commit"):
            self.enqueue(commit="b" * 40)
        with self.assertRaisesRegex(ValueError, "repository"):
            self.router.enqueue("one", "TASK-2", "sandbox/two", "a" * 40)

    def test_rejects_conversation_alias_and_public_share(self):
        duplicate = sandbox_conversation(1, "one").split("/c/")[1]
        with self.assertRaisesRegex(ValueError, "already bound"):
            self.router.register("other", "Another", "sandbox/other", f"https://chatgpt.com/c/{duplicate}",
                                 "trusted-reader")
        with self.assertRaisesRegex(ValueError, "private ChatGPT conversation"):
            self.router.register("other", "Another", "sandbox/other", f"https://chatgpt.com/share/{duplicate}",
                                 "trusted-reader")

    def test_requires_exact_binding_and_authenticated_provenance(self):
        review = self.enqueue()
        with self.assertRaisesRegex(ValueError, "send attempt"):
            self.router.record_receipt(self.receipt(review))
        self.router.pump_one(self.desktop)
        for invalid in (replace(review, project_id="two"), replace(review, evidence_commit="d" * 40),
                        replace(review, generation=2), replace(review, conversation_url=sandbox_conversation(2, "two"))):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "active review binding"):
                self.router.record_receipt(self.receipt(invalid))
        with self.assertRaisesRegex(ValueError, "active review binding"):
            self.router.record_receipt(self.receipt(review, source="untrusted"))
        self.assertTrue(self.router.record_receipt(self.receipt(review)))
        self.assertFalse(self.router.record_receipt(self.receipt(review)))
        with self.assertRaisesRegex(ValueError, "conflicting receipt"):
            self.router.record_receipt(self.receipt(review, receipt_id="another-receipt"))

    def test_pause_and_unresolved_review_do_not_stop_other_projects(self):
        first = self.enqueue()
        self.enqueue(task="TASK-2")
        other = self.enqueue("two")
        self.router.set_paused("one", True)
        self.assertEqual(self.router.pump_one(self.desktop), other)
        self.assertIsNone(self.router.pump_one(self.desktop))
        self.router.set_paused("one", False)
        self.assertEqual(self.router.pump_one(self.desktop), first)
        self.assertIsNone(self.router.pump_one(self.desktop))

    def test_desktop_send_is_exclusive_across_two_router_instances(self):
        self.enqueue()
        other = self.enqueue("two")
        entered, release = Event(), Event()

        class BlockingTransport:
            def submit(self, review):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("Test never released the desktop")
                return Delivery.SUBMITTED

        second = ReviewRouter(self.path)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.router.pump_one, BlockingTransport())
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(OSError):
                    second.pump_one(self.desktop)
            finally:
                release.set()
            pending.result()
        self.assertEqual(second.pump_one(self.desktop), other)

    def test_interrupted_send_reconciles_without_duplicate_after_restart(self):
        first = self.enqueue()
        second = self.enqueue("two")

        class InterruptedTransport:
            def submit(self, review):
                raise SystemExit("Simulated crash")

        with self.assertRaises(SystemExit):
            self.router.pump_one(InterruptedTransport())
        restarted = ReviewRouter(self.path)
        self.assertEqual(restarted.pump_one(self.desktop), second)
        self.assertIsNone(restarted.pump_one(self.desktop))
        with self.assertRaisesRegex(ValueError, "pre-send block"):
            restarted.retry_known_block(first.request_id)
        self.assertTrue(restarted.record_receipt(self.receipt(first)))
        self.assertEqual(self.desktop.deliveries, [second])

    def test_known_pre_send_block_can_be_retried(self):
        first = self.enqueue()
        self.enqueue(task="TASK-2")
        other = self.enqueue("two")

        class BlockedTransport:
            def submit(self, review):
                return Delivery.BLOCKED_BEFORE_SEND

        self.assertEqual(self.router.pump_one(BlockedTransport()), first)
        self.assertEqual(self.router.pump_one(self.desktop), other)
        self.assertIsNone(self.router.pump_one(self.desktop))
        self.router.retry_known_block(first.request_id)
        self.assertEqual(self.router.pump_one(self.desktop), first)

    def test_pre_send_retry_is_durable_and_bounded(self):
        request = self.enqueue()
        attempts = []

        class BlockedTransport:
            def submit(self, review):
                attempts.append(review.request_id)
                return Delivery.BLOCKED_BEFORE_SEND

        transport = BlockedTransport()
        for timestamp in (100, 105, 115, 135):
            router = ReviewRouter(self.path)
            with patch("autodev.routing.time.time", return_value=timestamp):
                self.assertEqual(router.pump_one(transport), request)
                self.assertIsNone(router.pump_one(transport))
        with patch("autodev.routing.time.time", return_value=1000):
            self.assertIsNone(router.pump_one(transport))
        self.assertEqual(attempts, [request.request_id] * 4)

    def test_receipt_deadline_is_flagged_once_and_a_late_receipt_still_reconciles(self):
        request = self.enqueue()
        self.router.pump_one(self.desktop)
        with patch("autodev.routing.time.time", return_value=4_000_000_000):
            self.assertTrue(self.router.flag_expired_receipt(request.request_id, 180))
            self.assertFalse(ReviewRouter(self.path).flag_expired_receipt(request.request_id, 180))
        self.assertEqual(self.router.review_state(request.request_id), "uncertain")
        self.assertIsNone(self.router.pump_one(self.desktop))
        self.assertEqual(self.desktop.deliveries, [request])
        self.assertTrue(self.router.record_receipt(self.receipt(request)))

    def test_sqlite_writer_wait_retries_without_losing_prior_review(self):
        original = self.enqueue()
        blocker = sqlite3.connect(self.path)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            started = Event()
            with ThreadPoolExecutor() as executor:
                def enqueue():
                    started.set()
                    return self.enqueue(task="TASK-2")

                pending = executor.submit(enqueue)
                self.assertTrue(started.wait(1))
                self.assertFalse(Event().wait(1.15))
                self.assertFalse(pending.done())
                blocker.commit()
                second = pending.result(timeout=3)
            self.assertEqual(self.router.review_state(original.request_id), "queued")
            self.assertEqual(self.router.review_state(second.request_id), "queued")
        finally:
            blocker.close()

    def test_handover_requires_matching_ack_and_rejects_outgoing_generation(self):
        previous = self.enqueue()
        self.router.pump_one(self.desktop)
        self.router.record_receipt(self.receipt(previous))
        target = sandbox_conversation(4, "one")
        handover = self.router.prepare_handover("one", target, "b" * 64)
        queued = self.enqueue(task="TASK-2")
        other = self.enqueue("three")
        self.assertEqual(self.router.pump_one(self.desktop), other)
        self.assertIsNone(self.router.pump_one(self.desktop))
        with self.assertRaisesRegex(ValueError, "pending binding"):
            self.router.activate_handover(replace(handover, snapshot_digest="c" * 64), "trusted-reader")
        self.router.activate_handover(handover, "trusted-reader")
        replacement = self.router.pump_one(self.desktop)
        self.assertEqual(replacement.request_id, queued.request_id)
        self.assertEqual((replacement.conversation_url, replacement.generation), (target, 2))
        with self.assertRaisesRegex(ValueError, "active review binding"):
            self.router.record_receipt(self.receipt(previous))
        self.assertEqual(self.enqueue(), previous)
        with self.assertRaisesRegex(ValueError, "already bound"):
            self.router.register("other", "Different", "sandbox/other", previous.conversation_url, "trusted-reader")

    def test_handover_reissues_only_an_overdue_review_and_preserves_its_history(self):
        approved = self.enqueue()
        self.router.pump_one(self.desktop)
        self.router.record_receipt(self.receipt(approved, receipt_id="accepted-first"))
        pending = self.enqueue(task="TASK-2")
        self.router.pump_one(self.desktop)
        target = sandbox_conversation(4, "one")
        with self.assertRaisesRegex(ValueError, "receipt deadline"):
            self.router.prepare_handover("one", target, "b" * 64)
        with patch("autodev.routing.time.time", return_value=4_000_000_000):
            self.assertTrue(self.router.flag_expired_receipt(pending.request_id, 180))
        handover = self.router.prepare_handover("one", target, "b" * 64)
        router = ReviewRouter(self.path)
        self.assertIsNone(router.pump_one(self.desktop))
        router.activate_handover(handover, "trusted-reader")
        replacement = ReviewRouter(self.path).pump_one(self.desktop)
        self.assertNotEqual(replacement.request_id, pending.request_id)
        self.assertEqual(replacement, replace(pending, request_id=replacement.request_id,
                                              generation=2, conversation_url=target))
        self.assertIsNone(router.pump_one(self.desktop))
        with self.assertRaisesRegex(ValueError, "active review binding"):
            router.record_receipt(self.receipt(pending, receipt_id="late-outgoing"))
        self.assertTrue(router.record_receipt(self.receipt(replacement, receipt_id="accepted-new")))
        self.assertEqual(router.review_state(approved.request_id), "reviewed")
        with sqlite3.connect(self.path) as db:
            retired = db.execute("SELECT request_id, replacement_request_id, events_json FROM retired_review_requests")
            old_id, new_id, events = retired.fetchone()
            self.assertEqual((old_id, new_id), (pending.request_id, replacement.request_id))
            self.assertEqual([e["state"] for e in json.loads(events)],
                             ["queued", "sending", "submitted", "uncertain", "receipt_deadline_exceeded"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_handover_keeps_receipt_that_arrives_before_activation(self):
        pending = self.enqueue()
        self.router.pump_one(self.desktop)
        with patch("autodev.routing.time.time", return_value=4_000_000_000):
            self.assertTrue(self.router.flag_expired_receipt(pending.request_id, 180))
        handover = self.router.prepare_handover("one", sandbox_conversation(4, "one"), "b" * 64)
        self.assertTrue(self.router.record_receipt(self.receipt(pending)))
        self.router.activate_handover(handover, "trusted-reader")
        self.assertIsNone(self.router.pump_one(self.desktop))
        self.assertEqual(self.router.review_state(pending.request_id), "reviewed")


if __name__ == "__main__":
    unittest.main()
