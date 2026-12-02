"""Fail-closed Windows adapter for an already-selected native ChatGPT conversation."""

from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess

from .routing import Delivery, Review, conversation_identity


WINDOWS = os.name == "nt"


class WindowsDesktop:
    def __init__(self, prompt_for: Callable[[Review], str]) -> None:
        self.prompt_for = prompt_for

    def inspect(self, conversation_url: str) -> Delivery:
        return self._invoke(conversation_url, "", inspect=True)

    def submit(self, review: Review) -> Delivery:
        return self._invoke(review.conversation_url, self.prompt_for(review), inspect=False)

    @staticmethod
    def _invoke(conversation_url: str, prompt: str, *, inspect: bool) -> Delivery:
        conversation_identity(conversation_url)
        if not WINDOWS:
            return Delivery.BLOCKED_BEFORE_SEND
        helper = Path(__file__).resolve().parent / "windows" / "chatgpt.ps1"
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        payload = json.dumps({"conversation_url": conversation_url, "prompt": prompt, "inspect": inspect})
        env = {**os.environ, "AUTODEV_CHATGPT_REQUEST": payload}
        try:
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-NonInteractive", "-STA", "-File", str(helper)],
                env=env, capture_output=True, timeout=30,
            )
        except FileNotFoundError:
            return Delivery.BLOCKED_BEFORE_SEND
        except subprocess.TimeoutExpired:
            return Delivery.UNCERTAIN
        if result.returncode == 0:
            return Delivery.SUBMITTED
        if result.returncode == 4:
            return Delivery.BLOCKED_BEFORE_SEND
        return Delivery.UNCERTAIN
