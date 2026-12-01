"""M3 fast/slow routing tests — Phase 2 matrix #9 (routing) + #10
(usage ledger).

All offline (red line 3): layer selection is tested on the SELECTION
PLANE (which model/env each tier resolves to, via monkeypatched env and
a localhost-only socket that never answers — no external network), and
the ledger on canned ``last_usage`` payloads. Existing provider tests
(test_provider.py) keep covering the offline default; everything here is
in a NEW file (red line 2).
"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from qsa import provider
from qsa.llm import BaseLLM, LLMError
from qsa.usage import USAGE_FILENAME, open_usage, sum_usage


class _FakeLLM(BaseLLM):
    """Records the layer it was constructed with; last_usage canned."""

    def __init__(self, layer: str, usage: dict | None = None) -> None:
        super().__init__(None)
        self.layer = layer
        self.model = f"fake-{layer}"
        self.last_usage = usage

    def _complete(self, system: str, user: str) -> str:
        return "ok"


class TestLayerSelection(unittest.TestCase):
    """Matrix #9 — fast/strong resolve to different models via the env
    fallback chain; nothing set = same single model (Phase 1 behavior)."""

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

    def test_offline_default_rule_llm_layer_default_strong(self):
        engine = provider.get_llm()
        self.assertIsInstance(engine, provider.RuleLLM)
        self.assertEqual(engine.layer, "strong")

    def test_offline_judge_uses_fast_layer(self):
        engine = provider.get_llm(layer="fast")
        self.assertEqual(engine.layer, "fast")
        # judge() itself must route through the fast tier
        verdict = provider.judge("question")
        self.assertEqual(verdict["by"], "rule-offline")

    def test_gateway_fast_model_wins_over_generic(self):
        os.environ.update({"QSA_PROVIDER": "gateway",
                           "QSA_GATEWAY_URL": "http://127.0.0.1:9/v1",
                           "QSA_GATEWAY_MODEL": "generic"})
        engine = provider.get_llm(layer="fast")
        self.assertEqual(engine.model, "generic")  # fallback chain: generic
        os.environ["QSA_FAST_MODEL"] = "flash"
        engine = provider.get_llm(layer="fast")
        self.assertEqual(engine.model, "flash")

    def test_gateway_strong_model_wins_over_generic(self):
        os.environ.update({"QSA_PROVIDER": "gateway",
                           "QSA_GATEWAY_URL": "http://127.0.0.1:9/v1",
                           "QSA_GATEWAY_MODEL": "generic"})
        engine = provider.get_llm(layer="strong")
        self.assertEqual(engine.model, "generic")
        os.environ["QSA_STRONG_MODEL"] = "deep"
        engine = provider.get_llm(layer="strong")
        self.assertEqual(engine.model, "deep")

    def test_unset_both_layers_same_single_model(self):
        os.environ.update({"QSA_PROVIDER": "gateway",
                           "QSA_GATEWAY_URL": "http://127.0.0.1:9/v1"})
        fast = provider.get_llm(layer="fast")
        strong = provider.get_llm(layer="strong")
        self.assertEqual(fast.model, strong.model)  # one model, two layers

    def test_layer_stamped_on_openai_llm(self):
        os.environ.update({"QSA_PROVIDER": "gateway",
                           "QSA_GATEWAY_URL": "http://127.0.0.1:9/v1"})
        self.assertEqual(provider.get_llm(layer="fast").layer, "fast")
        self.assertEqual(provider.get_llm(layer="strong").layer, "strong")


class _ScriptedTwoTier(BaseLLM):
    """ScriptedLLM with a two-tier face: each layer has its own queue,
    so a routing test can inject different canned answers per tier and
    assert WHICH tier was consulted — offline, no network."""

    name = "scripted-two-tier"

    def __init__(self) -> None:
        super().__init__(None)
        self.queues = {"fast": [], "strong": []}
        self.layer = "strong"
        self.model = "scripted"
        self.touched: list[str] = []
        self.last_usage = {"layer": "strong", "model": "scripted",
                           "prompt_tokens": 1, "completion_tokens": 1,
                           "total_tokens": 2, "cached_tokens": None,
                           "latency_s": 0.0}

    def use_layer(self, layer: str) -> None:
        self.layer = layer

    def _complete(self, system: str, user: str) -> str:
        self.touched.append(self.layer)
        if not self.queues[self.layer]:
            raise LLMError(f"{self.layer} queue exhausted")
        return self.queues[self.layer].pop(0)


class TestScriptedTwoTier(unittest.TestCase):
    """Matrix #9b — two-tier offline injection: the loop can be driven
    with per-layer canned answers and the consult order asserted."""

    def test_layers_consulted_independently(self):
        llm = _ScriptedTwoTier()
        llm.queues["fast"] = ["fast-answer"]
        llm.queues["strong"] = ["strong-answer-1", "strong-answer-2"]
        llm.use_layer("fast")
        self.assertEqual(llm.complete("s", "u"), "fast-answer")
        llm.use_layer("strong")
        self.assertEqual(llm.complete("s", "u"), "strong-answer-1")
        self.assertEqual(llm.touched, ["fast", "strong"])

    def test_strong_queue_not_drained_by_fast_calls(self):
        llm = _ScriptedTwoTier()
        llm.queues["fast"] = ["f1", "f2"]
        llm.use_layer("fast")
        llm.complete("s", "u")
        llm.complete("s", "u")
        llm.use_layer("strong")
        llm.queues["strong"] = ["only"]
        self.assertEqual(llm.complete("s", "u"), "only")
        self.assertEqual(llm.touched, ["fast", "fast", "strong"])


class TestUsageLedger(unittest.TestCase):
    """Matrix #10 — usage.jsonl: one row per completed call, None stays
    None, errored calls produce no row, sum_usage summarizes."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.work = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ledger(self, llm: BaseLLM, **kw):
        return open_usage(llm, self.work, **kw)

    def test_one_row_per_completed_call_with_canned_usage(self):
        usage = {"layer": "fast", "model": "flash", "prompt_tokens": 100,
                 "completion_tokens": 20, "total_tokens": 120,
                 "cached_tokens": 80, "latency_s": 0.5}
        ledger = self._ledger(_FakeLLM("fast", usage), worker="w1",
                              order_id="o1")
        ledger.complete("s", "u")
        ledger.complete("s", "v")
        rows = [json.loads(line) for line in
                (self.work / "work" / USAGE_FILENAME).read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["prompt_tokens"], 100)
        self.assertEqual(rows[0]["cached_tokens"], 80)
        self.assertEqual(rows[0]["layer"], "fast")
        self.assertEqual(rows[0]["worker"], "w1")
        self.assertEqual(rows[1]["prompt_tokens"], 100)

    def test_missing_fields_stay_none_never_invented(self):
        usage = {"layer": "strong", "model": "deep", "prompt_tokens": 10}
        ledger = self._ledger(_FakeLLM("strong", usage))
        ledger.complete("s", "u")
        row = json.loads((self.work / "work" / USAGE_FILENAME)
                         .read_text().splitlines()[0])
        self.assertEqual(row["prompt_tokens"], 10)
        self.assertIsNone(row["completion_tokens"])
        self.assertIsNone(row["total_tokens"])
        self.assertIsNone(row["cached_tokens"])
        self.assertIsNone(row["latency_s"])

    def test_adapter_without_usage_recorded_as_none_fields(self):
        ledger = self._ledger(_FakeLLM("fast", None))
        ledger.complete("s", "u")
        row = json.loads((self.work / "work" / USAGE_FILENAME)
                         .read_text().splitlines()[0])
        self.assertEqual(row["layer"], "fast")
        self.assertEqual(row["model"], "fake-fast")
        self.assertIsNone(row["total_tokens"])

    def test_errored_call_produces_no_row(self):
        class _Boom(BaseLLM):
            name = "boom"

            def __init__(self):
                super().__init__(None)
                self.layer = "fast"
                self.model = "b"
                self.last_usage = {"layer": "fast", "model": "b",
                                   "total_tokens": 5}

            def _complete(self, system, user):
                raise LLMError("endpoint down")

        ledger = self._ledger(_Boom())
        with self.assertRaises(LLMError):
            ledger.complete("s", "u")
        self.assertFalse((self.work / "work" / USAGE_FILENAME).exists())
        self.assertEqual(ledger.calls, 0)

    def test_sum_usage_per_layer_totals(self):
        usage_fast = {"layer": "fast", "model": "flash",
                      "prompt_tokens": 100, "completion_tokens": 10,
                      "total_tokens": 110, "cached_tokens": None,
                      "latency_s": 0.2}
        usage_strong = {"layer": "strong", "model": "deep",
                        "prompt_tokens": 1000, "completion_tokens": 200,
                        "total_tokens": 1200, "cached_tokens": 500,
                        "latency_s": 2.0}
        ledger = self._ledger(_FakeLLM("fast", usage_fast))
        ledger.llm.last_usage = usage_fast
        ledger.complete("s", "u")
        ledger.llm.last_usage = usage_strong
        ledger.complete("s", "u")
        summary = sum_usage(self.work / "work" / USAGE_FILENAME)
        self.assertEqual(summary["calls"], 2)
        self.assertEqual(summary["layers"]["fast"]["calls"], 1)
        self.assertEqual(summary["layers"]["fast"]["total_tokens"], 110)
        self.assertEqual(summary["layers"]["strong"]["total_tokens"], 1200)
        self.assertEqual(summary["layers"]["strong"]["cached_tokens"], 500)

    def test_sum_usage_none_tokens_counted_as_zero(self):
        usage = {"layer": "fast", "model": "flash"}  # endpoint sent nothing
        ledger = self._ledger(_FakeLLM("fast", usage))
        ledger.complete("s", "u")
        summary = sum_usage(self.work / "work" / USAGE_FILENAME)
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["layers"]["fast"]["total_tokens"], 0)

    def test_sum_usage_torn_tail_skipped(self):
        path = self.work / "work" / USAGE_FILENAME
        path.parent.mkdir(parents=True)
        good = json.dumps({"layer": "fast", "model": "f",
                           "total_tokens": 7})
        path.write_text(good + "\n" + good[:10])  # torn trailing fragment
        summary = sum_usage(path)
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["layers"]["fast"]["total_tokens"], 7)
        # the file itself is untouched — read-only repair policy
        self.assertTrue(path.read_text().endswith(good[:10]))

    def test_sum_usage_missing_file_empty(self):
        summary = sum_usage(self.work / "work" / USAGE_FILENAME)
        self.assertEqual(summary, {"calls": 0, "layers": {}})


if __name__ == "__main__":
    unittest.main()
