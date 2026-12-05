"""Send opt-in operator alerts to Telegram or a private ntfy topic."""

from dataclasses import dataclass
from datetime import UTC, datetime
import errno
from hashlib import sha256
from http.client import HTTPException
import json
from pathlib import Path
import re
import socket
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .model_failover import atomic_write_json

SETTINGS = "phone-alerts.json"
HISTORY = "phone-alert-history.json"
WAIT_BEFORE_REMINDER = 120
TEST_MESSAGE = "This is a test of AutoDev operator alerts."

PLAN_ACTIONS = {
    "code_preflight_blocked": "A code task is waiting for its preflight. Open AutoDev Details to see what needs attention.",
    "blocked": "The scheduler stopped. Open AutoDev Details to see the blocker.",
    "review_withheld": "A supervisor withheld approval. Check AutoDev Details for the review.",
    "correction_limit_exhausted": "Automatic corrections are exhausted. Check AutoDev Details.",
    "no_approved_correction": "A rejected task needs an approved correction. Check AutoDev Details.",
    "no_scoped_correction": "A supervisor did not provide a scoped correction. Check AutoDev Details.",
    "low_free_storage": "Free disk space on the AutoDev computer so work can resume.",
    "low_free_memory": "Free memory on the AutoDev computer so work can resume.",
    "free_memory_could_not_be_verified": "AutoDev cannot verify available memory. Check the Resources settings.",
}
RESOURCE_WAITS = {"low_free_storage", "low_free_memory", "free_memory_could_not_be_verified"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UnsentAlert(ValueError):
    """The transport established that no message was accepted."""


def _known_connection_failure(error: URLError) -> bool:
    reason = error.reason
    return isinstance(reason, (socket.gaierror, ConnectionRefusedError)) or (
        isinstance(reason, OSError) and reason.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}
    )


