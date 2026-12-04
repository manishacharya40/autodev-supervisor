"""Send reviews to saved conversation URLs in a dedicated browser profile."""

from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import logging
from pathlib import Path

from .project_web import COMPOSER, verification_pending, verified_route
from .routing import Delivery, Review, conversation_identity

SEND = 'button[data-testid="send-button"]:visible, button[aria-label="Send prompt"]:visible'
GENERATING = 'button[data-testid="stop-button"]:visible, button[aria-label="Stop generating"]:visible'
LIMIT = "You've reached the maximum length for this conversation"


class BrowserReview:
    """Keep the review page alive while ChatGPT generates and posts receipts."""

    def __init__(self, profile: Path, channel: str, prompt_for) -> None:
        if channel not in {"msedge", "chrome"}:
            raise ValueError("The review browser must be msedge or chrome.")
        if find_spec("playwright") is None:
            raise ValueError("Browser reviews require Playwright in the AutoDev runtime.")
        self.profile = profile
        self.channel = channel
        self.prompt_for = prompt_for
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="autodev-browser")
        self.playwright = self.context = None
        self.pages = {}

    def _open(self, url: str):
        from playwright.sync_api import sync_playwright

        if self.context is None:
            self.playwright = sync_playwright().start()
            try:
                self.context = self.playwright.chromium.launch_persistent_context(
                    str(self.profile), channel=self.channel, headless=False, chromium_sandbox=True,
                )
            except Exception:
                self.playwright.stop()
                self.playwright = None
                raise
        page = self.pages.get(url)
        if page is None or page.is_closed():
            page = self.pages[url] = self.context.new_page()
        try:
            current = verified_route(page.url)
        except ValueError:
            current = None
        if current != url:
            page.goto(url, wait_until="domcontentloaded", timeout=20_000)
        self._verify(page, url)
        return page

    @staticmethod
    def _verify(page, url: str) -> None:
        if verified_route(page.url) != url or verification_pending(page):
            raise ValueError("The browser could not verify the saved ChatGPT conversation. Check sign-in and Project access.")

    def conversation_full(self, url: str) -> bool:
        conversation_identity(url)
        return self.executor.submit(self._full, url).result()

    def _full(self, url: str) -> bool:
        from playwright.sync_api import Error

        try:
            page = self._open(url)
            return page.get_by_text(LIMIT, exact=False).first.is_visible()
        except (Error, ValueError):
            return False

    def submit(self, review: Review) -> Delivery:
        return self.send_text(review.conversation_url, self.prompt_for(review))

    def send_text(self, url: str, prompt: str, *, conversation_name: str = "") -> Delivery:
        conversation_identity(url)
        if not prompt.strip():
            return Delivery.BLOCKED_BEFORE_SEND
        return self.executor.submit(self._send, url, prompt).result()

    def _send(self, url: str, prompt: str) -> Delivery:
        from playwright.sync_api import Error

        attempted = False
        try:
            page = self._open(url)
            composer = page.locator(COMPOSER)
            composer.first.wait_for(state="visible", timeout=15_000)
            if composer.count() != 1 or not composer.is_editable():
                raise ValueError("The saved chat does not have one writable composer.")
            if page.locator(GENERATING).count():
                raise ValueError("The saved chat is still responding.")
            if composer.evaluate("el => el.value ?? el.innerText").strip():
                raise ValueError("The saved chat already has a draft.")
            self._verify(page, url)
            composer.fill(prompt)
            button = page.locator(SEND)
            button.first.wait_for(state="visible", timeout=5_000)
            if button.count() != 1 or composer.evaluate("el => el.value ?? el.innerText").strip() != prompt.strip():
                raise ValueError("The browser could not verify the review draft and Send button.")
            self._verify(page, url)
            attempted = True
            button.click(timeout=5_000)
            return Delivery.SUBMITTED
        except (Error, ValueError) as exc:
            log = logging.getLogger(__name__)
            if attempted:
                log.warning("Browser send was attempted. Waiting for GitHub reconciliation before any retry.")
                return Delivery.UNCERTAIN
            reason = str(exc) if isinstance(exc, ValueError) else "The saved chat did not become ready."
            log.warning("Browser stopped before Send. %s", reason)
            return Delivery.BLOCKED_BEFORE_SEND

    def close(self) -> None:
        def stop_browser():
            try:
                if self.context is not None:
                    self.context.close()
            finally:
                if self.playwright is not None:
                    self.playwright.stop()

        try:
            self.executor.submit(stop_browser).result()
        finally:
            self.executor.shutdown()
