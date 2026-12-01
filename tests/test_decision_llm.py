"""M1 provider.decision_llm: offline RuleLLM 路径 (字节相同) + gateway EscalatingLLM
升档恰一次 + usage 入账 escalated=true。

Design §5.2 matrix #6 (provider.decision_llm offline/gateway 双路径).
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qsa import provider
from qsa import llm as llm_mod
from qsa import usage as usage_mod


class _FakeEngine(llm_mod.BaseLLM):
    """Deterministic stub with controllable response queue."""
    def __init__(self, responses, *, model="fake", layer="fast"):
        super().__init__(run_log=None)
        self._responses = list(responses)
        self.model = model
        self.layer = layer
        self.last_usage = {"layer": layer, "model": model,
                           "prompt_tokens": 10, "completion_tokens": 5,
                           "total_tokens": 15, "cached_tokens": 0,
                           "latency_s": 0.01}
        self.calls = 0

    def _complete(self, system, user):
        self.calls += 1
        if not self._responses:
            raise llm_mod.LLMError("exhausted")
        return self._responses.pop(0)


def _offline_env():
    return mock.patch.dict(os.environ, {"QSA_PROVIDER": "offline"}, clear=False)


class OfflineRuleLLMPathTest(unittest.TestCase):
    """provider.decision_llm offline → RuleLLM; judge 字节相同."""

    def test_decision_llm_offline_returns_rulellm(self):
        with _offline_env():
            llm = provider.decision_llm(run_log=None)
            self.assertIsInstance(llm, provider.RuleLLM)

    def test_judge_offline_byte_stable(self):
        with _offline_env():
            result = provider.judge(question="should we continue?",
                                    context="ic=0.02", run_log=None)
            # Deterministic offline rule verdict
            self.assertIsInstance(result, dict)
            self.assertIn("answer", result)
            self.assertIn("reason", result)
            self.assertIn("by", result)

    def test_judge_offline_repeated_same(self):
        with _offline_env():
            r1 = provider.judge(question="q1", context="c1", run_log=None)
            r2 = provider.judge(question="q1", context="c1", run_log=None)
            self.assertEqual(json.dumps(r1, sort_keys=True),
                             json.dumps(r2, sort_keys=True))


class GatewayEscalationTest(unittest.TestCase):
    """provider.decision_llm gateway → EscalatingLLM; FAST 2 fails → STRONG 1."""

    def test_decision_llm_gateway_returns_escalating(self):
        with mock.patch.dict(os.environ, {"QSA_PROVIDER": "gateway"}, clear=False):
            llm = provider.decision_llm(run_log=None)
            self.assertIsInstance(llm, llm_mod.EscalatingLLM)

    def test_escalation_fast_2_fails_strong_1_ok(self):
        """FAST returns garbage twice → STRONG returns valid JSON once.
        escalated=true recorded in usage ledger."""
        fast = _FakeEngine(["not json", "still not json"],
                           model="fast-model", layer="fast")
        strong = _FakeEngine([json.dumps({"answer": "yes", "reason": "ok"})],
                             model="strong-model", layer="strong")
        with mock.patch.dict(os.environ, {"QSA_PROVIDER": "gateway"}, clear=False):
            with mock.patch.object(provider, "get_llm",
                                   side_effect=[fast, strong]) as m:
                llm = provider.decision_llm(run_log=None)
                result = llm.complete_json("sys", "user")

        self.assertEqual(fast.calls, 2)
        self.assertEqual(strong.calls, 1)
        self.assertEqual(result["answer"], "yes")
        self.assertEqual(result["reason"], "ok")
        self.assertEqual(llm.escalations, 1)
        self.assertTrue(llm.last_usage.get("escalated"))

    def test_escalation_fast_ok_no_strong(self):
        """FAST returns valid JSON → no escalation."""
        fast = _FakeEngine([json.dumps({"answer": "no", "reason": "fine"})],
                           model="fast-model", layer="fast")
        strong = _FakeEngine([], model="strong-model", layer="strong")
        with mock.patch.dict(os.environ, {"QSA_PROVIDER": "gateway"}, clear=False):
            with mock.patch.object(provider, "get_llm",
                                   side_effect=[fast, strong]):
                llm = provider.decision_llm(run_log=None)
                result = llm.complete_json("sys", "user")
        self.assertEqual(fast.calls, 1)
        self.assertEqual(strong.calls, 0)
        self.assertEqual(llm.escalations, 0)
        self.assertFalse(llm.last_usage.get("escalated", False))

    def test_judge_gateway_escalates(self):
        """judge() through decision_llm: gateway path escalates and
        records in the usage ledger."""
        fast = _FakeEngine(["garbage1", "garbage2"],
                           model="fast-model", layer="fast")
        strong = _FakeEngine([json.dumps({"answer": "yes", "reason": "strong"})],
                             model="strong-model", layer="strong")

        tmp = tempfile.TemporaryDirectory()
        try:
            with mock.patch.dict(os.environ, {"QSA_PROVIDER": "gateway"}, clear=False):
                with mock.patch.object(provider, "get_llm",
                                       side_effect=[fast, strong]):
                    engine = provider.decision_llm(run_log=None)
                    usage_path = Path(tmp.name) / "work" / "usage.jsonl"
                    ledger = usage_mod.UsageLedger(engine, usage_path)
                    raw = ledger.complete("judge prompt", "metrics")
                    result = llm_mod.extract_json(raw)

            self.assertEqual(result["answer"], "yes")
            self.assertEqual(result["reason"], "strong")
            self.assertEqual(fast.calls, 2)
            self.assertEqual(strong.calls, 1)
            self.assertEqual(engine.escalations, 1)

            # one usage row, escalated=true, carrying the STRONG call's usage
            rows = [json.loads(l) for l in usage_path.read_text().splitlines()
                    if l.strip()]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["escalated"])
            self.assertEqual(rows[0]["layer"], "strong")
            self.assertEqual(rows[0]["model"], "strong-model")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
