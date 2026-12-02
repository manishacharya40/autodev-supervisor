import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
import unittest
from unittest.mock import Mock, patch

from autodev.pilot import Pilot
from autodev.routing import Delivery, Receipt, ReviewRouter
from autodev.sandbox import sandbox_conversation
from autodev.standing import StandingPlan
from autodev.worker import WorkerResult


class StandingPlanTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "state.sqlite3"
        self.router = ReviewRouter(self.database)
        for i, project in enumerate(("first", "other"), 1):
            self.router.register(project, project, f"sandbox/{project}",
                                 sandbox_conversation(i, project), "fixture")
        self.entries = [
            {"task_id": "first", "objective": "Verify the README", "on_pass": "second", "on_reject": "correct"},
            {"task_id": "correct", "objective": "Repeat the scoped verification", "on_pass": "second"},
            {"task_id": "second", "objective": "Verify the license"},
        ]
        self.plan = StandingPlan(self.entries)

    def review(self, project, task, verdict):
        review = self.router.enqueue(project, task, f"sandbox/{project}", "0" * 40)
        transport = type("Transport", (), {"submit": lambda _self, _review: Delivery.SUBMITTED})()
        self.assertEqual(self.router.pump_one(transport), review)
        self.router.record_receipt(Receipt(review, "fixture", f"{project}-{task}", verdict))

    def test_pass_advances_once_after_restart(self):
        self.assertEqual(self.plan.next_task(self.router, "first")[0]["task_id"], "first")
        self.review("first", "first", "pass")
        self.router = ReviewRouter(self.database)
        self.assertEqual(self.plan.next_task(self.router, "first")[0]["task_id"], "second")
        self.review("first", "second", "pass")
        self.assertEqual(self.plan.next_task(self.router, "first"), (None, "plan_complete"))

    def test_rejection_uses_only_approved_correction_and_withhold_is_project_local(self):
        self.review("first", "first", "reject")
        self.assertEqual(self.plan.next_task(self.router, "first")[0]["task_id"], "correct")
        self.review("first", "correct", "withhold")
        self.assertEqual(self.plan.next_task(self.router, "first"), (None, "review_withheld"))
        self.assertEqual(self.plan.next_task(self.router, "other")[0]["task_id"], "first")

    def test_plan_binding_rejects_changed_objectives_and_cycles(self):
        self.router.register_standing_plan("first", self.plan.digest)
        changed = StandingPlan([{**self.entries[0], "objective": "Different"}, *self.entries[1:]])
        with self.assertRaisesRegex(ValueError, "changed"):
            ReviewRouter(self.database).register_standing_plan("first", changed.digest)
        circular = [*self.entries[:2], {**self.entries[2], "on_reject": "first"}]
        with self.assertRaisesRegex(ValueError, "later approved tasks"):
            StandingPlan(circular)

    def test_combined_scheduler_keeps_other_projects_moving_after_withhold(self):
        root = self.database.parent
        config = root / "pilot.json"
        projects = []
        plans = {}
        for i, key in enumerate(("alpha", "beta", "gamma"), 1):
            projects.append({"id": key, "name": key, "repository": f"owner/{key}", "branch": "development",
                             "checkout": key, "evidence_root": "exchange", "publish_readonly": True,
                             "conversation_url": sandbox_conversation(i, key),
                             "receipts": {"repository": "owner/receipts", "issue": i, "author_id": 2, "app_id": 3},
                             "opencode": {"provider": "opencode", "credential_profile": "shared",
                                          "settings": {"opencode_executable": "opencode"}}})
            plans[key] = StandingPlan([
                {"task_id": "TASK-1", "objective": "Read the README", "on_pass": "TASK-2"},
                {"task_id": "TASK-2", "objective": "Read the license"},
            ])
        config.write_text(json.dumps({"state": "runtime", "projects": projects}))
        pilot = Pilot(config)
        pilot.register()
        desktop = Mock()
        desktop.submit.return_value = Delivery.SUBMITTED
        pilot.desktop = desktop
        stop = Event()
        mutex = Lock()
        produced = []
        active = 0
        peak = 0
        first_pair = Event()

        def execute(task, _models, *, publish):
            nonlocal active, peak
            with mutex:
                produced.append((task.project_id, task.task_id))
                active += 1
                peak = max(active, peak)
                if active == 2:
                    first_pair.set()
            try:
                first_pair.wait(2)
                pilot.router.enqueue(task.project_id, task.task_id, task.repository, "a" * 40)
                return WorkerResult(task, "review_queued", "opencode/free")
            finally:
                with mutex:
                    active -= 1

        def receipts():
            for review in pilot.router.awaiting_receipts():
                if pilot.router.review_state(review.request_id) != "submitted":
                    continue
                verdict = "withhold" if review.project_id == "beta" else "pass"
                pilot.router.record_receipt(Receipt(review, review.receipt_source, review.request_id, verdict))
            return {}

        pilot.poll = receipts
        with patch("autodev.pilot.WorkerRunner") as runner, patch("builtins.print"):
            runner.return_value.execute.side_effect = execute
            scheduler = Thread(target=pilot._watch, args=(0.05, 2, plans, stop))
            scheduler.start()
            try:
                end = time.monotonic() + 13
                while time.monotonic() < end:
                    if all(pilot.router.dispatch_snapshot(key)[2].get("TASK-2")
                           and pilot.router.dispatch_snapshot(key)[2]["TASK-2"]["verdict"] == "pass"
                           for key in ("alpha", "gamma")):
                        break
                    time.sleep(0.03)
                self.assertEqual(plans["alpha"].next_task(pilot.router, "alpha"), (None, "plan_complete"))
                self.assertEqual(plans["beta"].next_task(pilot.router, "beta"), (None, "review_withheld"))
                self.assertEqual(plans["gamma"].next_task(pilot.router, "gamma"), (None, "plan_complete"))
            finally:
                stop.set()
                scheduler.join(4)
        self.assertEqual(peak, 2)
        self.assertEqual(len(produced), len(set(produced)))
        self.assertNotIn(("beta", "TASK-2"), produced)
