import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from autodev.desktop import WindowsDesktop
from autodev.dashboard import snapshot
from autodev.github import _review_digest
from autodev.pilot import Pilot
from autodev.routing import Delivery, desktop_lock
from autodev.sandbox import sandbox_conversation


class PilotTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "config.json"
        self.project = {
            "id": "example", "name": "Example", "repository": "sandbox/example",
            "checkout": "example", "branch": "development", "evidence_root": "exchange",
            "conversation_url": sandbox_conversation(1, "example"),
            "receipts": {"repository": "sandbox/reviews", "issue": 1, "author_id": 2, "app_id": 3},
        }

    def pilot(self, state="state"):
        self.config.write_text(json.dumps({"state": state, "projects": [self.project]}), encoding="utf-8")
        return Pilot(self.config)

    def test_truncated_receipt_is_repaired_once_without_weakening_verification(self):
        pilot = self.pilot()
        pilot.register()
        review = pilot.router.enqueue("example", "JOB-1", self.project["repository"], "", failure="test failure")
        pilot.desktop = Mock(submit=Mock(return_value=Delivery.SUBMITTED),
                             send_text=Mock(return_value=Delivery.SUBMITTED))
        pilot.router.pump_one(pilot.desktop)
        digest = _review_digest(review)

        def comment(binding):
            payload = {"request_id": review.request_id, "binding": binding, "verdict": "reject",
                       "correction": "Read the required file."}
            return {"id": 41, "issue_url": "https://api.github.com/repos/sandbox/reviews/issues/1",
                    "user": {"id": 2}, "performed_via_github_app": {"id": 3},
                    "body": f"```autodev-receipt\n{json.dumps(payload)}\n```"}

        pilot.github = Mock(get=Mock(return_value=[comment("a" * 64)]))
        self.assertIn("does not match", pilot.poll()["errors"]["example"])
        pilot.desktop.send_text.assert_not_called()
        pilot.github.get.return_value = [comment(digest[:-1])]
        pilot.router.control("pause", ["example"])
        self.assertNotIn("receipt_binding_repairs", pilot.poll())
        pilot.desktop.send_text.assert_not_called()
        pilot.router.control("resume", ["example"])
        self.assertEqual(pilot.poll()["receipt_binding_repairs"][0]["receipt"], 41)
        destination, prompt = pilot.desktop.send_text.call_args.args
        self.assertEqual(destination, review.conversation_url)
        self.assertIn(digest, prompt)
        self.assertIn("#issuecomment-41", prompt)
        self.assertEqual(pilot.router.review_state(review.request_id), "submitted")

        restarted = self.pilot()
        restarted.register()
        restarted.github = pilot.github
        restarted.desktop = pilot.desktop
        self.assertNotIn("receipt_binding_repairs", restarted.poll())
        restarted.desktop.send_text.assert_called_once()
        restarted.github.get.return_value = [comment(digest)]
        self.assertEqual(restarted.poll()["receipts"][0]["verdict"], "reject")
        self.assertEqual(restarted.router.review_state(review.request_id), "reviewed")

    def test_overdue_review_automatically_routes_to_verified_backup(self):
        target = sandbox_conversation(4, "example")
        self.project["backup_conversation_url"] = target
        pilot = self.pilot()
        pilot.register()
        pilot.github = Mock(get=Mock(return_value=[]))
        pilot.desktop = Mock(submit=Mock(return_value=Delivery.SUBMITTED),
                             send_text=Mock(return_value=Delivery.SUBMITTED))
        review = pilot.router.enqueue("example", "JOB-1", self.project["repository"], "a" * 40)
        pilot.router.pump_one(pilot.desktop)
        self.assertEqual(pilot.poll()["handovers"], [])
        with patch("autodev.routing.time.time", return_value=4_000_000_000):
            self.assertEqual(pilot.poll()["handovers"], [
                {"project": "example", "generation": 2, "state": "backup_prepared"}
            ])
        self.assertEqual(pilot.poll()["handovers"], [])
        with desktop_lock(pilot.router.lock_path):
            handover = pilot.router.claim_handover()
            outcome = pilot.handovers.submit(handover, pilot.reader("example"), pilot.desktop)
            pilot.router.finish_handover_send(handover, outcome)
        self.assertIsNone(pilot.router.pump_one(pilot.desktop))
        destination, prompt = pilot.desktop.send_text.call_args.args
        self.assertEqual(destination, target)
        self.assertIn(handover.challenge, prompt)

        def comment(number, tag, payload):
            return {"id": number, "issue_url": "https://api.github.com/repos/sandbox/reviews/issues/1",
                    "user": {"id": 2}, "performed_via_github_app": {"id": 3},
                    "body": f"```{tag}\n{json.dumps(payload)}\n```"}
        pilot.github.get.return_value = [comment(51, "autodev-handover-ack", {
            "challenge": handover.challenge, "snapshot": handover.snapshot_digest, "status": "acknowledged",
        })]
        self.assertIn("acknowledgment 51 has an invalid format", pilot.poll()["errors"]["example"])
        self.assertIsNone(pilot.router.pump_one(pilot.desktop))
        pilot.github.get.return_value = [comment(51, "autodev-handover", {
            "challenge": handover.challenge, "snapshot": handover.snapshot_digest,
        })]
        self.assertEqual(pilot.poll()["handovers"], [{"project": "example", "generation": 2}])
        replacement = pilot.router.pump_one(pilot.desktop)
        self.assertEqual(replacement.conversation_url, target)
        self.assertNotEqual(replacement.request_id, review.request_id)
        pilot.github.get.return_value = [
            comment(52, "autodev-receipt", {"request_id": review.request_id, "verdict": "pass"}),
            comment(53, "autodev-receipt", {"request_id": replacement.request_id, "verdict": "pass"}),
        ]
        self.assertEqual([result["receipt"] for result in pilot.poll()["receipts"]], ["53"])
        self.assertIsNone(pilot.router.pump_one(pilot.desktop))
        self.assertEqual(pilot.desktop.submit.call_count, 2)
        self.assertEqual(pilot.poll()["receipts"], [])

    def test_full_chat_recovery_creates_one_same_project_chat_for_overdue_review(self):
        self.project["chatgpt_project_url"] = "https://chatgpt.com/g/g-p-example/project"
        pilot = self.pilot()
        pilot.register()
        pilot.github = Mock(get=Mock(return_value=[]))
        pilot.desktop = Mock(submit=Mock(return_value=Delivery.SUBMITTED),
                             conversation_full=Mock(return_value=False),
                             create_project_chat=Mock(return_value=sandbox_conversation(5, "example")))
        review = pilot.router.enqueue("example", "JOB-1", self.project["repository"], "a" * 40)
        pilot.router.pump_one(pilot.desktop)
        pilot.poll()
        pilot.desktop.conversation_full.assert_not_called()
        with patch("autodev.routing.time.time", return_value=4_000_000_000):
            self.assertFalse(pilot.poll()["handovers"])
        pilot.desktop.create_project_chat.assert_not_called()
        pilot.desktop.conversation_full.return_value = True
        self.assertEqual(pilot.poll()["handovers"][0]["state"], "backup_prepared")
        pilot.desktop.create_project_chat.assert_called_once_with(
            self.project["chatgpt_project_url"], review.conversation_url)
        self.assertEqual(pilot.router.created_chat("example", 1), sandbox_conversation(5, "example"))
        self.assertFalse(pilot.poll()["handovers"])
        pilot.desktop.create_project_chat.assert_called_once()

    def test_backup_chats_advance_in_order_and_resume_after_exhaustion(self):
        self.project["chatgpt_project_url"] = "https://chatgpt.com/g/g-p-example/project"
        pilot = self.pilot()
        pilot.register()
        chats = [{"name": f"backup-{i}", "url": sandbox_conversation(i + 1, "example")}
                 for i in range(1, 7)]
        pilot.router.set_backup_chats("example", chats[:5])
        pilot.github = Mock(get=Mock(return_value=[]))
        pilot.desktop = Mock(submit=Mock(return_value=Delivery.BLOCKED_BEFORE_SEND),
                             conversation_full=Mock(return_value=False),
                             send_text=Mock(return_value=Delivery.SUBMITTED))
        initial = pilot.router.enqueue("example", "JOB-1", self.project["repository"], "a" * 40)
        pilot.router.pump_one(pilot.desktop)
        self.assertEqual(pilot.router.review_state(initial.request_id), "blocked")
        self.assertFalse(pilot.poll()["handovers"])
        pilot.desktop.conversation_full.return_value = True

        def complete_handover(chat):
            self.assertEqual(pilot.poll()["handovers"][0]["state"], "backup_prepared")
            notice = snapshot(self.config)["projects"][0]["supervisor"]["handover"]
            self.assertEqual((notice["delivery"], notice["open_chat"]), ("ready", chat["name"]))
            with desktop_lock(pilot.router.lock_path):
                self.assertIsNone(pilot.router.claim_handover(backup_ready=lambda _: False))
                handover = pilot.router.claim_handover(backup_ready=lambda url: url == chat["url"])
                self.assertEqual(handover.conversation_url, chat["url"])
                outcome = pilot.handovers.submit(handover, pilot.reader("example"), pilot.desktop, require_open=True)
                self.assertEqual(pilot.desktop.send_text.call_args.kwargs, {"require_active": True})
                pilot.router.finish_handover_send(handover, outcome)
            pilot.router.activate_handover(handover, handover.receipt_source)

        for chat in chats[:5]:
            complete_handover(chat)
        self.assertFalse(pilot.poll()["handovers"])
        pool = snapshot(self.config)["projects"][0]["supervisor"]["backup_chats"]
        self.assertEqual(pool, {"full": True, "available": [], "used_count": 5})
        self.assertIsNone(pilot.router.pump_one(pilot.desktop))
        pilot.desktop.create_project_chat.assert_not_called()

        old_desktop = pilot.desktop
        pilot = Pilot(self.config)
        pilot.github = Mock(get=Mock(return_value=[]))
        pilot.desktop = old_desktop
        pilot.register()
        self.assertFalse(pilot.poll()["handovers"])
        with self.assertRaisesRegex(ValueError, "already bound"):
            pilot.router.set_backup_chats("example", chats[:1])
        pilot.router.set_backup_chats("example", chats[5:])
        complete_handover(chats[5])
        replacement = pilot.router.pump_one(pilot.desktop)
        self.assertEqual(replacement.conversation_url, chats[5]["url"])
        self.assertEqual(replacement.request_id, initial.request_id)

    def test_backup_chat_selection_rejects_wrong_projects_and_duplicates(self):
        pilot = self.pilot()
        pilot.register()
        first = {"name": "backup-1", "url": sandbox_conversation(2, "example")}
        wrong = {"name": "backup-2", "url": sandbox_conversation(3, "wrong")}
        with self.assertRaisesRegex(ValueError, "same ChatGPT Project"):
            pilot.router.set_backup_chats("example", [first, wrong])
        with self.assertRaisesRegex(ValueError, "selected once"):
            pilot.router.set_backup_chats("example", [first, first])
        self.assertIsNone(snapshot(self.config)["projects"][0]["supervisor"]["backup_chats"])

    def test_created_chat_must_remain_inside_verified_project(self):
        result = subprocess.CompletedProcess([], 0, stdout=sandbox_conversation(5, "other").encode())
        with (patch("autodev.desktop.WINDOWS", True),
              patch.object(WindowsDesktop, "_run_helper", return_value=result)):
            with self.assertRaisesRegex(ValueError, "does not match"):
                WindowsDesktop(lambda _: "").create_project_chat(
                    "https://chatgpt.com/g/g-p-example/project", sandbox_conversation(1, "example"))

    def test_watch_drains_ready_reviews_while_github_receipt_poll_is_pending(self):
        pilot = self.pilot()
        pilot.register()
        configured = pilot.projects["example"]
        pilot.router.register("second", "Second", "sandbox/second",
                              sandbox_conversation(2, "second"), "test-receipts")
        first = pilot.router.enqueue("example", "JOB-1", configured["repository"], "1" * 40)
        second = pilot.router.enqueue("second", "JOB-2", "sandbox/second", "2" * 40)
        polling = Event()
        release_poll = Event()
        self.addCleanup(release_poll.set)

        def delayed_poll():
            polling.set()
            release_poll.wait(5)
            return {}

        def submit(request):
            self.assertTrue(polling.wait(2))
            self.assertFalse(release_poll.is_set())
            return Delivery.SUBMITTED

        with (patch.object(pilot, "poll", side_effect=delayed_poll),
              patch.object(pilot.desktop, "submit", side_effect=submit) as send,
              patch("autodev.pilot.time.sleep", side_effect=KeyboardInterrupt) as idle,
              patch("builtins.print") as output,
              self.assertRaises(KeyboardInterrupt)):
            pilot.serve()

        release_poll.set()
        self.assertEqual([call.args[0] for call in send.call_args_list], [first, second])
        self.assertEqual(pilot.router.review_state(second.request_id), "submitted")
        idle.assert_called_once_with(3)
        self.assertEqual([json.loads(call.args[0])["attempted"]["state"] for call in output.call_args_list],
                         ["submitted", "submitted"])

    def test_dispatch_history_replays_contention_without_duplicates_after_restart(self):
        pilot = self.pilot()
        pilot.register()
        project = self.project["id"]
        starting = {"project": project, "task": "JOB-1", "state": "dispatching"}
        waiting = {**starting, "state": "provider_wait", "reason": "token=fixture expires",
                   "retry_at": 1800000000}
        with patch.object(pilot.router, "record_dispatch", side_effect=sqlite3.OperationalError("locked")):
            self.assertTrue(pilot._journal_dispatch(starting)["history_pending"])
            self.assertTrue(pilot._journal_dispatch(waiting)["history_pending"])
        outbox = pilot.root / "dispatch" / "pending" / f"{project}.json"
        first, _ = json.loads(outbox.read_bytes())
        self.assertNotIn("token=fixture", outbox.read_text())
        # Simulate an interrupted replay after the first event committed.
        pilot.router.record_dispatch(project, first["state"], task_id=first["task"],
                                     observed_at=first["observed_at"], event_id=first["event_id"])
        restarted = self.pilot()
        restarted.register()
        restarted.router.control("pause", [project])
        restarted._journal_dispatch({**starting, "state": "paused"})
        self.assertFalse(outbox.exists())
        state = snapshot(self.config)["projects"][0]
        history = state["supervisor"]["dispatch_activity"]
        self.assertEqual(len(history), 4)
        self.assertEqual({event["state"] for event in history},
                         {"dispatching", "provider_wait", "operator_pause", "paused"})
        self.assertEqual(next(event for event in history if event["state"] == "provider_wait")["retry_at"],
                         1800000000)
        self.assertEqual(state["supervisor"]["mode"], "paused")

    def test_project_scheduler_restarts_unexpected_exit_but_respects_stop(self):
        pilot = self.pilot()
        stop = Mock()
        stop.is_set.return_value = False
        report = Mock()
        with patch.object(pilot, "_serve_plan", side_effect=[SystemExit(), None]) as serve:
            pilot._watch_plan(self.project["id"], None, None, stop, report, Event(), Event())
        self.assertEqual(serve.call_count, 2)
        self.assertEqual(report.call_args.args[0]["standing_plan"]["state"], "scheduler_retry")
        stop.wait.assert_called_once_with(2)
        stop.is_set.return_value = True
        with patch.object(pilot, "_serve_plan") as serve:
            pilot._watch_plan(self.project["id"], None, None, stop, report, Event(), Event())
        serve.assert_not_called()

    def test_project_scheduler_gives_up_after_three_restarts(self):
        pilot = self.pilot()
        stop = Mock()
        stop.is_set.return_value = False
        report = Mock()
        with patch.object(pilot, "_serve_plan", side_effect=SystemExit) as serve:
            pilot._watch_plan(self.project["id"], None, None, stop, report, Event(), Event())
        self.assertEqual(serve.call_count, 4)
        self.assertEqual([item.args[0] for item in stop.wait.call_args_list], [2, 4, 8])
        self.assertEqual(report.call_args.args[0]["standing_plan"]["state"], "blocked")

    def test_restart_preserves_binding_and_rejects_changed_receipt_source(self):
        self.pilot().register()
        self.pilot().register()
        self.project["receipts"]["issue"] = 4
        with self.assertRaisesRegex(ValueError, "binding changed"):
            self.pilot().register()

    def test_state_inside_checkout_is_rejected_before_creation(self):
        with self.assertRaisesRegex(ValueError, "state and checkouts"):
            self.pilot("example/runtime")
        self.assertFalse((self.root / "example").exists())

    def test_windows_adapter_reports_timeout_as_uncertain(self):
        desktop = WindowsDesktop(lambda _: "request")
        with (patch("autodev.desktop.WINDOWS", True),
              patch.dict("autodev.desktop.os.environ", {"SystemRoot": str(self.root)}),
              patch("autodev.desktop.subprocess.run") as run):
            run.side_effect = subprocess.TimeoutExpired("powershell", 30)
            self.assertEqual(desktop.inspect(self.project["conversation_url"]), Delivery.UNCERTAIN)
            run.side_effect = None
            run.return_value.returncode = 4
            self.assertEqual(desktop.inspect(self.project["conversation_url"]), Delivery.BLOCKED_BEFORE_SEND)
            payload = json.loads(run.call_args.kwargs["env"]["AUTODEV_CHATGPT_REQUEST"])
            self.assertEqual(payload["conversation_url"], self.project["conversation_url"])
            self.assertTrue(payload["inspect"])

    def test_windows_adapter_reports_desktop_blockers_without_exposing_input(self):
        desktop = WindowsDesktop(lambda _: "")
        with (patch("autodev.desktop.WINDOWS", True),
              patch.dict("autodev.desktop.os.environ", {"SystemRoot": str(self.root)}),
              patch("autodev.desktop.subprocess.run") as run):
            for code, reason in (
                (6, "no recognized visible composer"),
                (7, "multiple matching composers"),
                (8, "does not expose writable text"),
                (9, "already contains a draft"),
                (10, "foreground window changed"),
                (11, "still responding"),
                (12, "invokable Send button"),
                (13, "one visible native ChatGPT window"),
                (14, "native conversation could not be verified"),
                (15, "stable composer identity"),
                (16, "test prompt is empty"),
            ):
                with self.subTest(code=code), self.assertLogs("autodev.desktop", "WARNING") as logs:
                    run.return_value = subprocess.CompletedProcess([], code, stdout=b"private text")
                    outcome = desktop._invoke(self.project["conversation_url"], "private text", inspect=False)
                    self.assertEqual(outcome, Delivery.BLOCKED_BEFORE_SEND)
                    self.assertIn(reason, logs.output[0])
                    self.assertNotIn("private text", logs.output[0])

    def test_windows_adapter_reports_verified_failure_stage_without_raw_errors(self):
        desktop = WindowsDesktop(lambda _: "")
        with (patch("autodev.desktop.WINDOWS", True),
              patch.dict("autodev.desktop.os.environ", {"SystemRoot": str(self.root)}),
              patch("autodev.desktop.subprocess.run") as run,
              self.assertLogs("autodev.desktop", "WARNING") as logs):
            run.return_value = subprocess.CompletedProcess(
                [], 4, stdout=b"AUTODEV_STAGE:route\r\n", stderr=b"private text"
            )
            self.assertEqual(desktop.test_send(self.project["conversation_url"]), Delivery.BLOCKED_BEFORE_SEND)
            self.assertIn("verifying the chat URL", logs.output[0])
            self.assertNotIn("private text", logs.output[0])

    def test_windows_chat_smoke_send_uses_fixed_prompt_without_review_context(self):
        desktop = WindowsDesktop(lambda _: self.fail("Smoke send must not request a review prompt"))
        url = self.project["conversation_url"]
        with patch.object(desktop, "_invoke", return_value=Delivery.SUBMITTED) as invoke:
            self.assertEqual(desktop.test_send(url), Delivery.SUBMITTED)
            invoke.assert_called_once()
            self.assertEqual(invoke.call_args.args[0], url)
            self.assertIn("Reply with AUTODEV OK", invoke.call_args.args[1])
            self.assertEqual(invoke.call_args.kwargs, {"inspect": False})
