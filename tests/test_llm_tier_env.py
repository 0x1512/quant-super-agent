"""§2.3 layered endpoint + layered timeout — the Phase 2 gate audit
(qsa-v030-phase2-gate-20261201.md, C-2) listed these as secondary gaps:
previously there was ONE endpoint (``QSA_GATEWAY_URL``) and ONE timeout
(120s) for both tiers. The §2.3 contract:

* ``QSA_FAST_BASE_URL`` / ``QSA_STRONG_BASE_URL`` → fallback to the
  GLOBAL ``QSA_GATEWAY_URL`` (mixed deployments: fast = local small
  model, strong = remote) — with the tier variable unset the global
  value is used, i.e. ZERO behavior change;
* timeouts are TIERED by default: fast = 90s (the measured 60.2s long
  tail + margin), strong = 300s (deep generation); per-tier env
  ``QSA_FAST_TIMEOUT_S`` / ``QSA_STRONG_TIMEOUT_S`` overrides; a
  malformed value fails loud.

All offline (red line 3): selection-plane assertions on
monkeypatched env, no request is ever made. NEW file (red line 2).
"""
from __future__ import annotations

import os
import unittest

from qsa import provider
from qsa.llm import OpenAICompatLLM

GW = "http://127.0.0.1:9/v1"


class TierEnvCase(unittest.TestCase):
    """Isolate the whole QSA_* env space per test (mirrors the
    test_llm_tiers pattern — existing files stay untouched)."""

    def setUp(self) -> None:
        self._env = {k: v for k, v in os.environ.items()
                     if k.startswith("QSA_")}
        for key in list(os.environ):
            if key.startswith("QSA_"):
                os.environ.pop(key)

    def tearDown(self) -> None:
        for key in list(os.environ):
            if key.startswith("QSA_"):
                os.environ.pop(key)
        os.environ.update(self._env)

    def gateway(self) -> None:
        os.environ["QSA_PROVIDER"] = "gateway"


class TestTieredBaseUrl(TierEnvCase):

    def test_unset_tier_env_falls_back_to_global_both_layers(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        self.assertEqual(provider.tier_base_url("fast"), GW)
        self.assertEqual(provider.tier_base_url("strong"), GW)
        self.assertEqual(provider.get_llm(layer="fast").base_url, GW)
        self.assertEqual(provider.get_llm(layer="strong").base_url, GW)

    def test_gateway_url_unset_historic_default_both_layers(self):
        self.gateway()
        default = "http://127.0.0.1:8787/v1"
        self.assertEqual(provider.tier_base_url("fast"), default)
        self.assertEqual(provider.tier_base_url("strong"), default)

    def test_fast_base_url_overrides_global_only_for_fast(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        os.environ["QSA_FAST_BASE_URL"] = "http://local-fast:8000/v1/"
        self.assertEqual(provider.get_llm(layer="fast").base_url,
                         "http://local-fast:8000/v1")   # trailing / trimmed
        self.assertEqual(provider.get_llm(layer="strong").base_url, GW)

    def test_strong_base_url_overrides_global_only_for_strong(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        os.environ["QSA_STRONG_BASE_URL"] = "http://remote-strong/v1"
        self.assertEqual(provider.get_llm(layer="fast").base_url, GW)
        self.assertEqual(provider.get_llm(layer="strong").base_url,
                         "http://remote-strong/v1")

    def test_tier_env_wins_over_global(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        os.environ["QSA_FAST_BASE_URL"] = "http://fast-only/v1"
        os.environ["QSA_STRONG_BASE_URL"] = "http://strong-only/v1"
        self.assertEqual(provider.tier_base_url("fast"), "http://fast-only/v1")
        self.assertEqual(provider.tier_base_url("strong"),
                         "http://strong-only/v1")


class TestTieredTimeout(TierEnvCase):

    def test_design_defaults_fast_90_strong_300(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        self.assertEqual(provider.get_llm(layer="fast").timeout, 90.0)
        self.assertEqual(provider.get_llm(layer="strong").timeout, 300.0)

    def test_env_overrides_per_tier(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        os.environ["QSA_FAST_TIMEOUT_S"] = "7"
        os.environ["QSA_STRONG_TIMEOUT_S"] = "450.5"
        self.assertEqual(provider.get_llm(layer="fast").timeout, 7.0)
        self.assertEqual(provider.get_llm(layer="strong").timeout, 450.5)

    def test_malformed_timeout_fails_loud(self):
        self.gateway()
        os.environ["QSA_GATEWAY_URL"] = GW
        os.environ["QSA_FAST_TIMEOUT_S"] = "not-a-number"
        with self.assertRaises(ValueError):
            provider.get_llm(layer="fast")

    def test_explicit_constructor_argument_wins(self):
        # a caller passing timeout= overrides the tier default
        self.assertEqual(
            OpenAICompatLLM(base_url=GW, layer="fast",
                            timeout=120).timeout, 120.0)
        self.assertEqual(
            OpenAICompatLLM(base_url=GW, layer="strong",
                            timeout=1).timeout, 1.0)

    def test_timeout_resolution_never_touches_the_network(self):
        # the defaults are attributes resolved at construction — this
        # whole module never opens a socket (assert the pair exists so
        # a rename can't silently drop the tiered defaults)
        self.assertEqual(OpenAICompatLLM.FAST_TIMEOUT_S, 90.0)
        self.assertEqual(OpenAICompatLLM.STRONG_TIMEOUT_S, 300.0)


if __name__ == "__main__":
    unittest.main()
