"""Select verified free OpenCode models and share quota holds by account."""

import hashlib
import math
from pathlib import Path
import re
import time
from typing import Any, Iterable

from . import model_failover as upstream

PROFILE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
FREE_LIMIT_MESSAGE = "OpenCode reported that its free usage limit was reached"


class OpenCodeModels:
    """One model pool per configured provider and credential profile.

    Profiles are aliases for local credential bindings. Projects using the
    same account must use the same alias. This adapter never reads credentials.
    """

    def __init__(self, state_dir: Path, provider: str, credential_profile: str,
                 settings: dict[str, Any]) -> None:
        if not PROFILE_ID.fullmatch(provider) or not PROFILE_ID.fullmatch(credential_profile):
            raise ValueError("Provider and credential profile must be local identifiers")
        key = hashlib.sha256(f"{provider}\0{credential_profile}".encode()).hexdigest()
        self.provider = provider
        self.profile = credential_profile
        self.health = upstream.ModelHealthStore(Path(state_dir) / f"{key}.json")
        self.settings = {**settings, "model_allow_cache_metadata": False,
                         "model_provider_allowlist": [provider], "model_require_untried": True}
        self._discovery: upstream.DiscoveryResult | None = None
        self._catalog_verified_at = 0.0

    def select(self, *, tried: Iterable[str] = ()) -> tuple[upstream.ModelInfo, str]:
        tried = set(tried)
        health = self.health.load()
        self._check_quota(health)
        if not tried or self._discovery is None or time.monotonic() - self._catalog_verified_at >= 60:
            discovery = upstream.discover_models(self.settings, refresh=True)
            if discovery.source != "verbose" or not discovery.refreshed:
                raise upstream.ProviderUnavailable("fresh_model_pricing_unverified")
            self._discovery = discovery
            self._catalog_verified_at = time.monotonic()
            eligible, denied = upstream.eligible_models(discovery.models, self.settings)
            health = self.health.note_discovery(discovery, eligible, denied, self.settings)
            self._check_quota(health)
        return upstream.select_model(self._discovery.models, self.settings, health, tried=tried)

    def record_model_failure(self, model: upstream.ModelInfo | str, failure: upstream.ModelFailure,
                             *, now: float | None = None) -> None:
        identifier = model.qualified_id if isinstance(model, upstream.ModelInfo) else model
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
