"""Fail-closed Windows adapter for an already-selected native ChatGPT conversation."""

from collections.abc import Callable
import json
import logging
import os
from pathlib import Path
import subprocess

from .routing import Delivery, Review, conversation_identity


WINDOWS = os.name == "nt"
DESKTOP_BLOCKERS = {
    6: "The verified conversation has no recognized visible composer.",
    7: "The verified conversation has multiple matching composers.",
    8: "The verified composer does not expose writable text through Windows accessibility.",
    9: "The verified composer already contains a draft.",
    10: "The foreground window changed or the desktop is locked.",
    11: "The verified conversation is still responding.",
    12: "A matching draft and one invokable Send button could not be verified.",
    13: "Windows did not expose exactly one visible native ChatGPT window.",
    14: "The requested native conversation could not be verified or changed during the check.",
    15: "Windows did not expose a stable composer identity.",
    16: "The test prompt is empty.",
}
DESKTOP_STAGES = {
    b"AUTODEV_STAGE:startup": "starting Windows accessibility",
    b"AUTODEV_STAGE:window": "locating the ChatGPT window",
    b"AUTODEV_STAGE:route": "verifying the chat URL",
    b"AUTODEV_STAGE:composer": "checking the composer",
    b"AUTODEV_STAGE:fill": "writing to the composer",
    b"AUTODEV_STAGE:send-check": "verifying the draft and Send button",
}


class WindowsDesktop:
    def __init__(self, prompt_for: Callable[[Review], str]) -> None:
        self.prompt_for = prompt_for

    def inspect(self, conversation_url: str) -> Delivery:
        return self._invoke(conversation_url, "", inspect=True)

    def submit(self, review: Review) -> Delivery:
        return self._invoke(review.conversation_url, self.prompt_for(review), inspect=False)

    def send_text(self, conversation_url: str, prompt: str) -> Delivery:
        return self._invoke(conversation_url, prompt, inspect=False)

    def test_send(self, conversation_url: str) -> Delivery:
        prompt = "AutoDev Supervisor test. Reply with AUTODEV OK. Use no tools and take no other action."
        return self._invoke(conversation_url, prompt, inspect=False)

    @staticmethod
    def _run_helper(payload: dict) -> subprocess.CompletedProcess:
        helper = Path(__file__).resolve().parent / "windows" / "chatgpt.ps1"
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        return subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-STA", "-File", str(helper)],
            env={**os.environ, "AUTODEV_CHATGPT_REQUEST": json.dumps(payload)},
            capture_output=True, timeout=30,
        )

    @classmethod
    def discover_open_chat(cls) -> str:
        if not WINDOWS:
            raise RuntimeError("The chat lookup requires the Windows desktop app.")
        result = cls._run_helper({"discover": True})
        if result.returncode:
            detail = DESKTOP_BLOCKERS.get(result.returncode, "The open ChatGPT conversation could not be identified.")
            raise RuntimeError(detail)
        url = result.stdout.decode("ascii").strip()
        conversation_identity(url)
        return url

    @classmethod
    def _invoke(cls, conversation_url: str, prompt: str, *, inspect: bool) -> Delivery:
        conversation_identity(conversation_url)
        if not WINDOWS:
            return Delivery.BLOCKED_BEFORE_SEND
        try:
            result = cls._run_helper({"conversation_url": conversation_url, "prompt": prompt, "inspect": inspect})
        except FileNotFoundError:
            logging.getLogger(__name__).warning("PowerShell could not be started.")
            return Delivery.BLOCKED_BEFORE_SEND
        except subprocess.TimeoutExpired:
            return Delivery.UNCERTAIN
        if result.returncode == 0:
            return Delivery.SUBMITTED
        if result.returncode in DESKTOP_BLOCKERS:
            logging.getLogger(__name__).warning(
                "Stopped before Send. %s", DESKTOP_BLOCKERS[result.returncode]
            )
            return Delivery.BLOCKED_BEFORE_SEND
        if result.returncode == 4:
            stage = DESKTOP_STAGES.get(result.stdout.strip()) if isinstance(result.stdout, bytes) else None
            if stage:
                logging.getLogger(__name__).warning("Windows accessibility failed while %s.", stage)
            return Delivery.BLOCKED_BEFORE_SEND
        return Delivery.UNCERTAIN


def main() -> int:
    """Verify a Windows ChatGPT conversation or send a one-shot sandbox test."""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("conversation_url", nargs="?")
    parser.add_argument("--test-send", action="store_true", help="Send one harmless message to a dedicated test chat.")
    args = parser.parse_args()
    if not WINDOWS:
        print("This check requires the code laptop's Windows session.")
        return 1
    url = args.conversation_url
    if args.test_send and not url:
        url = input("Paste the URL of the dedicated AutoDev test chat: ").strip()
    if not url:
        parser.error("a conversation URL is required for inspection")
    desktop = WindowsDesktop(lambda _: "")
    try:
        result = desktop.test_send(url) if args.test_send else desktop.inspect(url)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Conversation check could not run: {exc}")
        return 1
    if args.test_send:
        if result == Delivery.SUBMITTED:
            print("Send invoked. Look for AUTODEV OK in the AutoDev test chat.")
            return 0
        if result == Delivery.UNCERTAIN:
            print("Send outcome uncertain. Check the AutoDev test chat before retrying.")
        else:
            print("Test stopped before Send.")
        return 1
    if result == Delivery.SUBMITTED:
        print("Verified the exact active ChatGPT conversation. No message was sent.")
        return 0
    if result == Delivery.UNCERTAIN:
        print("Conversation inspection did not finish. No message was sent.")
    else:
        print("The exact active conversation URL could not be verified. No message was sent.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
