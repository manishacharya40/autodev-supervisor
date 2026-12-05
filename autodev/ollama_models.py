"""Discover locally stored, tool-capable Ollama models on this machine."""

import json
from pathlib import Path
import re
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .model_failover import MODEL_LINE_RE, ModelInfo, ProviderUnavailable

PROVIDER = "ollama-local"
ORIGIN = "http://127.0.0.1:11434"
CONTEXT_LIMIT = 65536


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _request(path, model=None):
    return _json_request(path, {"model": model} if model is not None else None, timeout=2)


def _json_request(path, body, *, timeout):
    payload = json.dumps(body).encode() if body is not None else None
    request = Request(ORIGIN + path, data=payload, headers={"Content-Type": "application/json"})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
        data = json.loads(response.read(1024 * 1024 + 1))
    if not isinstance(data, dict):
        raise ValueError("Invalid response from the local Ollama service")
    return data


def local_models() -> list[ModelInfo]:
    try:
        entries = _request("/api/tags")["models"]
        if not isinstance(entries, list):
            raise ValueError("Invalid Ollama model catalog")
    except (OSError, KeyError, ValueError) as exc:
        raise ProviderUnavailable("ollama_unavailable") from exc
    models = []
    seen = set()
    for item in entries[:32]:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("model")
        qualified = f"{PROVIDER}/{name}"
        if (not isinstance(name, str) or not MODEL_LINE_RE.fullmatch(qualified) or qualified in seen
                or re.search(r"(?:[-:]|^)cloud(?:[:\-]|$)", name, re.I)
                or item.get("remote_host") or item.get("remote_model")
                or type(item.get("size")) is not int or item["size"] <= 0):
            continue
        try:
            shown = _request("/api/show", name)
        except (OSError, ValueError):
            continue
        if shown.get("remote_host") or shown.get("remote_model"):
            continue
        contents = shown.get("modelfile")
        weights = re.search(r"^FROM[ \t]+(.+)$", contents, re.M) if isinstance(contents, str) else None
        if not weights:
            continue
        blob = Path(weights[1].strip().strip('"'))
        if (not blob.is_absolute() or blob.parent.name != "blobs"
                or not re.fullmatch(r"sha256[-:][0-9a-f]{64}", blob.name) or not blob.is_file()):
            continue
        info = shown.get("model_info")
        capabilities = shown.get("capabilities")
        if not isinstance(info, dict) or not isinstance(capabilities, list) or "tools" not in capabilities:
            continue
        context = max((value for key, value in info.items()
                       if key.endswith(".context_length") and type(value) is int), default=0)
        if context < CONTEXT_LIMIT:
            continue
        seen.add(qualified)
        models.append(ModelInfo.from_payload(qualified, {
            "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}},
            "limit": {"context": context}, "capabilities": {"toolcall": True},
        }, "local"))
    return models


def test_generation(preferred: list[str]) -> str:
    models = {model.qualified_id: model for model in local_models()}
    if not models:
        raise ValueError("No installed Ollama model meets the configured fallback requirements.")
    model = next((models[name] for name in preferred if name in models), next(iter(models.values())))
    response = _json_request("/api/generate", {
        "model": model.name, "prompt": "Reply with OK.", "stream": False,
        "options": {"num_predict": 32},
    }, timeout=45)
    if response.get("done") is not True or not isinstance(response.get("response"), str) or not response["response"].strip():
        raise ValueError("Ollama did not return a completed response.")
    return model.qualified_id


def provider_config(model: str) -> dict:
    return {"npm": "@ai-sdk/openai-compatible", "name": "Local Ollama",
            "options": {"baseURL": ORIGIN + "/v1"},
            "models": {model: {"name": model, "tool_call": True,
                               "limit": {"context": CONTEXT_LIMIT, "output": 4096}}}}
