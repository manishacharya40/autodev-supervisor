"""Fail-closed Windows adapter for an already-selected native ChatGPT conversation."""

from collections.abc import Callable
import json
import logging
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from .routing import Delivery, Review, chatgpt_project_identity, conversation_identity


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
    17: "The ChatGPT conversation reached its maximum length.",
    18: "The new conversation could not be verified inside the selected ChatGPT project.",
    19: "The selected ChatGPT Project has no unique clickable sidebar entry.",
    20: "The Project page opened, but Windows could not confirm a unique Project composer.",
    21: "Windows reported multiple visible chat routes after opening the Project.",
    22: "Windows still reported a different chat route after opening the Project.",
    23: "Windows reported multiple composers with the exact Project label.",
    24: "Windows reported visible editors, but none could be identified as the Project composer.",
    25: "Windows reported no visible enabled editors on the Project page.",
    26: "ChatGPT Classic did not return to the foreground in time to open the backup chat.",
    27: "The open ChatGPT chat could not be verified as part of the backup chat's Project.",
    28: "Windows could not activate the saved backup chat entry.",
    29: "After navigation, Windows reported a different conversation from the saved backup.",
    30: "After navigation, Windows did not report one visible conversation route.",
    31: "After navigation, Windows still reported the original conversation.",
    32: "Windows reported the saved conversation ID without its verified Project route.",
    33: "Windows could not identify the ChatGPT Search field after opening Search.",
    34: "ChatGPT Search did not provide one exact result for the saved backup chat.",
    35: "ChatGPT Search already contains a different query.",
    36: "Windows could not safely enter the backup chat name in the verified Search field.",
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
    def __init__(self, prompt_for: Callable[[Review], str], *,
                 backup_chat_name: Callable[[str, str], str] | None = None) -> None:
        self.prompt_for = prompt_for
        self.backup_chat_name = backup_chat_name

    def inspect(self, conversation_url: str) -> Delivery:
        return self._invoke(conversation_url, "", inspect=True)

    def submit(self, review: Review) -> Delivery:
        name = self.backup_chat_name(review.project_id, review.conversation_url) if self.backup_chat_name else ""
        options = {"require_active": True} if name else {}
        return self._invoke(review.conversation_url, self.prompt_for(review), inspect=False, **options)

    def send_text(self, conversation_url: str, prompt: str, *, conversation_name: str = "",
                  require_active: bool = False) -> Delivery:
        options = {"conversation_name": conversation_name} if conversation_name else {}
        if require_active:
            options["require_active"] = True
        return self._invoke(conversation_url, prompt, inspect=False, **options)

    def conversation_full(self, conversation_url: str) -> bool:
        conversation_identity(conversation_url)
        if not WINDOWS:
            return False
        return self._run_helper({"conversation_url": conversation_url, "check_limit": True}).returncode == 17

    def create_project_chat(self, project_url: str, outgoing_url: str, *, project_name: str = "") -> str:
        project = chatgpt_project_identity(project_url)
        outgoing_project, outgoing_id = conversation_identity(outgoing_url)
        if not WINDOWS or project != outgoing_project:
            raise ValueError("Chat creation requires a verified Windows conversation in the selected ChatGPT project.")
        marker = uuid4().hex
        result = self._run_helper({
            "conversation_url": project_url, "outgoing_url": outgoing_url, "project_name": project_name,
            "create": True,
            "prompt": f"AutoDev review setup {marker}. Reply OK. Use no tools and take no other action.",
        })
        if result.returncode:
            raise RuntimeError(DESKTOP_BLOCKERS.get(result.returncode, "New ChatGPT chat could not be verified."))
        url = result.stdout.decode("ascii").strip()
        new_project, new_id = conversation_identity(url)
        if new_project != project or new_id == outgoing_id:
            raise ValueError("The created chat does not match the selected ChatGPT project.")
        return url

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
    def _invoke(cls, conversation_url: str, prompt: str, *, inspect: bool, conversation_name: str = "",
                require_active: bool = False) -> Delivery:
        conversation_identity(conversation_url)
        if not WINDOWS:
            return Delivery.BLOCKED_BEFORE_SEND
        try:
            payload = {"conversation_url": conversation_url, "prompt": prompt, "inspect": inspect}
            if conversation_name:
                payload["conversation_name"] = conversation_name
            if require_active:
                payload["require_active"] = True
            result = cls._run_helper(payload)
        except FileNotFoundError:
            logging.getLogger(__name__).warning("PowerShell could not be started.")
            return Delivery.BLOCKED_BEFORE_SEND
        except subprocess.TimeoutExpired:
            return Delivery.UNCERTAIN
        if result.returncode == 0:
            return Delivery.SUBMITTED
        if inspect:
            return Delivery.BLOCKED_BEFORE_SEND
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
