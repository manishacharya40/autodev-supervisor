"""Standalone failover regressions from the audited upstream tests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from autodev import model_failover as mf


def verbose_payload(identifier, *, cost=None, status="active", context=200000,
                    toolcall=True, name=None):
    provider, model = identifier.split("/", 1)
    return json.dumps({
        "id": model,
        "providerID": provider,
        "name": name or model,
        "status": status,
        "cost": cost if cost is not None else {
            "input": 0, "output": 0, "cache": {"read": 0, "write": 0},
        },
        "limit": {"context": context, "output": 32000},
        "capabilities": {"toolcall": toolcall, "temperature": True},
    }, indent=2)


def verbose_fixture(models):
    return "\n".join(f"{identifier}\n{payload}" for identifier, payload in models)


def model_info(identifier, **kwargs):
    return mf.ModelInfo.from_payload(
        identifier, json.loads(verbose_payload(identifier, **kwargs)), "verbose"
    )


def discovery(models, *, source="verbose", refreshed=False, refresh_error=None,
              attempted_refresh=False):
    return mf.DiscoveryResult(
        models=models,
        source=source,
        command=["fake", "models", "--verbose"],
        refreshed=refreshed,
        refresh_error=refresh_error,
        attempted_refresh=attempted_refresh,
        discovered_at=mf.utc_now(),
    )


def base_model_config(**overrides):
    config = {
        "opencode_executable": sys.executable,
        "model_provider_allowlist": ["opencode"],
        "model_allowlist": [],
        "model_denylist": [],
        "model_preferred": [],
        "model_min_context": 1000,
        "model_require_toolcall": True,
        "model_retry_base_seconds": 30,
        "model_retry_max_seconds": 900,
        "model_provider_cooldown_max_seconds": 1800,
        "model_quota_cooldown_max_seconds": 3600,
        "model_wait_base_seconds": 60,
        "model_wait_max_seconds": 1800,
        "model_discovery_refresh": False,
        "model_discovery_timeout_seconds": 5,
        "model_allow_cache_metadata": False,
        "model_cache_max_age_seconds": 3600,
        "model_cache_path": "",
    }
    config.update(overrides)
    return config


class ModelDiscoveryTests(unittest.TestCase):
    def test_verbose_parser_and_free_eligibility(self):
        text = verbose_fixture([
            ("opencode/alpha-free", verbose_payload("opencode/alpha-free")),
            ("opencode/beta-free", verbose_payload(
                "opencode/beta-free", cost={"input": 1, "output": 0,
                                            "cache": {"read": 0, "write": 0}}
            )),
            ("opencode/old-free", verbose_payload("opencode/old-free", status="deprecated")),
            ("other/alpha-free", verbose_payload("other/alpha-free")),
        ])
        models = mf.parse_models_verbose(text)
        self.assertEqual([m.qualified_id for m in models], [
            "opencode/alpha-free", "opencode/beta-free",
            "opencode/old-free", "other/alpha-free",
        ])
        config = base_model_config()
        eligible, rejected = mf.eligible_models(models, config)
        self.assertEqual([m.qualified_id for m in eligible], ["opencode/alpha-free"])
        reasons = {item["model"]: item["reason"] for item in rejected}
        self.assertIn("not fully zero", reasons["opencode/beta-free"])
        self.assertIn("status", reasons["opencode/old-free"])
        self.assertIn("provider", reasons["other/alpha-free"])

    def test_cost_capability_context_and_lists_are_enforced(self):
        config = base_model_config(model_min_context=500000)
        high_context = model_info("opencode/high-free", context=600000)
        low_context = model_info("opencode/low-free", context=100000)
        no_tools = model_info("opencode/notools-free", context=600000, toolcall=False)
        called = model_info("opencode/paid-free", cost={
            "input": 0, "output": 0, "cache": {"read": 0, "write": 0.01},
        })
        eligible, rejected = mf.eligible_models(
            [high_context, low_context, no_tools, called], config
        )
        self.assertEqual([m.qualified_id for m in eligible], ["opencode/high-free"])
        reasons = {item["model"]: item["reason"] for item in rejected}
        self.assertIn("context", reasons["opencode/low-free"])
        self.assertIn("tool", reasons["opencode/notools-free"])
        self.assertIn("not fully zero", reasons["opencode/paid-free"])
        allowed = base_model_config(
            model_allowlist=["opencode/alpha-free"],
            model_denylist=["opencode/alpha-free"],
        )
        eligible, rejected = mf.eligible_models([model_info("opencode/alpha-free")], allowed)
        self.assertEqual(eligible, [])
        self.assertIn("denylisted", rejected[0]["reason"])

    def test_refresh_failure_falls_back_to_verbose_discovery(self):
        normal = verbose_fixture([
            ("opencode/alpha-free", verbose_payload("opencode/alpha-free")),
        ])
        calls = [
            subprocess.CompletedProcess(["refresh"], 1, "", "network unavailable"),
            subprocess.CompletedProcess(["verbose"], 0, normal, ""),
        ]
        with patch.object(mf, "_run_command", side_effect=calls):
            result = mf.discover_models(base_model_config(), refresh=True)
        self.assertEqual(result.source, "verbose")
        self.assertFalse(result.refreshed)
        self.assertIn("network unavailable", result.refresh_error)
        self.assertEqual(result.models[0].qualified_id, "opencode/alpha-free")

    def test_discovery_falls_back_to_cache_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "models.json"
            cache.write_text(json.dumps({
                "opencode": {"models": {"alpha-free": {
                    "id": "alpha-free", "name": "Alpha", "cost": {
                        "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                    }, "limit": {"context": 200000}, "tool_call": True,
                }}},
            }), encoding="utf-8")
            config = base_model_config(
                model_cache_path=str(cache), model_allow_cache_metadata=True
            )
            calls = [
                subprocess.CompletedProcess(["verbose"], 0, "opencode/alpha-free\n", ""),
                subprocess.CompletedProcess(["plain"], 0, "opencode/alpha-free\n", ""),
            ]
            with patch.object(mf, "_run_command", side_effect=calls) as run:
                result = mf.discover_models(config)
            self.assertEqual(result.source, "cache-fallback")
            self.assertEqual(result.models[0].cost["input"], 0)
            self.assertTrue(result.models[0].toolcall)
            self.assertEqual(run.call_count, 1)

    def test_cache_metadata_is_rejected_by_default_and_when_stale(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "models.json"
            payload = {
                "id": "alpha-free", "name": "Alpha", "providerID": "opencode",
                "cost": {
                    "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                },
                "limit": {"context": 200000},
                "tool_call": True, "status": "active",
            }
            cache.write_text(json.dumps({"opencode": {"models": {"alpha-free": payload}}}),
                             encoding="utf-8")
            responses = [
                subprocess.CompletedProcess(["verbose"], 0, "opencode/alpha-free\n", ""),
                subprocess.CompletedProcess(["plain"], 0, "opencode/alpha-free\n", ""),
            ]
            with patch.object(mf, "_run_command", side_effect=responses):
                with self.assertRaises(mf.ModelDiscoveryError) as default_failure:
                    mf.discover_models(base_model_config(model_cache_path=str(cache)))
            self.assertTrue(any(
                "disabled by default" in attempt
                for attempt in default_failure.exception.attempts
            ))

            stale_config = base_model_config(
                model_cache_path=str(cache), model_allow_cache_metadata=True,
                model_cache_max_age_seconds=60,
            )
            old = time.time() - 7200
            os.utime(cache, (old, old))
            with patch.object(mf, "_run_command", side_effect=responses):
                with self.assertRaises(mf.ModelDiscoveryError) as stale_failure:
                    mf.discover_models(stale_config)
            self.assertTrue(any(
                "stale" in attempt for attempt in stale_failure.exception.attempts
            ))

            cached_model = mf.ModelInfo.from_payload(
                "opencode/alpha-free", payload, "cache"
            )
            self.assertEqual(
                mf.eligible_models([cached_model], stale_config)[0], []
            )
            os.utime(cache, None)
            fresh_config = base_model_config(
                model_cache_path=str(cache), model_allow_cache_metadata=True
            )
            self.assertEqual(
                [item.qualified_id for item in
                 mf.eligible_models([cached_model], fresh_config)[0]],
                ["opencode/alpha-free"],
            )

    def test_cost_metadata_must_be_explicit_and_unambiguous(self):
        flat = model_info("opencode/flat-free", cost={
            "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        })
        missing = model_info("opencode/missing-free", cost={
            "input": 0, "output": 0,
        })
        ambiguous = model_info("opencode/ambiguous-free", cost={
            "input": 0, "output": 0,
            "cache": {"read": 0, "write": 0},
            "cache_read": 0, "cache_write": 0,
        })
        unknown = model_info("opencode/unknown-free", cost={
            "input": 0, "output": 0, "cache": {"read": 0, "write": None},
        })
        extra = model_info("opencode/extra-free", cost={
            "input": 0, "output": 0, "cache": {"read": 0, "write": 0},
            "tiers": {"max": None},
        })
        eligible, rejected = mf.eligible_models(
            [flat, missing, ambiguous, unknown, extra], base_model_config()
        )
        self.assertEqual([item.qualified_id for item in eligible], ["opencode/flat-free"])
        reasons = {item["model"]: item["reason"] for item in rejected}
        self.assertIn("missing cache pricing", reasons["opencode/missing-free"])
        self.assertIn("ambiguous", reasons["opencode/ambiguous-free"])
        self.assertIn("not fully zero or is unknown", reasons["opencode/unknown-free"])
        self.assertIn("not fully zero or is unknown", reasons["opencode/extra-free"])

    def test_select_prefers_preferred_and_skips_cooldowns(self):
        alpha = model_info("opencode/alpha-free")
        beta = model_info("opencode/beta-free")
        config = base_model_config(model_preferred=["opencode/beta-free"])
        health = {"models": {}, "providers": {}, "provider_wait": {}}
        chosen, reason = mf.select_model([alpha, beta], config, health, now=1000)
        self.assertEqual(chosen.qualified_id, "opencode/beta-free")
        self.assertEqual(reason, "preferred")
        health["models"]["opencode/beta-free"] = {
            "cooldown_until": mf.iso_at(1100),
            "cooldown_reason": "quota",
        }
        chosen, reason = mf.select_model([alpha, beta], config, health, now=1000)
        self.assertEqual(chosen.qualified_id, "opencode/alpha-free")
        with self.assertRaises(mf.ProviderUnavailable) as caught:
            mf.select_model([beta], config, health, now=1000)
        self.assertEqual(caught.exception.reason, "all_free_models_cooling")
        self.assertGreaterEqual(caught.exception.retry_at, 1100)


class HealthStoreTests(unittest.TestCase):
    def test_failure_cooldowns_success_and_provider_wait_persist(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = mf.ModelHealthStore(root / "health.json", root / "health.lock")
            alpha = model_info("opencode/alpha-free")
            beta = model_info("opencode/beta-free")
            config = base_model_config()
            result = discovery([alpha, beta])
            with store.edit() as document:
                document["models"] = {}
            store.note_discovery(result, [alpha, beta], [], config, now_epoch=1000)
            store.record_failure(alpha, mf.ModelFailure("quota", "quota exhausted"), config,
                                 now_epoch=1000)
            saved = store.load()
            self.assertGreater(mf.moment(saved["models"][alpha.qualified_id]["cooldown_until"]), 1000)
            with self.assertRaises(mf.ProviderUnavailable):
                mf.select_model([alpha], config, saved, now=1000)
            chosen, _ = mf.select_model([alpha], config, saved, now=1000 + 4000)
            self.assertEqual(chosen.qualified_id, alpha.qualified_id)
            store.record_failure(beta, mf.ModelFailure("provider_auth", "bad key"), config,
                                 now_epoch=2000)
            saved = store.load()
            with self.assertRaises(mf.ProviderUnavailable):
                mf.select_model([beta], config, saved, now=2000)
            wait = store.set_provider_wait("all_free_models_cooling", config,
                                           retry_at=3000, models_considered=[alpha.qualified_id],
                                           now_epoch=2500)
            self.assertEqual(wait["next_probe_at"], mf.iso_at(3000))
            self.assertGreater(store.provider_wait_remaining(now_epoch=2500), 0)
            store.record_success(alpha, now_epoch=3100)
            saved = store.load()
            self.assertFalse(saved["provider_wait"]["active"])
            self.assertEqual(saved["models"][alpha.qualified_id]["cooldown_until"], None)
            self.assertEqual(store.provider_wait_remaining(now_epoch=3100), 0)

    def test_checkpoint_resume_context(self):
        with tempfile.TemporaryDirectory() as folder:
            checkpoint = mf.load_checkpoint(Path(folder), "CHECKPOINT-TEST")
            checkpoint["models_tried"] = [{
                "model": "opencode/alpha-free", "outcome": "provider_failure",
                "error_kind": "model_not_found",
            }]
            mf.save_checkpoint(Path(folder), checkpoint)
            loaded = mf.load_checkpoint(Path(folder), "CHECKPOINT-TEST")
            text = mf.resume_context(loaded)
            self.assertIn("opencode/alpha-free", text)
            self.assertIn("model_not_found", text)
            self.assertIn("Preserve", text)


class ProviderErrorScannerTests(unittest.TestCase):
    def test_structured_errors_are_classified(self):
        scanner = mf.ProviderErrorScanner()
        failure = scanner.feed("stderr", (
            b'{"type":"error","error":{"name":"AI_APICallError",'
            b'"message":"model not found","statusCode":404}}\n'
        ))
        self.assertEqual(failure.kind, "model_not_found")
        scanner = mf.ProviderErrorScanner()
        failure = scanner.feed("stderr", b"Error: 429 too many requests\n")
        self.assertEqual(failure.kind, "rate_limit")
        scanner = mf.ProviderErrorScanner()
        failure = scanner.feed("stderr", b"provider error: insufficient quota\n")
        self.assertEqual(failure.kind, "quota")
        scanner = mf.ProviderErrorScanner()
        failure = scanner.feed("stderr", b"503 service unavailable\n")
        self.assertEqual(failure.kind, "provider_unavailable")

    def test_normal_assistant_text_does_not_trigger(self):
        scanner = mf.ProviderErrorScanner()
        scanner.feed("stdout", (
            b'{"type":"text","text":"The rate limit should be documented in the file."}\n'
        ))
        self.assertIsNone(scanner.finish())

    def test_split_error_line_is_detected(self):
        scanner = mf.ProviderErrorScanner()
        self.assertIsNone(scanner.feed("stderr", b'{"type":"error","error":{"name":"AI_'))
        failure = scanner.feed("stderr", b'APICallError","message":"quota exceeded"}}\n')
        self.assertEqual(failure.kind, "quota")

    def test_unresponsive_model_is_classified(self):
        scanner = mf.ProviderErrorScanner()
        self.assertIsNone(scanner.finish())
        self.assertEqual(mf.ModelFailure("unresponsive", "x").kind, "unresponsive")


class AutoDevModelPoolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.settings = base_model_config()
        self.alpha = model_info("opencode/alpha-free")
        self.beta = model_info("opencode/beta-free")
        self.paid = model_info("opencode/paid", cost={
            "input": 1, "output": 0, "cache": {"read": 0, "write": 0},
        })
        self.catalog = discovery([self.paid, self.alpha, self.beta], refreshed=True)

    def pool(self, profile="shared"):
        from autodev.opencode_models import OpenCodeModels

        return OpenCodeModels(self.state, "opencode", profile, self.settings)

    def test_free_selection_and_model_switch_reuse_persisted_health(self):
        first = self.pool()
        later = self.pool()
        with patch.object(mf, "discover_models", return_value=self.catalog) as lookup:
            chosen, _ = first.select()
            first.record_model_failure(chosen, mf.ModelFailure("quota", "model quota exhausted"))
            alternate, _ = later.select(tried=[chosen.qualified_id])
        lookup.assert_called_with(first.settings, refresh=True)
        self.assertEqual(chosen.qualified_id, self.alpha.qualified_id)
        self.assertEqual(alternate.qualified_id, self.beta.qualified_id)

    def test_confirmed_account_quota_survives_restart_and_is_shared_selectively(self):
        first = self.pool()
        retry_at = time.time() + 60
        first.record_confirmed_account_quota("account budget exhausted", retry_at)
        # Work already in flight may succeed. That cannot clear a confirmed quota hold.
        self.pool().health.record_success(self.alpha)
        with patch.object(mf, "discover_models", return_value=self.catalog) as lookup:
            with self.assertRaises(mf.ProviderUnavailable) as caught:
                self.pool().select()
            self.assertEqual(caught.exception.reason, "account_quota_exhausted")
            self.assertEqual(caught.exception.retry_at, retry_at)
            lookup.assert_not_called()
            self.assertEqual(self.pool("other").select()[0].qualified_id, self.alpha.qualified_id)
            with patch("autodev.opencode_models.time.time", return_value=retry_at + 1):
                self.assertEqual(self.pool().select()[0].qualified_id, self.alpha.qualified_id)

    def test_rejects_stale_catalog_and_paid_only_catalog(self):
        with patch.object(mf, "discover_models", return_value=discovery([self.alpha])):
            with self.assertRaisesRegex(mf.ProviderUnavailable, "fresh_model_pricing_unverified"):
                self.pool().select()
        with patch.object(mf, "discover_models", return_value=discovery([self.paid], refreshed=True)):
            with self.assertRaisesRegex(mf.ProviderUnavailable, "no_eligible_free_models"):
                self.pool().select()

    def test_legacy_ambiguous_message_does_not_block_other_models(self):
        from autodev.opencode_models import FREE_LIMIT_MESSAGE

        pool = self.pool()
        pool.record_confirmed_account_quota(FREE_LIMIT_MESSAGE, time.time() + 300)
        with patch.object(mf, "discover_models", return_value=self.catalog):
            model, _ = pool.select(tried={self.alpha.qualified_id})
            self.assertEqual(model, self.beta)
            with self.assertRaisesRegex(mf.ProviderUnavailable, "all_ready_free_models_tried"):
                pool.select(tried={self.alpha.qualified_id, self.beta.qualified_id})
