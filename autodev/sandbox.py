"""Run a three-project routing demonstration without network or credentials."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from .routing import Delivery, Receipt, Review, ReviewRouter


def sandbox_conversation(number: int, project: str) -> str:
    return f"https://chatgpt.com/g/g-p-{project}/c/{UUID(int=number)}"


class SimulatedDesktop:
    def __init__(self) -> None:
        self.deliveries: list[Review] = []

    def submit(self, review: Review) -> Delivery:
        self.deliveries.append(review)
        return Delivery.SUBMITTED


def demonstrate() -> dict:
    with TemporaryDirectory(prefix="autodev-routing-") as folder:
        router = ReviewRouter(Path(folder) / "reviews.sqlite3")
        for number in range(1, 4):
            project = f"sample-{number}"
            router.register(project, "Shared display name", f"sandbox/{project}",
                            sandbox_conversation(number, project), "sandbox-receipt-reader")

        def complete(number: int) -> Review:
            project = f"sample-{number}"
            return router.enqueue(project, "BUILD-1", f"sandbox/{project}", f"{number:040x}")

        with ThreadPoolExecutor(max_workers=3) as executor:
            completions = list(executor.map(complete, range(1, 4)))

        desktop = SimulatedDesktop()
        while router.pump_one(desktop) is not None:
            pass

        wrong_binding = replace(completions[0], conversation_url=completions[1].conversation_url)
        try:
            router.record_receipt(Receipt(wrong_binding, "sandbox-receipt-reader", "wrong", "pass"))
        except ValueError:
            wrong_route_rejected = True
        else:
            raise RuntimeError("Simulation accepted a receipt for another conversation")

        for request in reversed(desktop.deliveries):
            router.record_receipt(Receipt(request, "sandbox-receipt-reader", request.request_id, "pass"))
        return {"mode": "simulation", "wrong_route_rejected": wrong_route_rejected,
                "submissions": len(desktop.deliveries), "events": router.activity()}


if __name__ == "__main__":
    print(json.dumps(demonstrate(), indent=2))
