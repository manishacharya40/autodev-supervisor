"""Create a ChatGPT Project conversation through the ordinary browser UI."""

import argparse
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .routing import chatgpt_project_identity, conversation_identity

COMPOSER = '#prompt-textarea:visible, textarea[data-testid="prompt-textarea"]:visible'


def verification_pending(page) -> bool:
    return page.title().strip().rstrip(".…").casefold() == "just a moment"


def verified_route(url: str) -> str:
    address = urlsplit(url)
    if address.scheme != "https" or address.netloc != "chatgpt.com":
        raise ValueError("The browser is outside the verified ChatGPT site.")
    return "https://chatgpt.com" + address.path.rstrip("/")


def is_project_page(url: str, project_url: str) -> bool:
    try:
        current = verified_route(url)
    except ValueError:
        return False
    return current in (project_url, project_url.removesuffix("/project"))


def wait_for_project_sign_in(page, project_url: str) -> None:
    from playwright.sync_api import Error

    page.bring_to_front()
    try:
        page.goto(project_url, wait_until="commit", timeout=30_000)
    except Error:
        print("Edge changed pages while opening the Project. Check the browser window.", flush=True)

    while True:
        reply = input("Finish signing in in Edge. When ChatGPT is ready, press Enter here, or type Q to quit. ")
        if reply.strip().lower() == "q":
            raise RuntimeError("Stopped before creating a chat.")
        if not is_project_page(page.url, project_url):
            try:
                route = verified_route(page.url)
                if route == "https://chatgpt.com":
                    page.goto(project_url, wait_until="commit", timeout=30_000)
            except (Error, ValueError):
                pass
        if is_project_page(page.url, project_url):
            try:
                page.locator(COMPOSER).first.wait_for(state="visible", timeout=10_000)
            except Error:
                pass
            else:
                if is_project_page(page.url, project_url):
                    return
        if verification_pending(page):
            print("ChatGPT is still checking the browser. Wait for it to finish in Edge or type Q to quit.", flush=True)
        else:
            print("The Project composer is still unavailable. Continue in Edge. No test message was sent.", flush=True)


def create_project_chat(page, project_url: str, *, already_open: bool = False) -> str:
    """Open the exact Project directly and return its new conversation after one send."""
    from playwright.sync_api import Error, TimeoutError

    project = chatgpt_project_identity(project_url)
    if not already_open:
        page.goto(project_url, wait_until="domcontentloaded", timeout=30_000)

    def confirm_project() -> None:
        if not is_project_page(page.url, project_url):
            raise ValueError("The browser did not open the selected ChatGPT Project. Check sign-in and Project access.")

    confirm_project()
    if verification_pending(page):
        raise RuntimeError("ChatGPT is checking the browser. No test message was sent.")
    composer = page.locator(COMPOSER)
    try:
        composer.first.wait_for(state="visible", timeout=15_000)
        if composer.count() != 1:
            raise ValueError("More than one visible Project composer was found.")
        if not composer.is_editable():
            raise ValueError("The Project composer is not editable.")
        existing = composer.evaluate("el => el.value ?? el.textContent")
        if existing.strip():
            raise ValueError("The Project composer already has a draft.")
        confirm_project()
        marker = f"AutoDev chat setup {uuid4().hex}. Reply OK. Use no tools."
        composer.fill(marker)
        send = page.locator(
            'button[data-testid="send-button"]:visible, button[aria-label="Send prompt"]:visible'
        )
        send.first.wait_for(state="visible", timeout=10_000)
        if send.count() != 1:
            raise ValueError("More than one visible Send button was found.")
    except TimeoutError as exc:
        raise RuntimeError("The Project composer or its Send button did not become ready.") from exc

    confirm_project()
    if composer.evaluate("el => el.value ?? el.textContent") != marker:
        raise ValueError("The Project composer changed before Send.")
    try:
        send.click(timeout=5_000)
        page.wait_for_url(
            lambda url: urlsplit(url).path.startswith(f"{project}/c/"),
            timeout=30_000,
            wait_until="commit",
        )
        created = verified_route(page.url)
        if conversation_identity(created)[0] != project:
            raise ValueError("The new chat is outside the selected Project.")
        page.get_by_text(marker, exact=True).first.wait_for(state="visible", timeout=15_000)
        if verified_route(page.url) != created:
            raise ValueError("The browser switched chats after Send.")
    except (Error, ValueError) as exc:
        raise RuntimeError("Chat creation could not be confirmed after Send. Check the Project before retrying.") from exc
    return created


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_url", nargs="?", help="The ChatGPT Project link ending in /project")
    parser.add_argument("--profile", type=Path, required=True, help="A dedicated browser profile directory for AutoDev")
    parser.add_argument("--channel", choices=("msedge", "chrome"), default="msedge")
    parser.add_argument("--confirm-browser", action="store_true", help="Allow manual sign-in before the test send")
    args = parser.parse_args()
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        parser.exit(1, "Install Playwright in the Python environment running this check.\n")

    try:
        project_url = args.project_url
        if project_url is None:
            from .desktop import WindowsDesktop

            print("Open any existing chat inside the Project in ChatGPT Classic within 8 seconds.", flush=True)
            time.sleep(8)
            project, _ = conversation_identity(WindowsDesktop.discover_open_chat())
            if project is None:
                raise ValueError("The open chat is outside a ChatGPT Project.")
            project_url = f"https://chatgpt.com{project}/project"
        chatgpt_project_identity(project_url)
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(args.profile.resolve()), channel=args.channel,
                headless=not args.confirm_browser,
                chromium_sandbox=True,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                if args.confirm_browser:
                    wait_for_project_sign_in(page, project_url)
                created = create_project_chat(page, project_url, already_open=args.confirm_browser)
                print(f"PASS: Created a new chat in the selected Project.\n{created}", flush=True)
            finally:
                context.close()
    except Error:
        parser.exit(1, "Edge could not complete the browser check. Check the browser window or sign-in before retrying.\n")
    except (ValueError, RuntimeError, subprocess.SubprocessError, EOFError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
