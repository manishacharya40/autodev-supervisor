from contextlib import closing
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from autodev.chat_plan import request_file
from autodev.dashboard import handler_for, poll_chat_plans, snapshot
from autodev.model_failover import read_json
from autodev.routing import Delivery, Receipt, ReviewRouter
from autodev.sandbox import SimulatedDesktop, sandbox_conversation


class DashboardTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = self.root / "pilot.json"
        self.projects = [
            {"id": f"sample-{n}", "name": f"Sample {n}", "repository": f"owner/sample-{n}",
             "branch": "development", "conversation_url": sandbox_conversation(n, f"sample-{n}")}
            for n in range(1, 4)
        ]
        self.config.write_text(json.dumps({"state": "runtime", "projects": self.projects}), encoding="utf-8")

    def test_unregistered_projects_show_setup_without_creating_runtime(self):
        statuses = snapshot(self.config)["projects"]
        self.assertEqual(len(statuses), 3)
        self.assertFalse(any(project["registered"] for project in statuses))
        self.assertFalse((self.root / "runtime").exists())

    def test_review_and_worker_checkpoints_are_separate_and_correctly_scoped(self):
        router = ReviewRouter(self.root / "runtime/reviews.sqlite3")
        for project in (1, 2):
            row = self.projects[project - 1]
            router.register(row["id"], row["name"], row["repository"], row["conversation_url"], "fixture")
        first = router.enqueue("sample-1", "TASK-1", "owner/sample-1", "c" * 40)
        router.pump_one(SimulatedDesktop())
        router.record_receipt(Receipt(first, "fixture", "18", "pass"))
        router.enqueue("sample-2", "TASK-1", "owner/sample-2", "d" * 40)
        worker = self.root / "runtime/workers/sample-2/TASK-2/checkpoint.json"
        worker.parent.mkdir(parents=True)
        worker.write_text(json.dumps({
            "identity": {"project": "sample-2", "task": "TASK-2"}, "status": "provider_wait",
            "reason": "account_quota_exhausted", "retry_at": 1800000000,
            "updated_at": "2026-12-02T09:00:00Z",
        }), encoding="utf-8")
        first, second, third = snapshot(self.config)["projects"]
        self.assertEqual(first["supervisor"]["review"]["receipt_id"], "18")
        self.assertEqual(first["supervisor"]["reviewed"], 1)
        self.assertIsNone(first["worker"])
        self.assertEqual(second["supervisor"]["review"]["state"], "queued")
        self.assertEqual(second["worker"]["reason"], "account_quota_exhausted")
        self.assertIsNone(third["supervisor"])

    def test_local_http_serves_app_and_rejects_other_hosts(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.config)) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                    client.request("GET", "/")
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"All projects", response.read())
                    client.request("GET", "/api/status")
                    response = client.getresponse()
                    self.assertEqual(len(json.loads(response.read())["projects"]), 3)
                    client.request("GET", "/api/status", headers={"Host": "example.invalid"})
                    response = client.getresponse()
                    self.assertEqual(response.status, 403)
                    response.read()
            finally:
                server.shutdown()
                thread.join()

    def test_http_control_checks_origin_and_persists_only_configured_projects(self):
        router = ReviewRouter(self.root / "runtime/reviews.sqlite3")
        for row in self.projects:
            router.register(row["id"], row["name"], row["repository"], row["conversation_url"], "fixture")
        with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.config)) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                    client.request("GET", "/api/status")
                    current = json.loads(client.getresponse().read())
                    headers = {"Origin": "https://example.invalid", "Content-Type": "application/json",
                               "X-AutoDev-Control": current["control_token"]}
                    client.request("POST", "/api/control/stop", '{"project":"sample-1"}', headers)
                    denied = client.getresponse()
                    self.assertEqual(denied.status, 403)
                    denied.read()
                    headers["Origin"] = f"http://127.0.0.1:{server.server_port}"
                    for action, project in (("stop", "sample-1"), ("pause", "sample-2"), ("resume", None)):
                        client.request("POST", f"/api/control/{action}", json.dumps({"project": project}), headers)
                        result = client.getresponse()
                        self.assertEqual(result.status, 200)
                        result.read()
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual([row["supervisor"]["mode"] for row in snapshot(self.config)["projects"]],
                         ["stopped", "running", "running"])
        self.assertEqual(router.stop_generation("sample-1"), 1)

    def test_backup_chats_saved_through_dashboard_and_exhaustion_is_visible(self):
        router = ReviewRouter(self.root / "runtime/reviews.sqlite3")
        row = self.projects[0]
        router.register(row["id"], row["name"], row["repository"], row["conversation_url"], "fixture")
        selected = [{"name": "backup-1", "url": sandbox_conversation(4, row["id"])}]
        with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.config)) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                    client.request("GET", "/api/status")
                    status = json.loads(client.getresponse().read())
                    headers = {"Origin": f"http://127.0.0.1:{server.server_port}",
                               "Content-Type": "application/json",
                               "X-AutoDev-Control": status["control_token"]}
                    for chats in (selected, []):
                        client.request("POST", "/api/backup-chats",
                                       json.dumps({"project": row["id"], "chats": chats}), headers)
                        response = client.getresponse()
                        self.assertEqual(response.status, 200, response.read())
                        if chats:
                            pool = snapshot(self.config)["projects"][0]["supervisor"]["backup_chats"]
                            self.assertEqual(pool["available"], selected)
            finally:
                server.shutdown()
                thread.join()
        router.mark_chat_full(row["id"], 1)
        pool = snapshot(self.config)["projects"][0]["supervisor"]["backup_chats"]
        self.assertEqual(pool, {"full": True, "available": [], "used_count": 0})

    def test_add_project_starts_after_approval_of_a_verified_chat_plan(self):
        self.config.write_text(json.dumps({"state": "runtime", "projects": []}), encoding="utf-8")
        repository = "owner/chat-plan"
        url = sandbox_conversation(6, "chat-plan")
        checkout = self.root / "checkout"
        checkout.mkdir()
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.config))
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(client.close)
        client.request("GET", "/api/status")
        current = json.loads(client.getresponse().read())
        headers = {"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json",
                   "X-AutoDev-Control": current["control_token"]}

        def post(endpoint, body, expected=200):
            client.request("POST", endpoint, json.dumps(body), headers)
            response = client.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            return result

        with (patch("autodev.dashboard.checkout_branch", return_value="development"),
              patch("autodev.dashboard.WindowsDesktop") as desktop,
              patch("autodev.dashboard.GitHubReader") as github):
            desktop.return_value.send_text.return_value = Delivery.SUBMITTED
            github.return_value.get.return_value = {"private": True, "visibility": "private"}
            post("/api/projects", {"repository": repository, "conversation_url": url,
                                  "checkout": str(checkout), "executable": "opencode",
                                  "receipt_issue": 2, "receipt_author": 10, "receipt_app": 11})
            action = {"project": "chat-plan", "operation": "request"}
            post("/api/chat-plan", action)
            desktop.return_value.send_text.assert_called_once()
            args = desktop.return_value.send_text.call_args
            self.assertEqual(args.args[0], url)
            self.assertTrue(args.kwargs["require_active"])
            self.assertIn("project or chat files", args.args[1])

            record = read_json(request_file(self.root / "runtime", "chat-plan"))
            request_id = record["request_id"]
            self.assertIn(request_id, args.args[1])
            payload = {"request_id": request_id, "status": "draft",
                       "plan": [{"task_id": "REMAINING", "objective": "Inspect the test fixture"}]}
            comment = {"id": 41, "issue_url": f"https://api.github.com/repos/{repository}/issues/2",
                       "user": {"id": 10}, "performed_via_github_app": {"id": 11}}
            gh = github.return_value
            gh.get.return_value = [{**comment, "performed_via_github_app": {"id": 99},
                                    "body": "```autodev-plan\n" + json.dumps(payload) + "\n```"}]
            poll_chat_plans(self.config, gh)
            self.assertEqual(read_json(request_file(self.root / "runtime", "chat-plan"))["state"], "submitted")

            gh.get.return_value[0]["performed_via_github_app"] = {"id": 11}
            poll_chat_plans(self.config, gh)
            row = snapshot(self.config)["projects"][-1]
            self.assertEqual((row["chat_plan"], row["plan"], row["supervisor"]["mode"]), ("draft", [], "stopped"))
            preview = post("/api/chat-plan", {**action, "operation": "preview"})
            self.assertEqual(preview["tasks"][0]["id"], "REMAINING")
            post("/api/chat-plan", {**action, "operation": "approve", "request_id": "wrong"}, expected=400)
            approved = post("/api/chat-plan", {**action, "operation": "approve", "request_id": request_id})
            self.assertEqual(approved["delivery"], "submitted")
            self.assertEqual(desktop.return_value.send_text.call_count, 1)
            row = snapshot(self.config)["projects"][-1]
            self.assertEqual((row["plan"], row["supervisor"]["mode"]), (["REMAINING"], "running"))
            for action_name, expected in (("pause", "paused"), ("resume", "running"),
                                          ("stop", "stopped"), ("start", "running")):
                response = post(f"/api/control/{action_name}", {"project": "chat-plan"})
                self.assertEqual(response["projects"], ["chat-plan"])
                self.assertEqual(snapshot(self.config)["projects"][-1]["supervisor"]["mode"], expected)

            planned_checkout = self.root / "preapproved"
            planned_checkout.mkdir()
            result = post("/api/projects", {"repository": "owner/preapproved",
                                           "conversation_url": sandbox_conversation(7, "preapproved"),
                                           "checkout": str(planned_checkout), "executable": "opencode",
                                           "receipt_issue": 3, "receipt_author": 10, "receipt_app": 11,
                                           "plan": payload["plan"]})
            self.assertEqual(result["delivery"], "submitted")
            self.assertEqual(snapshot(self.config)["projects"][-1]["supervisor"]["mode"], "running")
            self.assertEqual(desktop.return_value.send_text.call_count, 2)
            self.assertIn("AutoDev start instruction", desktop.return_value.send_text.call_args.args[1])
