from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from autodev import recovery
from autodev.dashboard import handler_for
from autodev.model_failover import atomic_write_json
from autodev.routing import Delivery, ReviewRouter
from autodev.sandbox import sandbox_conversation


class RecoveryTests(TestCase):
    def test_explains_blocker_without_putting_private_details_in_report(self):
        project = {"checkout_missing": True, "repository": "secret/repo",
                   "supervisor": {"mode": "running", "conversation_url": "secret-chat"},
                   "worker": {"status": "crashed", "reason": "ghp_fake-token"}}
        runtime = {"release": "0.1.0-rc15", "commit": "d" * 40, "executable": "private-path"}
        issue = recovery.project_issue(project)
        self.assertEqual(issue["action"], "restore_checkout")
        report = recovery.diagnostic_report({"runtime": runtime}, project)
        self.assertEqual(report, {"release": "0.1.0-rc15", "source_commit": "d" * 40,
                                  "service": "unknown", "review": "unknown", "worker": "crashed",
                                  "scheduler": "unknown", "issue": "checkout_missing"})
        project["supervisor"]["mode"] = "paused"
        self.assertIsNone(recovery.project_issue(project))

    def test_support_send_requires_the_prepared_report_and_a_dedicated_chat(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            config = data / "projects.json"
            primary = sandbox_conversation(1, "fixture")
            backup = sandbox_conversation(2, "fixture")
            support = sandbox_conversation(3, "fixture")
            atomic_write_json(config, {"state": "runtime", "projects": [
                {"id": "test", "repository": "user/private", "name": "Secret project",
                 "branch": "private-branch", "conversation_url": primary},
            ]})
            router = ReviewRouter(data / "runtime" / "reviews.sqlite3")
            router.register("test", "Secret project", "user/private", primary, "receipt-source")
            router.set_backup_chats("test", [{"name":"pending", "url":backup}])
            with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(config)) as server:
                listener = Thread(target=server.serve_forever)
                listener.start()
                try:
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                        client.request("GET", "/api/status")
                        status = json.loads(client.getresponse().read())
                        headers = {"Origin": f"http://127.0.0.1:{server.server_port}",
                                   "X-AutoDev-Control": status["control_token"], "Content-Type": "application/json"}

                        def post(path, body):
                            client.request("POST", path, json.dumps(body), headers)
                            result = client.getresponse()
                            return result.status, json.loads(result.read())

                        result, preview = post("/api/diagnostics", {"project":"test"})
                        self.assertEqual(result, 200)
                        self.assertNotIn("private", preview["report"])
                        with patch("autodev.dashboard.WindowsDesktop.send_text", return_value=Delivery.SUBMITTED) as send:
                            for forbidden in (primary, backup):
                                self.assertEqual(post("/api/support/send", {
                                    **preview, "conversation_url":forbidden,
                                })[0], 400)
                            self.assertEqual(post("/api/support/send", {
                                **preview, "report":"tampered report", "conversation_url":support,
                            })[0], 400)
                            send.assert_not_called()
                            self.assertEqual(post("/api/support/send", {
                                **preview, "conversation_url":support,
                            }), (200, {"delivery":"submitted"}))
                            send.assert_called_once()
                            args, kwargs = send.call_args
                            self.assertEqual(args[0], support)
                            self.assertTrue(args[1].endswith(preview["report"]))
                            self.assertEqual(kwargs, {"require_active":True})
                finally:
                    server.shutdown()
                    listener.join()
