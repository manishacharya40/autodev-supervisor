"""Read a configured local Agent Server conversation without changing it."""

import json
import os
import re
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _local_origin(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme != "http" or not url.port or url.hostname not in {"127.0.0.1", "localhost"}
            or url.username or url.password or url.query or url.fragment or url.path not in {"", "/"}):
        raise ValueError("Canvas requires a loopback HTTP origin with an explicit port")
    return f"http://127.0.0.1:{url.port}"


def conversation_status(config: dict) -> dict:
    server = _local_origin(config["server"])
    frontend = _local_origin(config["frontend"])
    identifier = str(UUID(config["conversation_id"]))
    result = {"conversation_id": identifier, "url": f"{frontend}/conversations/{identifier}",
              "available": False, "execution_status": None}
    headers = {"Accept": "application/json"}
    token_ref = config.get("session_key_env")
    if token_ref:
        if not re.fullmatch(r"AUTODEV_CANVAS_[A-Z0-9_]+", token_ref):
            raise ValueError("Canvas key reference must use an AUTODEV_CANVAS_ environment variable")
        token = os.environ.get(token_ref)
        if not token:
            return {**result, "reason": "Canvas session key is unavailable"}
        headers["X-Session-API-Key"] = token
    try:
        request = Request(f"{server}/api/conversations/{identifier}", headers=headers)
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=2) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("Canvas response is too large")
        data = json.loads(raw)
        if str(UUID(data["id"])) != identifier or not isinstance(data["execution_status"], str):
            raise ValueError("Canvas conversation identity or status is invalid")
    except (OSError, URLError, ValueError, KeyError, TypeError, AttributeError):
        return {**result, "reason": "Verified Canvas conversation is unavailable"}
    return {**result, "available": True, "execution_status": data["execution_status"]}
