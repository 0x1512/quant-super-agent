"""§2.3 cost accounting — QSA_PRICE_TABLE → per-call ``cost_usd``.

The Phase 2 gate audit (qsa-v030-phase2-gate-20261201.md, C-2) found
the price-table face with ZERO implementation and ZERO tests. The
contract (design §2.3 / OQ-8): the table comes from ``QSA_PRICE_TABLE``
(a JSON file path, ``{"<model>": {"in_per_1k": x, "out_per_1k": y}}``);
unconfigured → every ``cost_usd`` is null and the report says 价格表未
配置，成本不估 — **a missing price is recorded as null, never invented**
(the usage.jsonl 口径: same treatment as tokens the endpoint never sent).

All offline: canned usage payloads, tmp-dir tables, monkeypatched env.
NEW file (red line 2).
"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from qsa.llm import BaseLLM, LLMError
from qsa.usage import (PRICE_TABLE_ENV, USAGE_FILENAME, cost_usd_for,
                       load_price_table, open_usage, price_for, sum_usage)

TABLE = {"flash": {"in_per_1k": 0.5, "out_per_1k": 1.5},
         "deep": {"in_per_1k": 1.0, "out_per_1k": 3.0}}


class _FakeLLM(BaseLLM):
    name = "fake"

    def __init__(self, usage: dict) -> None:
        super().__init__(None)
        self.layer = "fast"
        self.model = str(usage.get("model", "fake"))
        self.usage_template = usage

    def _complete(self, system: str, user: str) -> str:
        self.last_usage = dict(self.usage_template)
        return "ok"


class PriceCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self._env = os.environ.get(PRICE_TABLE_ENV)
        os.environ.pop(PRICE_TABLE_ENV, None)

    def tearDown(self) -> None:
        if self._env is not None:
            os.environ[PRICE_TABLE_ENV] = self._env
        else:
            os.environ.pop(PRICE_TABLE_ENV, None)
        self._tmp.cleanup()

    def ledger(self, usage: dict, **kw):
        return open_usage(_FakeLLM(usage), self.work, **kw)

    def rows(self) -> list[dict]:
        text = (self.work / "work" / USAGE_FILENAME).read_text()
        return [json.loads(line) for line in text.splitlines()]


class TestPriceTableLoad(PriceCase):

    def test_load_ok_values_coerced_to_float(self):
        path = self.work / "prices.json"
        path.write_text(json.dumps(
            {"flash": {"in_per_1k": 0.5, "out_per_1k": 2}}))
        table = load_price_table(path)
        self.assertEqual(table["flash"],
                         {"in_per_1k": 0.5, "out_per_1k": 2.0})

    def test_missing_file_fails_loud(self):
        with self.assertRaises(LLMError):
            load_price_table(self.work / "nope.json")

    def test_malformed_json_fails_loud(self):
        path = self.work / "prices.json"
        path.write_text("{not json")
        with self.assertRaises(LLMError):
            load_price_table(path)

    def test_non_object_table_fails_loud(self):
        path = self.work / "prices.json"
        path.write_text("[1, 2]")
        with self.assertRaises(LLMError):
            load_price_table(path)

    def test_entry_missing_keys_fails_loud(self):
        path = self.work / "prices.json"
        path.write_text(json.dumps({"flash": {"in_per_1k": 0.5}}))
        with self.assertRaises(LLMError):
            load_price_table(path)

    def test_negative_price_fails_loud(self):
        path = self.work / "prices.json"
        path.write_text(json.dumps(
            {"flash": {"in_per_1k": -1.0, "out_per_1k": 1.5}}))
        with self.assertRaises(LLMError):
            load_price_table(path)

    def test_non_numeric_price_fails_loud(self):
        path = self.work / "prices.json"
        path.write_text(json.dumps(
            {"flash": {"in_per_1k": "cheap", "out_per_1k": 1.5}}))
        with self.assertRaises(LLMError):
            load_price_table(path)


class TestCostComputation(PriceCase):

    def test_exact_arithmetic_sum_before_divide(self):
        usage = {"model": "flash", "prompt_tokens": 100,
                 "completion_tokens": 20}
        # (100*0.5 + 20*1.5) / 1000 = 0.08 — exact float, not
        # 0.05000000000000001+0.03 drift
        self.assertEqual(cost_usd_for(usage, TABLE), 0.08)

    def test_no_table_is_null(self):
        usage = {"model": "flash", "prompt_tokens": 100,
                 "completion_tokens": 20}
        self.assertIsNone(cost_usd_for(usage, None))
        self.assertIsNone(cost_usd_for(usage, {}))

    def test_model_not_in_table_is_null(self):
        usage = {"model": "mystery", "prompt_tokens": 100,
                 "completion_tokens": 20}
        self.assertIsNone(cost_usd_for(usage, TABLE))
        self.assertIsNone(price_for(TABLE, "mystery"))

    def test_missing_tokens_are_null_never_estimated(self):
        for usage in ({"model": "flash", "prompt_tokens": 100},
                      {"model": "flash", "completion_tokens": 5},
                      {"model": "flash"},
                      {"model": "flash", "prompt_tokens": "100",
                       "completion_tokens": 20}):
            self.assertIsNone(cost_usd_for(usage, TABLE))


class TestLedgerCostRows(PriceCase):

    def test_env_configured_row_carries_exact_cost(self):
        path = self.work / "prices.json"
        path.write_text(json.dumps(TABLE))
        os.environ[PRICE_TABLE_ENV] = str(path)
        self.ledger({"layer": "fast", "model": "flash",
                     "prompt_tokens": 100, "completion_tokens": 20,
                     "latency_s": 0.5}).complete("s", "u")
        row = self.rows()[0]
        self.assertEqual(row["cost_usd"], 0.08)
        self.assertEqual(json.loads(json.dumps(row))["cost_usd"], 0.08)

    def test_env_unset_every_cost_stays_null(self):
        self.ledger({"layer": "fast", "model": "flash",
                     "prompt_tokens": 100, "completion_tokens": 20,
                     "latency_s": 0.5}).complete("s", "u")
        self.assertIsNone(self.rows()[0]["cost_usd"])

    def test_explicit_table_argument_wins_without_env(self):
        self.ledger({"layer": "fast", "model": "deep",
                     "prompt_tokens": 1000, "completion_tokens": 100},
                    price_table=TABLE).complete("s", "u")
        self.assertEqual(self.rows()[0]["cost_usd"], 1.3)  # (1 + 0.3)

    def test_unlisted_model_cost_null_with_table_present(self):
        self.ledger({"layer": "fast", "model": "mystery",
                     "prompt_tokens": 100, "completion_tokens": 20},
                    price_table=TABLE).complete("s", "u")
        self.assertIsNone(self.rows()[0]["cost_usd"])

    def test_broken_env_path_fails_loud_at_construction(self):
        os.environ[PRICE_TABLE_ENV] = str(self.work / "nope.json")
        with self.assertRaises(LLMError):
            self.ledger({"layer": "fast", "model": "flash"})


class TestSumUsageCost(PriceCase):

    def test_known_costs_sum_unknown_counted_separately(self):
        ledger = self.ledger({"layer": "fast", "model": "flash",
                              "prompt_tokens": 100, "completion_tokens": 20},
                             price_table=TABLE)
        ledger.complete("s", "u")
        ledger.llm.usage_template = {"layer": "strong", "model": "deep",
                                     "prompt_tokens": 1000,
                                     "completion_tokens": 100}
        ledger.complete("s", "u")            # deep is priced → 1.3
        ledger.llm.usage_template = {"layer": "fast", "model": "mystery",
                                     "prompt_tokens": 5,
                                     "completion_tokens": 5}
        ledger.complete("s", "u")            # unlisted → null
        summary = sum_usage(self.work / "work" / USAGE_FILENAME)
        self.assertAlmostEqual(summary["layers"]["fast"]["cost_usd"],
                               0.08, places=12)
        self.assertEqual(summary["layers"]["fast"]["cost_null_rows"], 1)
        self.assertEqual(summary["layers"]["strong"]["cost_usd"], 1.3)
        self.assertEqual(summary["layers"]["strong"]["cost_null_rows"], 0)

    def test_no_table_costs_all_unknown_not_zero_spend(self):
        ledger = self.ledger({"layer": "fast", "model": "flash",
                              "prompt_tokens": 100, "completion_tokens": 20})
        ledger.complete("s", "u")
        summary = sum_usage(self.work / "work" / USAGE_FILENAME)
        self.assertEqual(summary["layers"]["fast"]["cost_usd"], 0.0)
        self.assertEqual(summary["layers"]["fast"]["cost_null_rows"], 1)

    def test_pre_cost_ledger_rows_count_as_unknown(self):
        # a usage.jsonl written before the cost face existed (no
        # cost_usd key at all) aggregates cleanly — additive evolution
        path = self.work / "work" / USAGE_FILENAME
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(
            {"layer": "fast", "model": "flash", "total_tokens": 9}) + "\n")
        summary = sum_usage(path)
        self.assertEqual(summary["layers"]["fast"]["cost_null_rows"], 1)
        self.assertEqual(summary["layers"]["fast"]["total_tokens"], 9)

    def test_escalated_calls_counted_per_layer(self):
        ledger = self.ledger({"layer": "strong", "model": "deep",
                              "prompt_tokens": 10, "completion_tokens": 10,
                              "escalated": True}, price_table=TABLE)
        ledger.complete("s", "u")
        summary = sum_usage(self.work / "work" / USAGE_FILENAME)
        self.assertEqual(summary["layers"]["strong"]["escalated"], 1)


if __name__ == "__main__":
    unittest.main()