@dataclass(frozen=True)
class Destination:
    server: str
    topic: str
    token: str

    @property
    def url(self) -> str:
        return f"{self.server}/{self.topic}"

    @classmethod
    def parse(cls, settings: dict):
        if any(not isinstance(settings.get(key, ""), str) for key in ("server", "topic", "token")):
            raise ValueError("Enter an ntfy server, topic and publish token.")
        server = settings.get("server", "").strip().rstrip("/")
        topic = settings.get("topic", "").strip()
        token = settings.get("token", "").strip()
        uri = urlsplit(server)
        try:
            port = uri.port
        except ValueError:
            raise ValueError("Enter a valid port for your ntfy server.") from None
        if (uri.scheme != "https" or not uri.hostname or uri.username is not None or uri.password is not None
                or port == 0 or uri.query or uri.fragment or uri.path or re.search(r"[\s\\]", server)):
            raise ValueError("Enter the HTTPS address of your ntfy server without a path.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
            raise ValueError("Enter the name of your private ntfy topic.")
        if not re.fullmatch(r"[A-Za-z0-9_.~+-]{12,512}", token):
            raise ValueError("Enter the publish access token for that topic.")
        return cls(server, topic, token)


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def status(data: Path, *, settings_data: Path | None = None) -> dict:
    settings = _read((settings_data or data) / SETTINGS)
    history = _read(data / HISTORY)
    return {"enabled": bool(settings), "server": settings.get("server", "https://ntfy.sh"),
            "topic": settings.get("topic", ""), "last": history.get("last"),
            **({"provider": "telegram"} if settings.get("provider") == "telegram" else {})}


@dataclass(frozen=True)
class TelegramDestination:
    token: str
    chat_id: int

    @property
    def url(self) -> str:
        return f"telegram:{self.chat_id}"


def _telegram_request(token: str, method: str, payload: dict):
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,100}", token):
        raise ValueError("Enter the bot token from Telegram’s BotFather.")
    request = Request(f"https://api.telegram.org/bot{token}/{method}",
                      data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"},
                      method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            receipt = json.loads(response.read(4 * 1024 * 1024))
        if isinstance(receipt, dict) and receipt.get("ok") is True and "result" in receipt:
            return receipt["result"]
    except HTTPError as exc:
        code = exc.code
        exc.close()
        if code == 429:
            raise UnsentAlert("Telegram rate-limited the request.") from None
        if code in (401, 404):
            raise ValueError("Telegram declined the bot token or destination.") from None
        if code == 409 and method == "getUpdates":
            raise ValueError("Use a dedicated Telegram bot that is not connected to another automation.") from None
    except URLError as exc:
        if _known_connection_failure(exc):
            raise UnsentAlert("Could not connect to Telegram.") from None
    except (OSError, ValueError, HTTPException):
        pass
    raise ValueError("Telegram did not confirm the request. Check your phone before retrying.")


def _pair_telegram(token: str, code: str) -> TelegramDestination:
    if not isinstance(code, str) or not re.fullmatch(r"autodev-[a-f0-9]{32}", code):
        raise ValueError("Open Phone alerts again to get a new pairing message.")
    updates = _telegram_request(token, "getUpdates", {"allowed_updates": ["message"], "timeout": 0})
    chat_ids = set()
    for update in updates if isinstance(updates, list) else []:
        if not isinstance(update, dict) or not isinstance(update.get("message"), dict):
            continue
        message = update["message"]
        chat = message.get("chat")
        if (message.get("text") == code and isinstance(chat, dict) and chat.get("type") == "private"
                and type(chat.get("id")) is int and chat["id"] > 0):
            chat_ids.add(chat["id"])
    if len(chat_ids) != 1:
        raise ValueError("Send the pairing message to your bot in a private Telegram chat, then try again.")
    return TelegramDestination(token, chat_ids.pop())


def _require_private(target: Destination) -> None:
    try:
        with build_opener(NoRedirect()).open(target.url + "/json?poll=1", timeout=5):
            pass
    except HTTPError as exc:
        status_code = exc.code
        exc.close()
        if status_code in (401, 403):
            return
        raise ValueError("AutoDev could not verify that the ntfy topic is private.") from None
    except (OSError, HTTPException):
        raise ValueError("AutoDev could not reach the ntfy server.") from None
    raise ValueError("This topic allows anonymous reads. Choose a private ntfy topic.")


def _publish(target: Destination | TelegramDestination, message: str) -> None:
    if isinstance(target, TelegramDestination):
        sent = _telegram_request(target.token, "sendMessage", {
            "chat_id": target.chat_id, "text": message, "disable_notification": False,
        })
        chat = sent.get("chat") if isinstance(sent, dict) else None
        if (not isinstance(chat, dict) or chat.get("id") != target.chat_id or chat.get("type") != "private"
                or not sent.get("message_id")):
            raise ValueError("Telegram did not confirm the alert. Check your phone before retrying.")
        return
    headers = {"Authorization": "Bearer " + target.token, "Title": "AutoDev",
               "Priority": "high", "Content-Type": "text/plain; charset=utf-8"}
    request = Request(target.url, data=message.encode("utf-8"), headers=headers, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            receipt = json.loads(response.read(65536))
        if receipt.get("topic") != target.topic or receipt.get("event") != "message" or not receipt.get("id"):
            raise ValueError("Unexpected delivery response.")
    except HTTPError as exc:
        status_code = exc.code
        exc.close()
        if status_code == 429:
            raise UnsentAlert("ntfy rate-limited the alert.") from None
        if status_code in (401, 403):
            raise ValueError("ntfy declined the publish token for this topic.") from None
        raise ValueError("ntfy did not confirm the alert. Check your phone before trying again.") from None
    except URLError as exc:
        if _known_connection_failure(exc):
            raise UnsentAlert("Could not connect to ntfy.") from None
        raise ValueError("ntfy did not confirm the alert. Check your phone before trying again.") from None
    except (OSError, ValueError, AttributeError, HTTPException):
        raise ValueError("ntfy did not confirm the alert. Check your phone before trying again.") from None


def enable_and_test(data: Path, form: dict) -> None:
    if not isinstance(form, dict):
        raise ValueError("Enter an ntfy server, topic and publish token.")
    settings = dict(form)
    previous = _read(data / SETTINGS)
    if settings.get("provider") == "telegram":
        token = settings.get("token")
        if token:
            target = _pair_telegram(token.strip() if isinstance(token, str) else token, settings.get("pairing_code"))
        elif previous.get("provider") == "telegram":
            target = TelegramDestination(previous["token"], previous["chat_id"])
        else:
            raise ValueError("Enter the bot token from Telegram’s BotFather.")
        _publish(target, TEST_MESSAGE)
        atomic_write_json(data / SETTINGS, {"provider": "telegram", "token": target.token, "chat_id": target.chat_id})
        return
    if not settings.get("token") and all(settings.get(key) == previous.get(key) for key in ("server", "topic")):
        settings["token"] = previous.get("token", "")
    target = Destination.parse(settings)
    _require_private(target)
    _publish(target, TEST_MESSAGE)
    atomic_write_json(data / SETTINGS, {"server": target.server, "topic": target.topic, "token": target.token})


def test_saved_telegram(data: Path) -> bool:
    settings = _read(data / SETTINGS)
    if settings.get("provider") != "telegram":
        return False
    target = TelegramDestination(settings["token"], settings["chat_id"])
    _publish(target, "AutoDev installation check. Telegram alerts are connected.")
    return True


def _overdue(value, now: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return (now - datetime.fromisoformat(value)).total_seconds() >= WAIT_BEFORE_REMINDER
    except (TypeError, ValueError):
        return False


def needed_alerts(snapshot: dict, now: datetime):
    projects = snapshot["projects"]
    service = snapshot.get("service") or {}
    if service.get("state") == "blocked" and not service.get("retryable"):
        yield "service:blocked", "The AutoDev supervisor stopped. Open the dashboard to see what needs attention."
    elif service.get("state") == "running" and any(
            (project.get("supervisor") or {}).get("mode") == "running" for project in projects):
        health = snapshot.get("health") or {}
        receipts = health.get("receipt_worker") or {}
        if _overdue(receipts.get("errors_since"), now):
            yield ("service:receipt-poll",
                   "AutoDev cannot verify GitHub receipts. Check the GitHub connection and dashboard.")
        elif any(signal.get("stale") and _overdue(signal.get("observed_at"), now)
                 for signal in health.values()):
            yield "service:stale", "An AutoDev component is unresponsive. Check the dashboard."
    installation = snapshot.get("installation_verification") or {}
    for check, result in installation.get("checks", {}).items():
        if check == "chatgpt" and result.get("waiting_for_receipt") and _overdue(result.get("updated_at"), now):
            yield "installation:receipt", "AutoDev setup is waiting for a GitHub receipt. Check ChatGPT Classic for a prompt."
        elif check != "telegram" and result["state"] == "failed":
            yield f"installation:{check}", "An AutoDev installation check failed. Open Installation checks for details."
    for project in projects:
        state = project.get("supervisor")
        briefing = (state or {}).get("briefing") or {}
        if briefing.get("state") == "blocked" or (
                briefing.get("state") == "uncertain" and _overdue(briefing.get("updated_at"), now)):
            yield (f"{project['id']}:briefing:{briefing['state']}",
                   "AutoDev needs you to check the primary ChatGPT chat before the project can start.")
        if not state or state["mode"] != "running":
            continue
        key = project["id"]
        dispatch = project.get("dispatch") or {}
        dispatch_state = dispatch.get("state")
        if dispatch_state == "plan_complete":
            summary = dispatch.get("completion")
            if summary:
                details = (f" Direct passes {summary['passed']}. Correction approvals {summary['corrections_passed']}."
                           f" Reviews pending {summary['pending_reviews']}.")
            else:
                details = ""
            yield f"{key}:plan-complete", f"An AutoDev plan finished.{details} Open the dashboard for details."
            continue
        handover = state["handover"]
        if handover and handover["activated_at"] is None:
            generation = handover["generation"]
            if handover["delivery"] == "blocked":
                yield (f"{key}:{generation}:handover-blocked",
                       "An AutoDev handover is blocked. Open the backup chat, then choose Retry handover in the dashboard.")
            elif handover.get("open_chat") and handover["delivery"] == "ready":
                yield f"{key}:{generation}:open", "Open the backup chat named in the AutoDev dashboard."
            elif handover["delivery"] in {"submitted", "uncertain"} and _overdue(handover.get("delivery_at"), now):
                yield (f"{key}:{generation}:ack",
                       "AutoDev is waiting for a handover acknowledgment. Check ChatGPT Classic for a GitHub prompt.")
            continue
        pool = state.get("backup_chats")
        if pool and pool["full"] and not pool["available"]:
            yield f"{key}:{state['generation']}:exhausted", "AutoDev needs a new backup chat. Open the dashboard."
            continue
        if pool and len(pool["available"]) == 1 and not pool["full"]:
            yield f"{key}:one-backup", "An AutoDev project has one backup chat left. Add another under Backup chats."
        review = state["review"]
        if review and review["state"] in {"submitted", "uncertain"} and _overdue(review.get("updated_at"), now):
            yield (f"{key}:{review['task_id']}:{state['generation']}:receipt",
                   "AutoDev is waiting for a review receipt. Check ChatGPT Classic for a GitHub prompt.")
        elif review and review["state"] == "blocked" and review.get("send_attempts", 0) >= 4:
            yield (f"{key}:{review['task_id']}:{state['generation']}:review-blocked",
                   "AutoDev could not send a review. Open its linked ChatGPT chat, then choose Retry review in the dashboard.")

        task = dispatch.get("task") or "project"
        if project.get("checkout_missing"):
            yield f"{key}:checkout", "The AutoDev checkout is missing. Choose Restore checkout in the dashboard."
        elif dispatch_state in PLAN_ACTIONS:
            if dispatch_state not in RESOURCE_WAITS or _overdue(dispatch.get("observed_at"), now):
                yield f"{key}:{task}:{dispatch_state}", PLAN_ACTIONS[dispatch_state]
        else:
            worker = project.get("worker") or {}
            if dispatch.get("task") and worker.get("task") != dispatch["task"]:
                continue
            retry = worker.get("publication_retry")
            phase = worker.get("publication_phase") or {}
            if (retry is not None and retry.get("retry_at") is None) or (
                    retry is None and phase.get("state") == "blocked"):
                yield (f"{key}:{worker['task']}:publication",
                       "GitHub evidence publication needs attention. Open AutoDev Details for the blocker.")
            elif (worker.get("status") in {"blocked", "provider_wait", "worker_recovery_wait"}
                  and worker.get("retry_at") is None):
                yield (f"{key}:{worker['task']}:worker",
                       "An AutoDev worker needs attention. Open Details to see what stopped it.")
            elif (worker.get("progress_stalled") and (not review or review["state"] == "reviewed")
                  and dispatch_state in {None, "running"}):
                yield (f"{key}:{worker['task']}:stalled",
                       "An AutoDev worker is still running but has shown no new progress. Check the dashboard.")


def watch(data: Path, current_status, stop, *, settings_data: Path | None = None) -> None:
    """Run outside the supervisor so a push failure cannot block work."""
    settings_path = (settings_data or data) / SETTINGS
    retry_after = 0.0
    while not stop.is_set():
        try:
            settings = _read(settings_path)
            if settings and time.monotonic() >= retry_after:
                target = (TelegramDestination(settings["token"], settings["chat_id"])
                          if settings.get("provider") == "telegram" else Destination.parse(settings))
                history = _read(data / HISTORY)
                sent = history.get("sent", {})
                now = datetime.now(UTC)
                events = dict(needed_alerts(current_status(), now))
                previous = history.get("active")
                active = {event: event if previous is None else previous.get(event) or uuid4().hex for event in events}
                if active != previous:
                    history["active"] = active
                    atomic_write_json(data / HISTORY, history)
                for event, message in events.items():
                    key = sha256(f"{target.url}\0{active[event]}".encode()).hexdigest()
                    if key in sent:
                        continue
                    if stop.is_set() or _read(settings_path) != settings:
                        break
                    try:
                        if isinstance(target, Destination):
                            _require_private(target)
                    except ValueError as exc:
                        history.update(last=str(exc))
                        atomic_write_json(data / HISTORY, history)
                        retry_after = time.monotonic() + 30
                        break
                    if stop.is_set() or _read(settings_path) != settings:
                        break
                    # Mark before POST. A lost response must not replay a delivered push.
                    sent[key] = now.timestamp()
                    history.update(sent=sent, last="Sending a phone alert.")
                    atomic_write_json(data / HISTORY, history)
                    try:
                        _publish(target, message)
                    except UnsentAlert as exc:
                        del sent[key]
                        history["last"] = f"{exc} AutoDev will retry."
                        retry_after = time.monotonic() + 30
                    except ValueError as exc:
                        history["last"] = str(exc)
                    else:
                        history["last"] = "Phone alert accepted by Telegram." if isinstance(
                            target, TelegramDestination) else "Phone alert accepted by ntfy."
                    atomic_write_json(data / HISTORY, history)
                    break
        except (OSError, ValueError, KeyError, sqlite3.Error):
            retry_after = time.monotonic() + 30
        stop.wait(5)
