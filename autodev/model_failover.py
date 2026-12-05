"""Dynamic zero-cost model discovery, health tracking, and failover selection."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Iterable

UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MODEL_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.:-]*$")
SECRET_RE = re.compile(
    r"(?i)(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|password|secret)\s*[:=]\s*[^\s,;]+)"
)
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PERMANENT_FAILURE_KINDS = {"model_deprecated", "model_not_found"}
PROVIDER_FAILURE_KINDS = {"provider_auth", "provider_unavailable", "network"}
FAILURE_KINDS = {
    "model_deprecated",
    "model_not_found",
    "quota",
    "rate_limit",
    "provider_auth",
    "provider_unavailable",
    "network",
    "unresponsive",
}
ERROR_NAMES = {
    "nosuchmodelerror": "model_not_found",
    "modelnotfounderror": "model_not_found",
    "modelnotfound": "model_not_found",
    "deprecatedmodelerror": "model_deprecated",
    "insufficientquotaerror": "quota",
    "quotaexceedederror": "quota",
    "ratelimiterror": "rate_limit",
    "toomanyrequestserror": "rate_limit",
    "authenticationerror": "provider_auth",
    "loadapikeyerror": "provider_auth",
    "ailoadapikeyerror": "provider_auth",
    "unauthorizederror": "provider_auth",
    "provideriniterror": "provider_unavailable",
    "apicallerror": "provider_unavailable",
    "aiapicallerror": "provider_unavailable",
    "overloadederror": "provider_unavailable",
    "serviceunavailableerror": "provider_unavailable",
    "timeouterror": "network",
    "aborterror": "network",
    "fetcherror": "network",
}
TEXT_PATTERNS = (
    ("model_deprecated", re.compile(
        r"(?i)\b(?:model\b[^\n]{0,100}\b(?:deprecated|retired|decommissioned|sunset)|"
        r"(?:deprecated|retired|decommissioned|sunset)\b[^\n]{0,100}\bmodel)\b"
    )),
    ("model_not_found", re.compile(
        r"(?i)(?:\bmodel[ _-]?(?:not[ _-]?found|not[ _-]?available|unavailable|does not exist)\b|"
        r"\bno such model\b|\bunknown model\b|\bmodel[^\n]{0,80}\b404\b|"
        r"\b404\b[^\n]{0,80}\bmodel\b)"
    )),
    ("quota", re.compile(
        r"(?i)(?:\binsufficient[_ ]quota\b|\bquota\b[^\n]{0,80}\b(?:exceed|exhaust|reach|limit)\w*|"
        r"\bout of (?:credits?|quota)\b|\bexceeded your current quota\b|\bpayment required\b|"
        r"\bcredit balance\b|\bbilling\b[^\n]{0,80}\b(?:error|issue|problem)\b|\b402\b)"
    )),
    ("rate_limit", re.compile(
        r"(?i)(?:\brate[ _-]?limit(?:ed|ing)?\b|\btoo many requests\b|\b429\b)"
    )),
    ("provider_auth", re.compile(
        r"(?i)(?:\bunauthorized\b|\binvalid api key\b|\bauthentication failed\b|"
        r"\bmissing api key\b|\b401\b)"
    )),
    ("provider_unavailable", re.compile(
        r"(?i)(?:\bservice unavailable\b|\bbad gateway\b|\bgateway timeout\b|"
        r"\bprovider\b[^\n]{0,80}\b(?:error|unavailable|down|overloaded|failure)\b|"
        r"\bupstream\b[^\n]{0,80}\b(?:error|unavailable|failure)\b|\b503\b|\b502\b)"
    )),
    ("network", re.compile(
        r"(?i)(?:\bECONNRESET\b|\bETIMEDOUT\b|\bECONNREFUSED\b|\bENOTFOUND\b|"
        r"\bsocket hang up\b|\bnetwork error\b|\brequest timed out\b|\bfetch failed\b)"
    )),
)
COST_KEYS = {
    "input",
    "output",
    "cache",
    "cache_read",
    "cache_write",
    "tiers",
    "context_over_200k",
    "context_over_400k",
    "context_over_1m",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FORMAT)


def moment(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, UTC_FORMAT).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def iso_at(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(UTC_FORMAT)


def redact_secrets(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


def safe_message(value: Any, limit: int = 800) -> str:
    text = " ".join(str(value or "").split())
    return redact_secrets(text)[:limit]


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
        for attempt in range(10):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 9:
                    raise
                time.sleep(0.05)
    finally:
        temp.unlink(missing_ok=True)


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(redact_secrets(line) + "\n")
        stream.flush()


@dataclass(frozen=True)
class ModelInfo:
    provider_id: str
    model_id: str
    qualified_id: str
    name: str
    status: str | None
    cost: dict[str, Any]
    limit: dict[str, Any]
    capabilities: dict[str, Any]
    release_date: str | None
    source: str
    valid: bool = True
    validation_error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def context_limit(self) -> int:
        value = self.limit.get("context")
        return value if type(value) is int else 0

    @property
    def toolcall(self) -> bool:
        value = self.capabilities.get("toolcall")
        if value is None:
            value = self.capabilities.get("tool_call")
        return value is True

    @classmethod
    def from_payload(cls, identifier: str, payload: dict[str, Any], source: str) -> "ModelInfo":
        provider, model = identifier.split("/", 1)
        provider_id = str(payload.get("providerID") or payload.get("provider") or provider)
        model_id = str(payload.get("id") or model)
        valid = provider_id == provider and model_id == model
        validation_error = None
        if not valid:
            validation_error = "identifier does not match providerID/id metadata"
        cost = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}
        limit = payload.get("limit") if isinstance(payload.get("limit"), dict) else {}
        capabilities = payload.get("capabilities")
        if not isinstance(capabilities, dict):
            capabilities = {}
            for key in ("tool_call", "temperature", "reasoning", "attachment", "structured_output"):
                if key in payload:
                    capabilities[key] = payload[key]
            if "tool_call" in capabilities:
                capabilities["toolcall"] = capabilities["tool_call"]
        if "tool_call" in payload and "toolcall" not in capabilities:
            capabilities["toolcall"] = payload["tool_call"]
        return cls(
            provider_id=provider,
            model_id=model,
            qualified_id=identifier,
            name=str(payload.get("name") or model),
            status=payload.get("status"),
            cost=cost,
            limit=limit,
            capabilities=capabilities,
            release_date=payload.get("release_date"),
            source=source,
            valid=valid,
            validation_error=validation_error,
            raw=payload,
        )


@dataclass
class DiscoveryResult:
    models: list[ModelInfo]
    source: str
    command: list[str]
    refreshed: bool
    refresh_error: str | None
    attempted_refresh: bool
    discovered_at: str
    stderr_excerpt: str = ""


class ModelDiscoveryError(RuntimeError):
    def __init__(self, message: str, attempts: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.attempts = list(attempts)


class ProviderUnavailable(RuntimeError):
    def __init__(self, reason: str, *, retry_at: float | None = None,
                 models_considered: Iterable[str] = (), details: Any = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at
        self.models_considered = list(models_considered)
        self.details = details


@dataclass(frozen=True)
class ModelFailure:
    kind: str
    message: str
    status_code: int | None = None
    source: str = "unknown"
    raw: str = ""


def parse_models_verbose(text: str) -> list[ModelInfo]:
    models: list[ModelInfo] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        identifier = lines[index].strip()
        if not MODEL_LINE_RE.match(identifier):
            index += 1
            continue
        start = index + 1
        while start < len(lines) and not lines[start].strip():
            start += 1
        if start >= len(lines) or not lines[start].lstrip().startswith("{"):
            index += 1
            continue
        remainder = "\n".join(lines[start:])
        try:
            payload, end = json.JSONDecoder().raw_decode(remainder.lstrip())
        except json.JSONDecodeError:
            index += 1
            continue
        if isinstance(payload, dict):
            consumed = remainder.lstrip()[:end]
            models.append(ModelInfo.from_payload(identifier, payload, "verbose"))
            index = start + consumed.count("\n") + 1
        else:
            index = start + 1
    return models


def parse_models_plain(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if MODEL_LINE_RE.match(line.strip())]


def _cache_path(config: dict[str, Any]) -> Path:
    configured = config.get("model_cache_path")
    if configured:
        return Path(str(configured)).expanduser()
    return Path.home() / ".cache" / "opencode" / "models.json"


def _cache_is_fresh(config: dict[str, Any]) -> bool:
    max_age = int(config.get("model_cache_max_age_seconds", 3600))
    if max_age <= 0:
        return False
    try:
        age = time.time() - _cache_path(config).stat().st_mtime
    except OSError:
        return False
    return age <= max_age


def _models_from_cache(config: dict[str, Any], identifiers: Iterable[str]) -> list[ModelInfo]:
    if not config.get("model_allow_cache_metadata", False):
        return []
    if not _cache_is_fresh(config):
        return []
    cache = read_json(_cache_path(config), {})
    if not isinstance(cache, dict):
        return []
    models: list[ModelInfo] = []
    for identifier in identifiers:
        provider, model = identifier.split("/", 1)
        provider_entry = cache.get(provider)
        if not isinstance(provider_entry, dict):
            continue
        payload = provider_entry.get("models", {}).get(model) if isinstance(
            provider_entry.get("models"), dict
        ) else None
        if not isinstance(payload, dict):
            continue
        enriched = dict(payload)
        enriched["providerID"] = provider
        enriched["id"] = model
        models.append(ModelInfo.from_payload(identifier, enriched, "cache"))
    return models


def _run_command(command: list[str], timeout: int,
                 environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ if environment is None else environment, NO_COLOR="1", FORCE_COLOR="0", TERM="dumb")
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        env=env,
    )


def discover_models(config: dict[str, Any], *, refresh: bool = False) -> DiscoveryResult:
    executable = str(config["opencode_executable"])
    timeout = int(config.get("model_discovery_timeout_seconds", 60))
    errors: list[str] = []
    refresh_error: str | None = None
    attempted_refresh = refresh
    commands: list[tuple[list[str], bool]] = []
    if refresh:
        commands.append(([executable, "models", "--verbose", "--refresh"], True))
    commands.append(([executable, "models", "--verbose"], False))
    commands.append(([executable, "models"], False))
    for command, is_refresh in commands:
        try:
            completed = _run_command(command, timeout, config.get("opencode_environment"))
        except (OSError, subprocess.TimeoutExpired) as exc:
            message = f"{' '.join(command)}: {type(exc).__name__}: {safe_message(exc)}"
            errors.append(message)
            if is_refresh:
                refresh_error = message
            continue
        stderr_excerpt = safe_message(completed.stderr, 1200)
        if completed.returncode != 0:
            message = f"{' '.join(command)} exited {completed.returncode}: {stderr_excerpt}"
            errors.append(message)
            if is_refresh:
                refresh_error = message
            continue
        verbose_models = parse_models_verbose(completed.stdout)
        if verbose_models:
            return DiscoveryResult(
                models=verbose_models,
                source="verbose",
                command=command,
                refreshed=is_refresh,
                refresh_error=refresh_error,
                attempted_refresh=attempted_refresh,
                discovered_at=utc_now(),
                stderr_excerpt=stderr_excerpt,
            )
        identifiers = parse_models_plain(completed.stdout)
        if identifiers:
            if not config.get("model_allow_cache_metadata", False):
                errors.append("cache-backed model metadata is disabled by default")
            elif not _cache_is_fresh(config):
                errors.append("cached model metadata is stale")
            else:
                cached = _models_from_cache(config, identifiers)
                if cached:
                    return DiscoveryResult(
                        models=cached,
                        source="cache-fallback",
                        command=command,
                        refreshed=is_refresh,
                        refresh_error=refresh_error,
                        attempted_refresh=attempted_refresh,
                        discovered_at=utc_now(),
                        stderr_excerpt=stderr_excerpt,
                    )
                errors.append(f"{' '.join(command)} returned no usable cached metadata")
        else:
            errors.append(f"{' '.join(command)} returned no models")
    raise ModelDiscoveryError("no usable free-model discovery result", errors)


def _zero_number(value: Any) -> bool:
    return type(value) in (int, float) and value == 0


def _all_zero(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(value) and all(_all_zero(item) for item in value.values())
    if isinstance(value, list):
        return bool(value) and all(_all_zero(item) for item in value)
    return _zero_number(value)


def cost_validation_reason(cost: Any) -> str | None:
    if not isinstance(cost, dict):
        return "model cost is missing or malformed"
    for key in ("input", "output"):
        if key not in cost:
            return f"model cost is missing {key} pricing"
        if not _zero_number(cost[key]):
            return "model cost is not fully zero or is unknown"
    nested = cost.get("cache")
    flat_read = cost.get("cache_read")
    flat_write = cost.get("cache_write")
    if nested is not None:
        if not isinstance(nested, dict):
            return "model cache pricing is malformed"
        if flat_read is not None or flat_write is not None:
            return "model cache pricing is ambiguous"
        if "read" not in nested or "write" not in nested:
            return "model cost is missing cache pricing"
        if not _zero_number(nested["read"]) or not _zero_number(nested["write"]):
            return "model cost is not fully zero or is unknown"
    else:
        if flat_read is None or flat_write is None:
            return "model cost is missing cache pricing"
        if not _zero_number(flat_read) or not _zero_number(flat_write):
            return "model cost is not fully zero or is unknown"
    handled = {"input", "output", "cache", "cache_read", "cache_write"}
    for key, value in cost.items():
        if key not in handled and not _all_zero(value):
            return "model cost is not fully zero or is unknown"
    return None


def _cost_is_free(cost: dict[str, Any]) -> bool:
    return cost_validation_reason(cost) is None


def model_rejection_reason(model: ModelInfo, config: dict[str, Any]) -> str | None:
    if not model.valid:
        return model.validation_error or "malformed model metadata"
    if model.source == "cache" and not config.get("model_allow_cache_metadata", False):
        return "cached model metadata is disabled by default"
    if model.source == "cache" and not _cache_is_fresh(config):
        return "cached model metadata is stale"
    allow_providers = {str(item) for item in config.get("model_provider_allowlist", ["opencode"])}
    if model.provider_id not in allow_providers:
        return f"provider {model.provider_id} is not allowlisted"
    allow_models = {str(item) for item in config.get("model_allowlist", [])}
    if allow_models and model.qualified_id not in allow_models:
        return "model is not allowlisted"
    deny_models = {str(item) for item in config.get("model_denylist", [])}
    if model.qualified_id in deny_models:
        return "model is denylisted"
    if model.status not in (None, "", "active"):
        return f"model status is {model.status}"
    cost_reason = cost_validation_reason(model.cost)
    if cost_reason is not None:
        return cost_reason
    minimum = int(config.get("model_min_context", 100000))
    if model.context_limit < minimum:
        return f"context limit {model.context_limit} is below {minimum}"
    if config.get("model_require_toolcall", True) and not model.toolcall:
        return "model does not advertise tool calling"
    return None


def eligible_models(models: Iterable[ModelInfo], config: dict[str, Any]) -> tuple[
    list[ModelInfo], list[dict[str, str]]
]:
    eligible: list[ModelInfo] = []
    rejected: list[dict[str, str]] = []
    for model in models:
        reason = model_rejection_reason(model, config)
        if reason:
            rejected.append({"model": model.qualified_id, "reason": reason})
        else:
            eligible.append(model)
    return eligible, rejected


def _health_record(health: dict[str, Any], qualified_id: str) -> dict[str, Any]:
    record = health.setdefault("models", {}).setdefault(qualified_id, {})
    return record


def _provider_record(health: dict[str, Any], provider_id: str) -> dict[str, Any]:
    record = health.setdefault("providers", {}).setdefault(provider_id, {})
    return record


def _cooldown_until(record: dict[str, Any]) -> float:
    return moment(record.get("cooldown_until")) or 0.0


def _success_rate(record: dict[str, Any]) -> float:
    successes = int(record.get("total_successes", 0) or 0)
    failures = int(record.get("total_failures", 0) or 0)
    return successes / max(1, successes + failures)


def select_model(
    models: Iterable[ModelInfo],
    config: dict[str, Any],
    health: dict[str, Any],
    *,
    tried: Iterable[str] = (),
    now: float | None = None,
) -> tuple[ModelInfo, str]:
    now = time.time() if now is None else now
    eligible, rejected = eligible_models(models, config)
    if not eligible:
        raise ProviderUnavailable(
            "no_eligible_free_models", retry_at=None,
            models_considered=[item.qualified_id for item in models],
            details={"rejected": rejected},
        )
    tried_set = {str(item) for item in tried}
    available: list[ModelInfo] = []
    future: list[float] = []
    cooling: list[dict[str, Any]] = []
    for model in eligible:
        model_record = health.get("models", {}).get(model.qualified_id, {})
        provider_record = health.get("providers", {}).get(model.provider_id, {})
        model_ready = _cooldown_until(model_record)
        provider_ready = _cooldown_until(provider_record)
        ready = max(model_ready, provider_ready)
        if ready > now:
            future.append(ready)
            cooling.append({
                "model": model.qualified_id,
                "until": iso_at(ready),
                "reason": model_record.get("cooldown_reason")
                or provider_record.get("cooldown_reason") or "cooldown",
            })
            continue
        record = model_record if isinstance(model_record, dict) else {}
        if record.get("available") is False and record.get("last_status") not in (None, "active"):
            continue
        available.append(model)
    if not available:
        raise ProviderUnavailable(
            "all_free_models_cooling",
            retry_at=min(future) if future else now + int(config.get("model_retry_base_seconds", 30)),
            models_considered=[item.qualified_id for item in eligible],
            details={"cooling": cooling, "rejected": rejected},
        )
    fresh = [model for model in available if model.qualified_id not in tried_set]
    if not fresh and config.get("model_require_untried"):
        next_probe = now + int(config.get("model_retry_base_seconds", 30))
        raise ProviderUnavailable(
            "all_ready_free_models_tried", retry_at=min([next_probe, *future]),
            models_considered=[item.qualified_id for item in eligible],
            details={"cooling": cooling, "rejected": rejected},
        )
    pool = fresh or available
    preferred = [str(item) for item in config.get("model_preferred", [])]
    preferred_index = {item: index for index, item in enumerate(preferred)}

    def sort_key(model: ModelInfo) -> tuple[Any, ...]:
        record = health.get("models", {}).get(model.qualified_id, {})
        record = record if isinstance(record, dict) else {}
        if model.qualified_id in preferred_index:
            preference = preferred_index[model.qualified_id]
        else:
            preference = len(preferred) + 1
        return (
            preference,
            int(record.get("consecutive_failures", 0) or 0),
            -_success_rate(record),
            -model.context_limit,
            model.qualified_id,
        )

    pool.sort(key=sort_key)
    chosen = pool[0]
    reason = "preferred" if chosen.qualified_id in preferred_index else (
        "retry_after_cooldown" if not fresh else "dynamic_free_model"
    )
    return chosen, reason


class ModelHealthStore:
    def __init__(self, path: Path, lock_path: Path | None = None) -> None:
        self.path = Path(path)
        self.lock_path = Path(lock_path) if lock_path else self.path.with_suffix(".lock")

    def _default(self) -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": utc_now(),
            "models": {},
            "providers": {},
            "discovery": {
                "last_attempt_at": None,
                "last_success_at": None,
                "last_refresh_at": None,
                "last_refresh_attempt_at": None,
                "refresh_retry_at": None,
                "last_error": None,
                "available": [],
                "eligible": [],
                "ineligible": [],
            },
            "provider_wait": {
                "active": False,
                "reason": None,
                "since": None,
                "next_probe_at": None,
                "consecutive_waits": 0,
                "models_considered": [],
            },
        }

    def _load_unlocked(self) -> dict[str, Any]:
        value = read_json(self.path, None)
        if not isinstance(value, dict):
            return self._default()
        if value.get("version") != 1:
            return self._default()
        for key, default in self._default().items():
            value.setdefault(key, default)
        if not isinstance(value.get("models"), dict):
            value["models"] = {}
        if not isinstance(value.get("providers"), dict):
            value["providers"] = {}
        return value

    @contextmanager
    def _lock(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                for _ in range(200):
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.01)
                else:
                    raise RuntimeError(f"model health lock is busy: {self.lock_path}")
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def edit(self):
        with self._lock():
            document = self._load_unlocked()
            try:
                yield document
            finally:
                document["updated_at"] = utc_now()
                atomic_write_json(self.path, document)

    def load(self) -> dict[str, Any]:
        with self._lock():
            return self._load_unlocked()

    def note_discovery(self, discovery: DiscoveryResult, eligible: list[ModelInfo],
                       rejected: list[dict[str, str]], config: dict[str, Any],
                       *, refresh_error: str | None = None,
                       now_epoch: float | None = None) -> dict[str, Any]:
        now_epoch = time.time() if now_epoch is None else now_epoch
        now = iso_at(now_epoch)
        with self.edit() as document:
            discovery_doc = document.setdefault("discovery", {})
            discovery_doc["last_attempt_at"] = now
            discovery_doc["last_success_at"] = now
            discovery_doc["last_error"] = refresh_error
            discovery_doc["available"] = [item.qualified_id for item in discovery.models]
            discovery_doc["eligible"] = [item.qualified_id for item in eligible]
            discovery_doc["ineligible"] = rejected
            if discovery.refreshed:
                discovery_doc["last_refresh_at"] = now
                discovery_doc["refresh_retry_at"] = None
            elif discovery.attempted_refresh and refresh_error:
                retry_seconds = int(config.get("model_refresh_failure_seconds", 300))
                discovery_doc["refresh_retry_at"] = iso_at(now_epoch + retry_seconds)
            seen = {item.qualified_id for item in discovery.models}
            for model in discovery.models:
                record = _health_record(document, model.qualified_id)
                record.update({
                    "provider_id": model.provider_id,
                    "model_id": model.model_id,
                    "name": model.name,
                    "last_seen_at": now,
                    "last_status": model.status,
                    "available": model.status in (None, "", "active") and model.valid,
                    "context": model.context_limit,
                    "cost": model.cost,
                    "source": model.source,
                })
                record.setdefault("first_seen_at", now)
                if record["available"]:
                    record["unavailable_at"] = None
                    record["unavailable_reason"] = None
            for qualified_id, record in document.get("models", {}).items():
                if qualified_id not in seen:
                    record["available"] = False
                    record["unavailable_at"] = now
                    record["unavailable_reason"] = "not listed by opencode models"
            return document

    def record_success(self, model: ModelInfo | str, *, now_epoch: float | None = None) -> None:
        qualified_id = model.qualified_id if isinstance(model, ModelInfo) else str(model)
        now_epoch = time.time() if now_epoch is None else now_epoch
        now = iso_at(now_epoch)
        with self.edit() as document:
            record = _health_record(document, qualified_id)
            record["total_successes"] = int(record.get("total_successes", 0) or 0) + 1
            record["consecutive_failures"] = 0
            record["last_success_at"] = now
            record["last_error_kind"] = None
            record["last_error"] = None
            record["cooldown_until"] = None
            record["cooldown_reason"] = None
            record["available"] = True
            provider = qualified_id.split("/", 1)[0]
            provider_record = _provider_record(document, provider)
            provider_record["consecutive_failures"] = 0
            provider_record["cooldown_until"] = None
            provider_record["last_error"] = None
            provider_record["last_success_at"] = now
            wait = document.get("provider_wait", {})
            wait.update({
                "active": False,
                "reason": None,
                "since": None,
                "next_probe_at": None,
                "consecutive_waits": 0,
                "models_considered": [],
            })

    def record_failure(
        self,
        model: ModelInfo | str,
        failure: ModelFailure,
        config: dict[str, Any],
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        qualified_id = model.qualified_id if isinstance(model, ModelInfo) else str(model)
        now_epoch = time.time() if now_epoch is None else now_epoch
        now = iso_at(now_epoch)
        base = int(config.get("model_retry_base_seconds", 30))
        maximum = int(config.get("model_retry_max_seconds", 900))
        if failure.kind == "opencode_free_usage_limit":
            base = max(base, 300)
        if failure.kind == "worker_timeout":
            base = max(base, 300)
            maximum = max(maximum, base)
        if failure.kind in {"quota", "opencode_free_usage_limit"}:
            maximum = max(maximum, int(config.get("model_quota_cooldown_max_seconds", 3600)))
        elif failure.kind == "provider_unavailable" or failure.kind == "network":
            maximum = max(maximum, int(config.get("model_provider_cooldown_max_seconds", 1800)))
        with self.edit() as document:
            record = _health_record(document, qualified_id)
            failures = int(record.get("consecutive_failures", 0) or 0) + 1
            record["consecutive_failures"] = failures
            record["total_failures"] = int(record.get("total_failures", 0) or 0) + 1
            record["last_failure_at"] = now
            record["last_error_kind"] = failure.kind
            record["last_error"] = safe_message(failure.message)
            if failure.kind in PERMANENT_FAILURE_KINDS:
                record["deprecated_at"] = now
                record["available"] = False
            cooldown = min(maximum, base * 2 ** min(failures - 1, 10))
            record["cooldown_seconds"] = cooldown
            record["cooldown_until"] = iso_at(now_epoch + cooldown)
            record["cooldown_reason"] = failure.kind
            provider = qualified_id.split("/", 1)[0]
            if failure.kind in PROVIDER_FAILURE_KINDS:
                provider_record = _provider_record(document, provider)
                provider_failures = int(provider_record.get("consecutive_failures", 0) or 0) + 1
                provider_record["consecutive_failures"] = provider_failures
                provider_record["last_failure_at"] = now
                provider_record["last_error_kind"] = failure.kind
                provider_record["last_error"] = safe_message(failure.message)
                provider_cooldown = min(maximum, base * 2 ** min(provider_failures - 1, 10))
                provider_record["cooldown_seconds"] = provider_cooldown
                provider_record["cooldown_until"] = iso_at(now_epoch + provider_cooldown)
                provider_record["cooldown_reason"] = failure.kind
            return record

    def set_provider_wait(
        self,
        reason: str,
        config: dict[str, Any],
        *,
        retry_at: float | None = None,
        models_considered: Iterable[str] = (),
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        now_epoch = time.time() if now_epoch is None else now_epoch
        base = int(config.get("model_wait_base_seconds", 60))
        maximum = int(config.get("model_wait_max_seconds", 1800))
        with self.edit() as document:
            wait = document.setdefault("provider_wait", {})
            waits = int(wait.get("consecutive_waits", 0) or 0) + 1
            backoff = min(maximum, base * 2 ** min(waits - 1, 10))
            if retry_at is not None:
                probe = min(max(now_epoch + 5, retry_at), now_epoch + maximum)
            else:
                probe = now_epoch + backoff
            wait.update({
                "active": True,
                "reason": reason,
                "since": wait.get("since") or iso_at(now_epoch),
                "next_probe_at": iso_at(probe),
                "consecutive_waits": waits,
                "models_considered": list(models_considered),
            })
            return wait

    def provider_wait_remaining(self, now_epoch: float | None = None) -> float:
        now_epoch = time.time() if now_epoch is None else now_epoch
        document = self.load()
        wait = document.get("provider_wait", {})
        if not isinstance(wait, dict) or not wait.get("active"):
            return 0.0
        probe = moment(wait.get("next_probe_at"))
        return max(0.0, (probe or 0.0) - now_epoch)


def refresh_due(health: dict[str, Any], config: dict[str, Any],
                now_epoch: float | None = None) -> bool:
    if not config.get("model_discovery_refresh", True):
        return False
    now_epoch = time.time() if now_epoch is None else now_epoch
    discovery = health.get("discovery", {})
    if not isinstance(discovery, dict):
        return True
    retry_at = moment(discovery.get("refresh_retry_at"))
    if retry_at and now_epoch < retry_at:
        return False
    last = moment(discovery.get("last_refresh_at"))
    interval = int(config.get("model_refresh_seconds", 3600))
    return last is None or now_epoch - last >= interval


def checkpoint_path(checkpoints_dir: Path, task_id: str) -> Path:
    return Path(checkpoints_dir) / f"{task_id}.json"


def load_checkpoint(checkpoints_dir: Path, task_id: str) -> dict[str, Any]:
    value = read_json(checkpoint_path(checkpoints_dir, task_id), {})
    if not isinstance(value, dict):
        value = {}
    value.setdefault("version", 1)
    value.setdefault("task_id", task_id)
    value.setdefault("models_tried", [])
    value.setdefault("created_at", utc_now())
    return value


def save_checkpoint(checkpoints_dir: Path, checkpoint: dict[str, Any]) -> None:
    checkpoint["version"] = 1
    checkpoint["updated_at"] = utc_now()
    atomic_write_json(checkpoint_path(checkpoints_dir, str(checkpoint["task_id"])), checkpoint)


def resume_context(checkpoint: dict[str, Any]) -> str | None:
    tried = checkpoint.get("models_tried")
    if not isinstance(tried, list) or not tried:
        return None
    lines = []
    for item in tried[-8:]:
        if isinstance(item, dict):
            lines.append(
                f"- {item.get('model', 'unknown')}: {item.get('outcome', 'unknown')}"
                + (f" ({item.get('error_kind')})" if item.get("error_kind") else "")
            )
    if not lines:
        return None
    return (
        "A previous model failed before this run. Preserve the existing worktree changes and "
        "the task output directory, inspect them before acting, and do not repeat completed "
        "verification unless necessary.\nPrevious model attempts:\n" + "\n".join(lines)
    )


def _status_code(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _failure_from_fields(name: Any, message: Any, status_code: Any, source: str,
                         raw: str = "") -> ModelFailure | None:
    text = f"{name or ''} {message or ''}".strip()
    lowered = re.sub(r"[^a-z0-9]", "", str(name or "").lower())
    code = _status_code(status_code)
    kind = ERROR_NAMES.get(lowered)
    text_kind, _ = classify_text(text, source, raw) if text else (None, "")
    if text_kind in {"model_deprecated", "model_not_found", "quota", "rate_limit",
                     "provider_auth"}:
        kind = text_kind
    if code is not None and kind in {None, "provider_unavailable"}:
        if code == 401:
            kind = "provider_auth"
        elif code == 402:
            kind = "quota"
        elif code == 404:
            kind = "model_not_found"
        elif code == 429:
            kind = "rate_limit"
        elif code in {502, 503, 504}:
            kind = "provider_unavailable"
    if kind is None and text_kind:
        kind = text_kind
    if kind is None:
        return None
    return ModelFailure(kind, safe_message(message or text), code, source, safe_message(raw, 1600))


def classify_text(text: str, source: str = "unknown", raw: str = "") -> tuple[str | None, str]:
    cleaned = ANSI_RE.sub("", text)
    for kind, pattern in TEXT_PATTERNS:
        if pattern.search(cleaned):
            return kind, safe_message(cleaned)
    return None, ""


def _json_error_fields(value: Any) -> tuple[Any, Any, Any] | None:
    if not isinstance(value, dict):
        return None
    type_name = str(value.get("type") or value.get("event") or "")
    error_value = value.get("error")
    name = value.get("name")
    message = value.get("message")
    status = value.get("statusCode") or value.get("status_code")
    if isinstance(error_value, dict):
        name = error_value.get("name") or name
        message = error_value.get("message") or message
        status = error_value.get("statusCode") or error_value.get("status_code") or status
    elif isinstance(error_value, str) and not message:
        message = error_value
    if not name and isinstance(value.get("cause"), dict):
        name = value["cause"].get("name")
        message = value["cause"].get("message") or message
        status = value["cause"].get("statusCode") or status
    looks_error = "error" in type_name.lower() or bool(error_value) or bool(name)
    if not looks_error:
        return None
    if not message and isinstance(value.get("responseBody"), str):
        message = value["responseBody"]
    return name, message, status


class ProviderErrorScanner:
    def __init__(self) -> None:
        self.buffers: dict[str, str] = {"stdout": "", "stderr": ""}
        self.tail: dict[str, str] = {"stdout": "", "stderr": ""}
        self.failure: ModelFailure | None = None

    def feed(self, stream: str, chunk: bytes) -> ModelFailure | None:
        if self.failure is not None:
            return self.failure
        try:
            text = chunk.decode("utf-8", "replace")
        except AttributeError:
            text = str(chunk)
        buffer = self.buffers.get(stream, "") + text
        lines = buffer.splitlines(keepends=True)
        if lines and not lines[-1].endswith(("\n", "\r")):
            buffer = lines.pop()
        else:
            buffer = ""
        if len(buffer) > 131072:
            buffer = buffer[-65536:]
        self.buffers[stream] = buffer
        self.tail[stream] = (self.tail.get(stream, "") + text)[-65536:]
        for line in lines:
            failure = self._classify_line(stream, line)
            if failure is not None:
                self.failure = failure
                return failure
        if buffer:
            failure = self._classify_line(stream, buffer)
            if failure is not None:
                self.failure = failure
                return failure
        return None

    def finish(self) -> ModelFailure | None:
        if self.failure is not None:
            return self.failure
        for stream in ("stdout", "stderr"):
            if self.buffers.get(stream):
                failure = self._classify_line(stream, self.buffers[stream])
                self.buffers[stream] = ""
                if failure is not None:
                    self.failure = failure
                    return failure
        for stream in ("stdout", "stderr"):
            failure = self._classify_text_tail(stream)
            if failure is not None:
                self.failure = failure
                return failure
        return None

    def _classify_line(self, stream: str, line: str) -> ModelFailure | None:
        cleaned = ANSI_RE.sub("", line).strip()
        if not cleaned:
            return None
        if cleaned.startswith("{"):
            try:
                payload = json.loads(cleaned)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                fields = _json_error_fields(payload)
                if fields:
                    name, message, status = fields
                    failure = _failure_from_fields(name, message, status, stream, cleaned)
                    if failure:
                        return failure
        errorish = (
            stream == "stderr"
            or cleaned.lower().startswith(("error", "fatal"))
            or "apicallerror" in cleaned.lower()
            or "provideriniterror" in cleaned.lower()
        )
        if errorish:
            kind, message = classify_text(cleaned, stream, cleaned)
            if kind:
                return ModelFailure(kind, message, None, stream, safe_message(cleaned, 1600))
        return None

    def _classify_text_tail(self, stream: str) -> ModelFailure | None:
        text = self.tail.get(stream, "")
        if not text:
            return None
        if stream == "stdout":
            lowered = text.lower()
            markers = (
                "apicallerror",
                "provideriniterror",
                "modelnotfound",
                "insufficient quota",
                "\"type\":\"error\"",
                "\"type\": \"error\"",
            )
            if not any(marker in lowered for marker in markers):
                return None
        kind, message = classify_text(text, stream, text)
        if kind:
            return ModelFailure(kind, message, None, stream, safe_message(text, 1600))
        return None


def child_activity(pid: int) -> tuple[int | None, float | None]:
    if type(pid) is not int or pid <= 0:
        return None, None
    try:
        import psutil
        process = psutil.Process(pid)
        children = process.children(recursive=True)
        total = 0.0
        for child in children:
            try:
                times = child.cpu_times()
                total += float(times.user) + float(times.system)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return len(children), total
    except Exception:
        pass
    if os.name == "nt":
        return _windows_child_count(pid), None
    try:
        completed = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,times="], capture_output=True, text=True, timeout=3
        )
        if completed.returncode != 0:
            return None, None
        children: dict[int, list[tuple[int, float]]] = {}
        for line in completed.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            try:
                cpu = float(parts[2])
            except ValueError:
                cpu = 0.0
            children.setdefault(int(parts[1]), []).append((int(parts[0]), cpu))
        count = 0
        total = 0.0
        pending = [pid]
        while pending:
            parent = pending.pop()
            for child, cpu in children.get(parent, []):
                count += 1
                total += cpu
                pending.append(child)
        return count, total
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None, None


def count_child_processes(pid: int) -> int | None:
    count, _ = child_activity(pid)
    return count


def _windows_child_count(pid: int) -> int | None:
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    MAX_PATH = 260

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * MAX_PATH),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
    kernel.Process32FirstW.restype = wintypes.BOOL
    kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
    kernel.Process32NextW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return None
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    children: dict[int, list[int]] = {}
    try:
        present = bool(kernel.Process32FirstW(snapshot, ctypes.byref(entry)))
        while present:
            children.setdefault(int(entry.th32ParentProcessID), []).append(
                int(entry.th32ProcessID)
            )
            present = bool(kernel.Process32NextW(snapshot, ctypes.byref(entry)))
    finally:
        kernel.CloseHandle(snapshot)
    count = 0
    pending = [pid]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, []):
            count += 1
            pending.append(child)
    return count


def bridge_model_summary(paths: dict[str, Path], config: dict[str, Any]) -> dict[str, Any]:
    enabled = bool(config.get("model_failover_enabled", True))
    path = paths.get("model_health")
    document = read_json(path, {}) if path else {}
    if not isinstance(document, dict):
        document = {}
    discovery = document.get("discovery", {}) if isinstance(document.get("discovery"), dict) else {}
    wait = document.get("provider_wait", {}) if isinstance(document.get("provider_wait"), dict) else {}
    models = document.get("models", {}) if isinstance(document.get("models"), dict) else {}
    cooling = []
    now = time.time()
    for qualified_id, record in models.items():
        if not isinstance(record, dict):
            continue
        until = moment(record.get("cooldown_until"))
        if until and until > now:
            cooling.append({
                "model": qualified_id,
                "until": record.get("cooldown_until"),
                "reason": record.get("cooldown_reason"),
                "failures": record.get("consecutive_failures", 0),
            })
    return {
        "enabled": enabled,
        "source": "model_health.json",
        "last_discovery_at": discovery.get("last_success_at"),
        "last_refresh_at": discovery.get("last_refresh_at"),
        "last_discovery_error": discovery.get("last_error"),
        "available_models": discovery.get("available", []) if isinstance(discovery.get("available"), list) else [],
        "eligible_models": discovery.get("eligible", []) if isinstance(discovery.get("eligible"), list) else [],
        "ineligible_models": discovery.get("ineligible", []) if isinstance(discovery.get("ineligible"), list) else [],
        "cooling_models": cooling,
        "provider_wait": {
            "active": bool(wait.get("active")),
            "reason": wait.get("reason"),
            "next_probe_at": wait.get("next_probe_at"),
            "consecutive_waits": wait.get("consecutive_waits", 0),
        },
    }
