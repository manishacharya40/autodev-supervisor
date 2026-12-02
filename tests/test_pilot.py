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
from autodev.pilot import Pilot
from autodev.routing import Delivery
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
