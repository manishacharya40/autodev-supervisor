"""Select successor tasks from a locally approved, bounded read-only plan."""

import hashlib
import json

from .routing import ProjectMode, ReviewRouter, TASK


class StandingPlan:
    def __init__(self, entries: list[dict]) -> None:
        if not isinstance(entries, list) or not entries:
            raise ValueError("An approved read-only plan requires at least one task")
        self.entries = {}
        for entry in entries:
            if not isinstance(entry, dict) or "task_id" not in entry:
                raise ValueError("A standing plan task must be an object with a task ID")
            task = entry["task_id"]
            if (not isinstance(task, str) or not TASK.fullmatch(task) or task in self.entries
                    or not isinstance(entry.get("objective"), str) or not entry["objective"].strip()
                    or set(entry) - {"task_id", "objective", "on_pass", "on_reject", "publish_paths"}):
                raise ValueError("Invalid or duplicate task in approved read-only plan")
            paths = entry.get("publish_paths", [])
            if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
                raise ValueError("Standing plan publication paths must be an exact file list")
            self.entries[task] = dict(entry)
        position = {task: index for index, task in enumerate(self.entries)}
        for task, entry in self.entries.items():
            for key in ("on_pass", "on_reject"):
                target = entry.get(key)
                if target is not None and (not isinstance(target, str) or target not in position
                                           or position[target] <= position[task]):
                    raise ValueError("Plan transitions must point to later approved tasks")
        self.digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()

    def next_task(self, router: ReviewRouter, project: str) -> tuple[dict | None, str]:
        mode, handover, reviews = router.dispatch_snapshot(project)
        if mode != ProjectMode.RUNNING or handover:
            return None, "supervisor_handover" if handover else mode.name.lower()
        if any(row["state"] != "reviewed" for row in reviews.values()):
            return None, "review_pending"
        current = next(iter(self.entries))
        for _ in self.entries:
            entry = self.entries[current]
            review = reviews.get(current)
            if review is None:
                return entry, "ready"
            verdict = review["verdict"]
            if verdict == "withhold":
                return None, "review_withheld"
            next_id = entry.get(f"on_{verdict}")
            if not next_id:
                return None, "plan_complete" if verdict == "pass" else "no_approved_correction"
            current = next_id
        return None, "plan_complete"
