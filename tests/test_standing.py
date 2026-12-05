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
from autodev.standing import StandingPlan, plan_preview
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

    def test_completion_counts_corrections_separately_from_direct_passes(self):
        self.review("first", "first", "reject")
        self.review("first", "correct", "pass")
        self.review("first", "second", "pass")
        self.review("first", "manual-review", "pass")
        self.assertEqual(self.plan.next_task(self.router, "first"), (None, "plan_complete"))
        self.assertEqual(self.plan.completion_summary(self.router, "first"), {
            "passed": 1, "corrections_passed": 1, "rejected_reviews": 1, "pending_reviews": 0,
        })

    def test_plan_preview_flags_unreachable_tasks_and_missing_code_approval(self):
        preview = plan_preview({"approved_readonly_plan": [
            {"task_id": "first", "objective": "Edit README", "publish_paths": ["README.md"],
             "on_reject": "correct"},
            {"task_id": "correct", "objective": "Inspect README", "acceptance_criteria": ["Report the heading."]},
            {"task_id": "unreachable", "objective": "Inspect license"},
        ]})
        self.assertEqual(preview[0]["paths"], ["README.md"])
        self.assertEqual(preview[0]["on_reject"], "correct")
        self.assertIn("This code task has no approved test command.", preview[0]["warnings"])
        self.assertIn("The project has not approved all of these file edits.", preview[0]["warnings"])
        self.assertEqual(preview[1]["warnings"], [])
        self.assertIn("No transition from the first task reaches this task.", preview[2]["warnings"])

    def test_plan_binding_rejects_changed_objectives_and_cycles(self):
        self.router.register_standing_plan("first", self.plan.digest)
        changed = StandingPlan([{**self.entries[0], "objective": "Different"}, *self.entries[1:]])
        with self.assertRaisesRegex(ValueError, "changed"):
            ReviewRouter(self.database).register_standing_plan("first", changed.digest)
        circular = [*self.entries[:2], {**self.entries[2], "on_reject": "first"}]
        with self.assertRaisesRegex(ValueError, "later approved tasks"):
            StandingPlan(circular)

    def test_unsuccessful_terminal_states_queue_diagnosis_without_an_evidence_commit(self):
        pilot = object.__new__(Pilot)
        pilot.router = self.router
        task = Mock(project_id="first", repository="sandbox/first", objective="Read requirements",
                    acceptance_criteria=("Check headings",))
        outcomes = (("failed", "OpenCode exit code 7", "FAILED"),
                    ("crashed", "worker_crash_needs_reconciliation", "CRASHED"),
                    ("interrupted", "Worker timed out after 30s. PRIVATE_LOG_VALUE", "TIMEOUT"),
                    ("evidence_missing", "worker_report_missing", "EVIDENCE_MISSING"))
        for index, (state, reason, outcome) in enumerate(outcomes):
            with self.subTest(state=state):
                task.task_id = f"JOB-{index}"
                result = WorkerResult(task, state, "fixture/free", reason)
                queued = pilot._queue_diagnosis(result)
                self.assertEqual(pilot._queue_diagnosis(result), queued)
                self.assertEqual(queued.evidence_commit, "")
                self.assertEqual(json.loads(queued.failure)["outcome"], outcome)
                self.assertNotIn("PRIVATE_LOG_VALUE", queued.failure)

    def test_authenticated_failed_review_dispatches_scoped_correction_after_restart(self):
        result = self.router.enqueue("first", "first", "sandbox/first", "", failure="worker failed")
        desktop = Mock()
        desktop.submit.return_value = Delivery.SUBMITTED
        self.assertEqual(self.router.pump_one(desktop), result)
        with self.assertRaisesRegex(ValueError, "cannot approve"):
            self.router.record_receipt(Receipt(result, "fixture", "failure-receipt", "pass"))
        with self.assertRaisesRegex(ValueError, "active review binding"):
            self.router.record_receipt(Receipt(result, "untrusted", "failure-receipt", "reject", "Read more"))
        self.router.record_receipt(Receipt(result, "fixture", "failure-receipt", "reject", "Check the second line."))
        plan = StandingPlan([{"task_id": "first", "objective": "Read the README", "on_pass": "second",
                              "acceptance_criteria": ["Identify the heading"]}, self.entries[2]],
                            dynamic_corrections=True)
        router = ReviewRouter(self.database)
        correction, reason = plan.next_task(router, "first")
        self.assertEqual(reason, "correction_required")
        self.assertNotIn("publish_paths", correction)
        self.assertIn("Check the second line.", correction["objective"])
        self.assertEqual(correction["acceptance_criteria"], ["Identify the heading"])
        self.assertEqual(plan.next_task(ReviewRouter(self.database), "first")[0]["task_id"], correction["task_id"])
        self.review("first", correction["task_id"], "pass")
        self.assertEqual(plan.next_task(router, "first")[0]["task_id"], "second")

    def test_dynamic_readonly_correction_budget_is_bounded(self):
        plan = StandingPlan([{"task_id": "first", "objective": "Read the README"}], dynamic_corrections=True)
        desktop = Mock()
        desktop.submit.return_value = Delivery.SUBMITTED
        for index in range(3):
            entry, _ = plan.next_task(self.router, "first")
            review = self.router.enqueue("first", entry["task_id"], "sandbox/first", "", failure="failed")
            self.router.pump_one(desktop)
            self.router.record_receipt(Receipt(review, "fixture", f"receipt-{index}", "reject", "Read it again"))
        self.assertEqual(plan.next_task(self.router, "first"), (None, "correction_limit_exhausted"))

    def test_scheduler_routes_failed_work_to_a_correction_and_advances(self):
        key = "alpha"
        plan = StandingPlan([
            {"task_id": "TASK-1", "objective": "Read the README", "on_pass": "TASK-2"},
            {"task_id": "TASK-2", "objective": "Read the license"},
        ], dynamic_corrections=True)
        root = self.database.parent
        config = root / "failure-pilot.json"
        config.write_text(json.dumps({"state": "pilot", "projects": [{
            "id": key, "name": key, "repository": "owner/alpha", "branch": "development", "checkout": key,
            "evidence_root": "exchange", "publish_readonly": True,
            "conversation_url": sandbox_conversation(3, key),
            "receipts": {"repository": "owner/receipts", "issue": 1, "author_id": 2, "app_id": 3},
            "opencode": {"provider": "opencode", "credential_profile": "fixture",
                         "settings": {"opencode_executable": "opencode"}},
        }]}))
        pilot = Pilot(config)
        pilot.register()
        comments, tasks = [], []
        finished = Event()
        pilot.github = Mock()
        pilot.github.get.side_effect = lambda _: list(comments)

        def simulate_delivery(review):
            payload = {"request_id": review.request_id, "verdict": "pass"}
            if review.task_id == "TASK-1":
                self.assertEqual(review.evidence_commit, "")
                self.assertEqual(json.loads(review.failure)["outcome"], "FAILED")
                payload.update(verdict="reject", correction="Read and report the exact README heading.")
            comments.append({"id": len(comments) + 1, "issue_url": "https://api.github.com/repos/owner/receipts/issues/1",
                             "user": {"id": 2}, "performed_via_github_app": {"id": 3},
                             "body": f"Checked.\n```autodev-receipt\n{json.dumps(payload)}\n```"})
            return Delivery.SUBMITTED

        pilot.desktop = Mock()
        pilot.desktop.submit.side_effect = simulate_delivery

        def simulate_worker(task, models, *, publish):
            tasks.append(task.task_id)
            if task.task_id == "TASK-1":
                return WorkerResult(task, "failed", "fixture/free", "OpenCode exit code 5")
            self.assertTrue(models.settings["opencode_readonly"])
            pilot.router.enqueue(key, task.task_id, task.repository, "a" * 40)
            return WorkerResult(task, "review_queued", "fixture/free")

        def report(event, **_):
            if event.get("standing_plan", {}).get("state") == "plan_complete":
                finished.set()

        stop = Event()
        with patch("autodev.pilot.WorkerRunner") as runner, patch("builtins.print") as printed:
            runner.return_value.execute.side_effect = simulate_worker
            printed.side_effect = lambda value, **kwargs: report(json.loads(value), **kwargs)
            scheduler = Thread(target=pilot._watch, args=(0.05, 1, {key: plan}, stop))
            scheduler.start()
            try:
                self.assertTrue(finished.wait(12))
            finally:
                stop.set()
                scheduler.join(5)
        self.assertEqual(len(tasks), 3)
        self.assertTrue(tasks[1].startswith("correction-"))
        self.assertEqual((tasks[0], tasks[-1]), ("TASK-1", "TASK-2"))
        self.assertEqual(pilot.desktop.submit.call_count, 3)
        completion = json.loads((pilot.root / "dispatch" / f"{key}.json").read_bytes())["completion"]
        self.assertEqual(completion, {"passed": 1, "corrections_passed": 1,
                                      "rejected_reviews": 1, "pending_reviews": 0})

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
