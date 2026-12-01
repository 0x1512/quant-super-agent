"""Matrix #10 (§2.4 escalation rule) — the Phase 2 gate audit
(qsa-v030-phase2-gate-20261201.md, C-2) found the escalation rule with
ZERO implementation and ZERO tests: FAST answers twice with a format
failure → the call escalates to STRONG exactly once, and the usage
ledger row carries ``escalated=true``. No escalation loop.

All offline (red line 3): format failures are canned text with no JSON
object; every tier is a scripted queue; the ledger lands in a tmp dir.
NEW file (red line 2) — note the matrix mapping correction: #10 is the
ESCALATION item (the M3 worklog line that called the usage ledger
"#10" was a mislabel; the ledger belongs to #9's 记账 face and the
escalation rule to #10, per design matrix §5).
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from qsa.llm import BaseLLM, EscalatingLLM, LLMError
from qsa.usage import USAGE_FILENAME, open_usage

GOOD = '{"answer": "yes", "reason": "parses fine"}'
BAD = "sorry, no object here"


class _Tier(BaseLLM):
    """A scripted per-tier queue that can also carry a canned usage
    payload (None = the adapter reported no usage for the call)."""

    name = "tier"

    def __init__(self, layer: str, responses: list[str],
                 usage: dict | None = None) -> None:
        super().__init__(None)
        self.layer = layer
        self.model = f"fake-{layer}"
        self.responses = list(responses)
        self.usage_template = usage
        self.calls = 0

    def _complete(self, system: str, user: str) -> str:
        self.calls += 1
        if not self.responses:
            raise LLMError(f"{self.layer} queue exhausted")
        out = self.responses.pop(0)
        self.last_usage = (dict(self.usage_template)
                           if self.usage_template else None)
        return out


class EscalationCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.work = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def pair(self, fast: list[str], strong: list[str], **kw):
        f, s = _Tier("fast", fast), _Tier("strong", strong)
        return f, s, EscalatingLLM(f, s, **kw)


class TestEscalationRule(EscalationCase):                        # matrix #10

    def test_fast_answer_parses_no_escalation(self):
        f, s, w = self.pair([GOOD], [GOOD])
        self.assertEqual(w.complete("sys", "user"), GOOD)
        self.assertEqual((f.calls, s.calls), (1, 0))    # STRONG untouched
        self.assertEqual(w.escalations, 0)
        self.assertFalse(w.last_usage["escalated"])
        self.assertEqual(w.last_usage["layer"], "fast")

    def test_one_format_failure_then_fast_ok_no_escalation(self):
        f, s, w = self.pair([BAD, GOOD], [GOOD])
        self.assertEqual(w.complete("sys", "user"), GOOD)
        self.assertEqual(f.calls, 2)                    # retry, not escalate
        self.assertEqual(s.calls, 0)
        self.assertEqual(w.escalations, 0)
        self.assertFalse(w.last_usage["escalated"])

    def test_two_consecutive_format_failures_escalate_once(self):
        f, s, w = self.pair([BAD, BAD, GOOD], [GOOD])
        self.assertEqual(w.complete("sys", "user"), GOOD)
        self.assertEqual(f.calls, 2)     # exactly two FAST attempts —
        self.assertEqual(f.responses, [GOOD])  # the third is never taken
        self.assertEqual((s.calls, w.escalations), (1, 1))
        # the row carries the STRONG tier: those are the tokens spent
        self.assertEqual(w.last_usage["layer"], "strong")
        self.assertEqual(w.last_usage["model"], "fake-strong")
        self.assertTrue(w.last_usage["escalated"])

    def test_strong_format_failure_ends_the_call_no_loop(self):
        f, s, w = self.pair([BAD, BAD], [BAD, GOOD])
        with self.assertRaises(LLMError):
            w.complete("sys", "user")
        self.assertEqual(s.calls, 1)   # consulted ONCE — never a loop
        self.assertEqual(s.responses, [GOOD])  # its 2nd answer untaken
        self.assertIsNone(w.last_usage)        # errored call: no usage

    def test_transport_error_is_not_escalated(self):
        f = _Tier("fast", [])
        f.responses = []                        # _complete raises exhausted
        s = _Tier("strong", [GOOD])
        w = EscalatingLLM(f, s)
        with self.assertRaises(LLMError):
            w.complete("sys", "user")
        self.assertEqual((f.calls, s.calls), (1, 0))
        self.assertEqual(w.escalations, 0)     # transport ≠ format (§2.4)

    def test_complete_json_returns_parsed_object(self):
        f, s, w = self.pair([BAD, BAD], [GOOD])
        obj = w.complete_json("sys", "user")
        self.assertEqual(obj, {"answer": "yes", "reason": "parses fine"})
        self.assertEqual(w.escalations, 1)

    def test_max_failures_below_one_rejected(self):
        f, s = _Tier("fast", []), _Tier("strong", [])
        with self.assertRaises(ValueError):
            EscalatingLLM(f, s, max_fast_format_failures=0)


class TestEscalationLedger(EscalationCase):
    """The §2.3 schema field: escalated lands in usage.jsonl."""

    def test_escalated_call_rows_strong_tier_with_flag_true(self):
        f = _Tier("fast", [BAD, BAD],
                  {"layer": "fast", "model": "fake-fast",
                   "prompt_tokens": 10, "completion_tokens": 2,
                   "latency_s": 0.1})
        s = _Tier("strong", [GOOD])            # strong reports NO usage
        w = EscalatingLLM(f, s)
        ledger = open_usage(w, self.work, worker="w1", order_id="o1")
        ledger.complete("sys", "user")
        row = json.loads((self.work / "work" / USAGE_FILENAME)
                         .read_text().splitlines()[0])
        self.assertTrue(row["escalated"])
        self.assertEqual(row["layer"], "strong")
        self.assertEqual(row["model"], "fake-strong")
        self.assertEqual(row["worker"], "w1")
        # the FAST attempts' abandoned usage is NOT merged in — the
        # row is the answering call, escalated marks the extra spend
        self.assertIsNone(row["prompt_tokens"])

    def test_plain_call_rows_flag_false(self):
        f = _Tier("fast", [GOOD],
                  {"layer": "fast", "model": "fake-fast",
                   "prompt_tokens": 7, "completion_tokens": 3,
                   "latency_s": 0.2})
        w = EscalatingLLM(f, _Tier("strong", [GOOD]))
        ledger = open_usage(w, self.work)
        ledger.complete("sys", "user")
        row = json.loads((self.work / "work" / USAGE_FILENAME)
                         .read_text().splitlines()[0])
        self.assertFalse(row["escalated"])
        self.assertEqual(row["prompt_tokens"], 7)
        self.assertEqual(row["layer"], "fast")


if __name__ == "__main__":
    unittest.main()
