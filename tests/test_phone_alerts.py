from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from autodev import phone_alerts


class PhoneAlertTests(TestCase):
    form = {"server": "https://ntfy.example", "topic": "operators", "token": "tk_example_secret"}
    receipt = b'{"topic":"operators","event":"message","id":"test-id"}'

    def test_private_topic_test_and_repeat_with_saved_token(self):
        def open_request(request, *, timeout):
            if isinstance(request, str):
                self.assertEqual(request, "https://ntfy.example/operators/json?poll=1")
                raise HTTPError(request, 403, "Forbidden", {}, None)
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("Authorization"), "Bearer tk_example_secret")
            self.assertEqual(request.get_header("Priority"), "high")
            self.assertEqual(request.data.decode(), phone_alerts.TEST_MESSAGE)
            return BytesIO(self.receipt)

        with TemporaryDirectory() as folder, patch.object(phone_alerts, "build_opener") as opener:
            opener.return_value.open.side_effect = open_request
            data = Path(folder)
            phone_alerts.enable_and_test(data, self.form)
            phone_alerts.enable_and_test(data, {**self.form, "token": ""})
            self.assertEqual(opener.return_value.open.call_count, 4)
            self.assertEqual(phone_alerts.status(data), {
                "enabled": True, "server": self.form["server"], "topic": self.form["topic"], "last": None,
            })

    def test_public_topic_is_rejected_before_sending(self):
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "build_opener") as opener:
            opener.return_value.open.return_value = BytesIO()
            data = Path(folder)
            with self.assertRaisesRegex(ValueError, "anonymous reads"):
                phone_alerts.enable_and_test(data, self.form)
            self.assertEqual(opener.return_value.open.call_count, 1)
            self.assertFalse(phone_alerts.status(data)["enabled"])

    def test_send_requires_matching_confirmation(self):
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "build_opener") as opener:
            opener.return_value.open.side_effect = [
                HTTPError("https://ntfy.example", 403, "Forbidden", {}, None),
                BytesIO(b'{"topic":"other","event":"message","id":"test-id"}'),
            ]
            data = Path(folder)
            with self.assertRaisesRegex(ValueError, "did not confirm"):
                phone_alerts.enable_and_test(data, self.form)
            self.assertFalse(phone_alerts.status(data)["enabled"])

    def project(self):
        return {"id": "fixture", "supervisor": {"mode": "running", "handover": None, "generation": 2,
                "backup_chats": {"full": False, "available": []}, "review": None}}

    def test_alerts_follow_dashboard_state(self):
        now = datetime.now(UTC)
        overdue = (now - timedelta(seconds=phone_alerts.WAIT_BEFORE_REMINDER)).isoformat()
        project = self.project()
        state = project["supervisor"]
        state["handover"] = {"generation": 2, "activated_at": None, "delivery": "blocked", "open_chat": "backup-2"}
        self.assertEqual([key for key, _ in phone_alerts.needed_alerts({"projects": [project]}, now)], ["fixture:2:handover-blocked"])
        state["handover"].update(delivery="submitted", delivery_at=now.isoformat())
        self.assertEqual(list(phone_alerts.needed_alerts({"projects": [project]}, now)), [])
        state["handover"]["delivery_at"] = overdue
        self.assertEqual([key for key, _ in phone_alerts.needed_alerts({"projects": [project]}, now)], ["fixture:2:ack"])
        state["handover"]["activated_at"] = now.isoformat()
        state["review"] = {"state": "submitted", "updated_at": overdue, "task_id": "T1"}
        self.assertEqual([key for key, _ in phone_alerts.needed_alerts({"projects": [project]}, now)], ["fixture:T1:2:receipt"])
        state["review"]["state"] = "reviewed"
        self.assertEqual(list(phone_alerts.needed_alerts({"projects": [project]}, now)), [])
        state["backup_chats"]["full"] = True
        self.assertEqual([key for key, _ in phone_alerts.needed_alerts({"projects": [project]}, now)], ["fixture:2:exhausted"])
        state["mode"] = "paused"
        self.assertEqual(list(phone_alerts.needed_alerts({"projects": [project]}, now)), [])

    def test_actionable_alerts_wait_for_automatic_recovery_where_available(self):
        now = datetime.now(UTC)
        overdue = (now - timedelta(seconds=phone_alerts.WAIT_BEFORE_REMINDER)).isoformat()
        project = self.project()
        project["supervisor"]["review"] = {"state": "blocked", "task_id": "T1", "send_attempts": 3}
        project["dispatch"] = {"state": "publication_wait", "task": "T1"}
        project["worker"] = {"task": "T1", "publication_retry": {"retry_at": now.timestamp() + 30}}
        view = {"projects": [project], "service": {"state": "running"}, "health": {
            "receipt_worker": {"observed_at": now.isoformat(), "errors_since": now.isoformat()},
        }}
        self.assertEqual(dict(phone_alerts.needed_alerts(view, now)), {})
        project["supervisor"]["review"]["send_attempts"] = 4
        project["worker"]["publication_retry"]["retry_at"] = None
        view["health"]["receipt_worker"]["errors_since"] = overdue
        alerts = dict(phone_alerts.needed_alerts(view, now))
        self.assertEqual(set(alerts), {"fixture:T1:2:review-blocked", "fixture:T1:publication", "service:receipt-poll"})
        self.assertIn("Retry review", alerts["fixture:T1:2:review-blocked"])
        project["supervisor"]["review"] = None
        project["checkout_missing"] = True
        self.assertIn("fixture:checkout", dict(phone_alerts.needed_alerts(view, now)))
        project["checkout_missing"] = False
        project["dispatch"] = {"state": "low_free_storage", "task": "T1", "observed_at": overdue}
        self.assertIn("fixture:T1:low_free_storage", dict(phone_alerts.needed_alerts(view, now)))
        project["dispatch"]["state"] = "no_scoped_correction"
        self.assertIn("fixture:T1:no_scoped_correction", dict(phone_alerts.needed_alerts(view, now)))

    def test_service_and_installation_blockers_alert_without_a_registered_project(self):
        now = datetime.now(UTC)
        view = {"projects": [], "service": {"state": "blocked", "retryable": False},
                "installation_verification": {"checks": {"ollama": {"state": "failed"},
                                                          "telegram": {"state": "failed"}}}}
        self.assertEqual(set(dict(phone_alerts.needed_alerts(view, now))), {"service:blocked", "installation:ollama"})

    def test_low_backup_warning_is_replaced_by_a_completion_notice(self):
        project = self.project()
        project["supervisor"]["backup_chats"]["available"] = [{"name": "private chat name"}]
        view = {"projects": [project]}
        self.assertEqual(set(dict(phone_alerts.needed_alerts(view, datetime.now(UTC)))), {"fixture:one-backup"})
        project["dispatch"] = {"state": "plan_complete", "completion": {
            "passed": 12, "corrections_passed": 1, "pending_reviews": 0,
        }}
        alerts = dict(phone_alerts.needed_alerts(view, datetime.now(UTC)))
        self.assertEqual(set(alerts), {"fixture:plan-complete"})
        self.assertIn("Direct passes 12. Correction approvals 1.", alerts["fixture:plan-complete"])
        self.assertNotIn("private chat name", alerts["fixture:plan-complete"])

    def test_alerts_again_when_a_blocker_returns_after_recovery(self):
        view = {"projects": [], "service": {"state": "blocked"}}
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "_require_private"), \
                patch.object(phone_alerts, "_publish") as publish:
            data = Path(folder)
            phone_alerts.atomic_write_json(data / phone_alerts.SETTINGS, self.form)
            for state in ("blocked", "blocked", "running", "blocked"):
                view["service"]["state"] = state
                stop = Mock()
                stop.wait.side_effect = lambda _: setattr(stop.is_set, "return_value", True)
                stop.is_set.return_value = False
                phone_alerts.watch(data, lambda: view, stop)
            self.assertEqual(publish.call_count, 2)

    def test_definitely_unsent_notification_is_retried(self):
        view = {"projects": [], "service": {"state": "blocked"}}
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "_require_private"), \
                patch.object(phone_alerts, "_publish", side_effect=[phone_alerts.UnsentAlert("Offline"), None]) as publish:
            data = Path(folder)
            phone_alerts.atomic_write_json(data / phone_alerts.SETTINGS, self.form)
            for _ in range(2):
                stop = Mock()
                stop.is_set.side_effect = [False, False, False, True]
                phone_alerts.watch(data, lambda: view, stop)
            self.assertEqual(publish.call_count, 2)
            self.assertEqual(phone_alerts.status(data)["last"], "Phone alert accepted by ntfy.")

    def test_telegram_outage_does_not_end_alert_watcher(self):
        view = {"projects": [], "service": {"state": "blocked"},
                "installation_verification": {"checks": {"ollama": {"state": "failed"}}}}
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "build_opener") as opener, \
                patch.object(phone_alerts.time, "monotonic", side_effect=[100, 100, 131, 136, 141]):
            data = Path(folder)
            phone_alerts.atomic_write_json(data / phone_alerts.SETTINGS, {
                "provider": "telegram", "token": "123456:abcdefghijklmnopqrstuvwxyz", "chat_id": 17,
            })
            opener.return_value.open.side_effect = [
                URLError(ConnectionRefusedError()),
                IncompleteRead(b'{"ok":', 10),
                BytesIO(b'{"ok":true,"result":{"message_id":2,"chat":{"id":17,"type":"private"}}}'),
            ]
            stop = Mock()
            stop.is_set.return_value = False
            statuses = []

            def next_cycle(_seconds):
                statuses.append(phone_alerts.status(data)["last"])
                if len(statuses) == 4:
                    stop.is_set.return_value = True

            stop.wait.side_effect = next_cycle
            phone_alerts.watch(data, lambda: view, stop)
            self.assertIn("AutoDev will retry", statuses[0])
            self.assertIn("Telegram did not confirm", statuses[1])
            self.assertEqual(statuses[2:], ["Phone alert accepted by Telegram."] * 2)
            self.assertEqual(opener.return_value.open.call_count, 3)

    def test_restart_does_not_resend_an_alert_with_uncertain_delivery(self):
        project = self.project()
        project["supervisor"]["backup_chats"]["full"] = True
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "_require_private"), \
                patch.object(phone_alerts, "_publish", side_effect=ValueError("No confirmation")) as publish:
            data = Path(folder)
            phone_alerts.atomic_write_json(data / phone_alerts.SETTINGS, self.form)
            for _ in range(2):
                stop = Mock()
                stop.is_set.side_effect = [False, False, False, True]
                phone_alerts.watch(data, lambda: {"projects": [project]}, stop)
            publish.assert_called_once()
            self.assertEqual(phone_alerts.status(data)["last"], "No confirmation")

    def test_telegram_pairs_only_with_matching_private_chat_and_retests(self):
        code = "autodev-" + "a" * 32
        token = "123456:abcdefghijklmnopqrstuvwxyz"
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "_telegram_request") as request:
            data = Path(folder)
            request.side_effect = [
                [{"message": {"text": code, "chat": {"id": -99, "type": "group"}}},
                 {"message": {"text": "another code", "chat": {"id": 55, "type": "private"}}},
                 {"message": {"text": code, "chat": {"id": 17, "type": "private"}}}],
                {"message_id": 4, "chat": {"id": 17, "type": "private"}},
                {"message_id": 5, "chat": {"id": 17, "type": "private"}},
            ]
            phone_alerts.enable_and_test(data, {"provider": "telegram", "token": token, "pairing_code": code})
            phone_alerts.enable_and_test(data, {"provider": "telegram", "token": ""})
            self.assertEqual(request.call_count, 3)
            request.assert_called_with(token, "sendMessage", {
                "chat_id": 17, "text": phone_alerts.TEST_MESSAGE, "disable_notification": False,
            })
            self.assertEqual(phone_alerts.status(data)["provider"], "telegram")
            self.assertNotIn("token", phone_alerts.status(data))
            self.assertNotIn("chat_id", phone_alerts.status(data))

    def test_telegram_post_uses_official_endpoint_and_hides_bad_token(self):
        token = "123456:abcdefghijklmnopqrstuvwxyz"
        with patch.object(phone_alerts, "build_opener") as opener:
            opener.return_value.open.return_value = BytesIO(b'{"ok":true,"result":[]}')
            self.assertEqual(phone_alerts._telegram_request(token, "getUpdates", {}), [])
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, f"https://api.telegram.org/bot{token}/getUpdates")
            self.assertEqual(request.get_method(), "POST")
            opener.return_value.open.side_effect = HTTPError(request.full_url, 401, "Unauthorized", {}, None)
            with self.assertRaisesRegex(ValueError, "declined") as error:
                phone_alerts._telegram_request(token, "getUpdates", {})
            self.assertNotIn(token, str(error.exception))

    def test_endurance_alerts_reuse_pairing_without_copying_credentials(self):
        project = self.project()
        project["supervisor"]["backup_chats"]["full"] = True
        with TemporaryDirectory() as folder, patch.object(phone_alerts, "_telegram_request") as request:
            preview = Path(folder) / "preview"
            endurance = Path(folder) / "endurance"
            token = "123456:abcdefghijklmnopqrstuvwxyz"
            preview.mkdir()
            endurance.mkdir()
            phone_alerts.atomic_write_json(preview / phone_alerts.SETTINGS, {
                "provider": "telegram", "token": token, "chat_id": 17,
            })
            request.return_value = {"message_id": 4, "chat": {"id": 17, "type": "private"}}
            for _ in range(2):
                stop = Mock()
                stop.is_set.side_effect = [False, False, False, True]
                phone_alerts.watch(endurance, lambda: {"projects": [project]}, stop, settings_data=preview)
            request.assert_called_once_with(token, "sendMessage", {
                "chat_id": 17, "text": "AutoDev needs a new backup chat. Open the dashboard.",
                "disable_notification": False,
            })
            status = phone_alerts.status(endurance, settings_data=preview)
            self.assertEqual(status["last"], "Phone alert accepted by Telegram.")
            self.assertNotIn("token", status)
            self.assertFalse((endurance / phone_alerts.SETTINGS).exists())
            self.assertFalse((preview / phone_alerts.HISTORY).exists())
