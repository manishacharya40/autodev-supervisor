from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from autodev import model_failover as upstream
from autodev import ollama_models as ollama
from autodev.opencode_models import OpenCodeModels, model_preferences


class OllamaModelTests(unittest.TestCase):
    def test_catalog_excludes_cloud_missing_weights_and_models_without_tools(self):
        with TemporaryDirectory() as temp:
            blob = Path(temp) / "blobs" / ("sha256-" + "a" * 64)
            blob.parent.mkdir()
            blob.touch()
            eligible = {"modelfile": f'FROM "{blob}"\n', "capabilities": ["completion", "tools"],
                        "model_info": {"qwen.context_length": 131072}}
            candidates = {"qwen:4b": eligible, "qwen:cloud": eligible,
                          "qwen-remote": {**eligible, "remote_host": "https://ollama.com"},
                          "qwen-noweights": {**eligible, "modelfile": "FROM qwen:4b"},
                          "qwen-no-tools": {**eligible, "capabilities": ["completion"]}}

            def fixture(path, model=None):
                return ({"models": [{"name": name, "size": 1} for name in candidates]}
                        if path == "/api/tags" else candidates[model])

            with patch.object(ollama, "_request", side_effect=fixture):
                self.assertEqual([model.qualified_id for model in ollama.local_models()], ["ollama-local/qwen:4b"])

    def test_model_order_keeps_paid_models_out_and_uses_local_on_hosted_hold(self):
        cost = {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}
        payload = {"cost": cost, "limit": {"context": 200000}, "capabilities": {"toolcall": True}}
        hosted = upstream.ModelInfo.from_payload("opencode/free", payload, "verbose")
        second = upstream.ModelInfo.from_payload("opencode/second-free", payload, "verbose")
        paid = upstream.ModelInfo.from_payload("opencode/paid", {**payload, "cost": {**cost, "input": 1}}, "verbose")
        local = upstream.ModelInfo.from_payload("ollama-local/qwen:4b", payload, "local")
        catalog = upstream.DiscoveryResult([hosted, second, paid], "verbose", [], True, None, True, upstream.utc_now())
        with (TemporaryDirectory() as temp,
              patch.object(upstream, "discover_models", return_value=catalog),
              patch.object(ollama, "local_models", return_value=[local]) as local_catalog):
            preferences = model_preferences(Path(temp), "fixture")
            pool = OpenCodeModels(Path(temp), "opencode", "fixture", {
                "ollama_fallback": preferences["ollama_fallback"],
                "model_preferred": [paid.qualified_id],
            })
            self.assertEqual(pool.select()[0], hosted)
            local_catalog.assert_not_called()
            pool.settings["model_preferred"] = [local.qualified_id, hosted.qualified_id]
            self.assertEqual(pool.select()[0], hosted)
            local_catalog.assert_not_called()
            now = time.time()
            timeout = upstream.ModelFailure("worker_timeout", "fixture deadline")
            pool.record_model_failure(hosted, timeout, now=now)
            self.assertEqual(pool.select()[0], second)
            local_catalog.assert_not_called()
            pool.record_model_failure(second, timeout, now=now)
            self.assertEqual(pool.select(), (local, "local_ollama"))
            with patch.object(upstream.time, "time", return_value=now + 301):
                self.assertEqual(pool.select()[0], hosted)
            pool.record_confirmed_account_quota("fixture hold", 4_000_000_000)
            self.assertEqual(pool.select()[0], local)
            pool.record_model_failure(local, upstream.ModelFailure("worker_timeout", "fixture deadline"))
            with self.assertRaises(upstream.ProviderUnavailable):
                pool.select()
            self.assertNotIn(local.qualified_id, pool.health.load().get("models", {}))

            local_catalog.side_effect = upstream.ProviderUnavailable("ollama_unavailable")
            now = time.time()
            with (patch.object(upstream.time, "time", return_value=now),
                  self.assertRaises(upstream.ProviderUnavailable) as wait):
                pool.select()
            self.assertEqual(wait.exception.reason, "all_hosted_and_local_models_unavailable")
            self.assertEqual(wait.exception.retry_at, now + 60)

    def test_local_opencode_configuration_points_only_to_loopback(self):
        config = ollama.provider_config("qwen:4b")
        self.assertEqual(config["options"]["baseURL"], "http://127.0.0.1:11434/v1")
        self.assertEqual(list(config["models"]), ["qwen:4b"])
