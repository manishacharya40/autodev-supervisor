"""Select verified free OpenCode models and share quota holds by account."""

import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Iterable

from . import model_failover as upstream
from . import ollama_models as ollama
from .routing import TASK

PROFILE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
FREE_LIMIT_MESSAGE = "OpenCode reported that its free usage limit was reached"


def model_preferences_file(root: Path, project: str) -> Path:
    if not TASK.fullmatch(project):
        raise ValueError("Invalid project model preferences")
    return root / "model-preferences" / f"{project}.json"


def model_preferences(root: Path, project: str) -> dict:
    try:
        return json.loads(model_preferences_file(root, project).read_bytes())
    except FileNotFoundError:
        return {"ollama_fallback": False, "rankings": {}}


def validate_ranking(value, provider: str) -> list[str]:
    if (not isinstance(value, list) or len(value) > 24
            or any(not isinstance(model, str) or len(model) > 180
                   or not upstream.MODEL_LINE_RE.fullmatch(model)
                   or model.split("/", 1)[0] not in {provider, ollama.PROVIDER} for model in value)
            or len(value) != len(set(value))):
        raise ValueError("Rank up to 24 distinct models from the configured provider or local Ollama.")
    return value


class OpenCodeModels:
    """One model pool per configured provider and credential profile.

    Profiles are aliases for local credential bindings. Projects using the
    same account must use the same alias. This adapter never reads credentials.
    """

    def __init__(self, state_dir: Path, provider: str, credential_profile: str,
                 settings: dict[str, Any]) -> None:
        if (provider == ollama.PROVIDER or not PROFILE_ID.fullmatch(provider)
                or not PROFILE_ID.fullmatch(credential_profile)):
            raise ValueError("Provider and credential profile must be local identifiers")
        key = hashlib.sha256(f"{provider}\0{credential_profile}".encode()).hexdigest()
        self.provider = provider
        self.profile = credential_profile
        self.health = upstream.ModelHealthStore(Path(state_dir) / f"{key}.json")
        self.local_health = upstream.ModelHealthStore(Path(state_dir) / "ollama-local.json")
        self.settings = {**settings, "model_allow_cache_metadata": False,
                         "model_provider_allowlist": [provider], "model_require_untried": True}
        self._discovery: upstream.DiscoveryResult | None = None
        self._catalog_verified_at = 0.0

    def select(self, *, tried: Iterable[str] = ()) -> tuple[upstream.ModelInfo, str]:
        tried = set(tried)
        if self.settings.get("ollama_fallback") is not True:
            return self._select_hosted(tried)
        hosted = None
        hosted_error = None
        try:
            hosted = self._select_hosted(tried)
        except (upstream.ProviderUnavailable, upstream.ModelDiscoveryError) as exc:
            hosted_error = exc
        preferred = self.settings.get("model_preferred", [])
        priorities = {name: index for index, name in enumerate(preferred)}
        hosted_priority = priorities.get(hosted[0].qualified_id, len(preferred)) if hosted else len(preferred)
        if hosted and not any(name.startswith(ollama.PROVIDER + "/") and rank < hosted_priority
                              for name, rank in priorities.items()):
            return hosted
        try:
            local, _ = upstream.select_model(ollama.local_models(), self._local_settings(),
                                            self.local_health.load(), tried=tried)
        except upstream.ProviderUnavailable as local_error:
            if hosted:
                return hosted
            retry_at = [failure.retry_at if isinstance(failure, upstream.ProviderUnavailable)
                        and failure.retry_at is not None else time.time() + 60
                        for failure in (hosted_error, local_error)]
            raise upstream.ProviderUnavailable("all_hosted_and_local_models_unavailable",
                                               retry_at=min(retry_at)) from local_error
        if hosted and priorities.get(local.qualified_id, len(preferred)) >= hosted_priority:
            return hosted
        return local, "local_ollama"

    def _local_settings(self) -> dict:
        return {**self.settings, "model_provider_allowlist": [ollama.PROVIDER],
                "model_min_context": ollama.CONTEXT_LIMIT}

    def catalog(self) -> dict:
        hosted = []
        local = []
        unavailable = []
        try:
            eligible, _ = self._hosted_catalog(refresh=True)
            hosted = [model.qualified_id for model in eligible]
        except (upstream.ProviderUnavailable, upstream.ModelDiscoveryError):
            unavailable.append("Hosted catalog could not be verified.")
        try:
            eligible, _ = upstream.eligible_models(ollama.local_models(), self._local_settings())
            local = [model.qualified_id for model in eligible]
            if not local:
                unavailable.append("No downloaded, tool-capable Ollama models meet the context requirement.")
        except upstream.ProviderUnavailable:
            unavailable.append("Local Ollama is unavailable.")
        return {"hosted": hosted, "local": local, "messages": unavailable}

    def _hosted_catalog(self, *, refresh: bool) -> tuple[list[upstream.ModelInfo], dict]:
        if refresh or self._discovery is None or time.monotonic() - self._catalog_verified_at >= 60:
            discovery = upstream.discover_models(self.settings, refresh=True)
            if discovery.source != "verbose" or not discovery.refreshed:
                raise upstream.ProviderUnavailable("fresh_model_pricing_unverified")
            self._discovery = discovery
            self._catalog_verified_at = time.monotonic()
            eligible, denied = upstream.eligible_models(discovery.models, self.settings)
            health = self.health.note_discovery(discovery, eligible, denied, self.settings)
        else:
            eligible, _ = upstream.eligible_models(self._discovery.models, self.settings)
            health = self.health.load()
        return eligible, health

    def _select_hosted(self, tried: set[str]) -> tuple[upstream.ModelInfo, str]:
        health = self.health.load()
        self._check_quota(health)
        _, health = self._hosted_catalog(refresh=not tried)
        self._check_quota(health)
        return upstream.select_model(self._discovery.models, self.settings, health, tried=tried)

    def record_model_failure(self, model: upstream.ModelInfo | str, failure: upstream.ModelFailure,
                             *, now: float | None = None) -> None:
        identifier = model.qualified_id if isinstance(model, upstream.ModelInfo) else model
        if (upstream.MODEL_LINE_RE.fullmatch(identifier) and identifier.startswith(ollama.PROVIDER + "/")
                and self.settings.get("ollama_fallback") is True):
            self.local_health.record_failure(model, failure, self._local_settings(), now_epoch=now)
            return
        if not upstream.MODEL_LINE_RE.fullmatch(identifier) or identifier.split("/", 1)[0] != self.provider:
            raise ValueError("Model does not belong to the configured provider")
        self.health.record_failure(model, failure, self.settings, now_epoch=now)

    def record_confirmed_account_quota(self, reason: str, retry_at: float) -> None:
        """Persist a hold only after a provider-specific adapter confirms account scope."""
        if not reason.strip() or not math.isfinite(retry_at) or retry_at <= time.time():
            raise ValueError("An observed quota reason and future retry time are required")
        with self.health.edit() as state:
            prior = state.get("account_quota", {})
            if prior.get("retry_at", 0) <= retry_at:
                state["account_quota"] = {
                    "reason": upstream.safe_message(reason),
                    "retry_at": retry_at,
                }

    def _check_quota(self, health: dict[str, Any]) -> None:
        hold = health.get("account_quota", {})
        # Older builds saved an ambiguous model error as an account-wide hold.
        if hold.get("reason") == FREE_LIMIT_MESSAGE:
            return
        if hold.get("retry_at", 0) > time.time():
            raise upstream.ProviderUnavailable(
                "account_quota_exhausted", retry_at=hold["retry_at"],
                details={"provider": self.provider, "credential_profile": self.profile,
                         "observed_reason": hold["reason"]},
            )
