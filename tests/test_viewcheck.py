"""viewcheck (Scenario B) tests: spec grammar, whitelisted block recompute,
the gate's timeseries branch, the registry window pin, and series ingest.

All worlds are the seeded synthetic TS world (fib.make_ts_world) or tiny
hand-built fixtures — deterministic, offline, byte-stable.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from qsa import viewcheck
from qsa.fib import make_ts_world
from qsa.ingest import ingest_series_csv
from qsa.registry import Registry
from qsa.verify import gate


class TsWorldBase(unittest.TestCase):
    KIND = "index"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.world = make_ts_world(Path(cls.tmp.name) / "ts", cls.KIND)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()


class TestSpecGrammar(TsWorldBase):
    def test_registered_specs_parse(self):
        spec = viewcheck.parse_spec(self.world.h_card())
        self.assertEqual(spec["label"], "TS-INDEX")
        self.assertEqual(spec["signal_base"], "index_vol")
        self.assertEqual(spec["z_window"], 20)
        self.assertEqual(spec["lag"], 1)
        self.assertEqual(spec["target_horizon"], 10)

    def test_label_data_plane_mismatch_refused(self):
        h = self.world.h_card()
        h["view"] = dict(h["view"])
        h["view"]["direction"] = dict(h["view"]["direction"],
                                      signal="north_money_z20(t-5)")
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_spec(h)

    def test_malformed_target_refused(self):
        h = self.world.h_card()
        h["view"] = dict(h["view"])
        h["view"]["direction"] = dict(h["view"]["direction"],
                                      target="index_ret(t)")
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_spec(h)

    def test_missing_view_block_refused(self):
        h = self.world.h_card()
        del h["view"]
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_spec(h)


class TestEvaluator(TsWorldBase):
    def test_payload_is_deterministic(self):
        h = self.world.h_card()
        a = viewcheck.evaluate_timeseries(self.world.snapshot, h)
        b = viewcheck.evaluate_timeseries(self.world.snapshot, h)
        self.assertEqual(json.dumps(a, sort_keys=True),
                         json.dumps(b, sort_keys=True))

    def test_metric_keys_are_engine_aligned(self):
        metrics = self.world.card["metrics"]
        self.assertEqual(set(metrics), {"rankic_mean", "rankic_tstat",
                                        "n_dates", "coverage"})
        block = self.world.card["timeseries_block"]
        self.assertEqual(block["lag"], 1)
        self.assertEqual(len(block["block_corrs"]), metrics["n_dates"])
        self.assertGreater(metrics["n_dates"], 0)

    def test_block_recompute_matches_payload(self):
        re_block = viewcheck.recompute_timeseries_block(self.world.snapshot,
                                                        self.world.h_card())
        self.assertEqual(re_block, self.world.card["timeseries_block"])


class TestGateTimeseriesBranch(TsWorldBase):
    def gate(self, e):
        h_path = Path(self.world.snapshot).parent / "H.json"
        e_path = h_path.parent / "E.json"
        h_path.write_text(json.dumps(self.world.h_card()))
        e_path.write_text(json.dumps(e))
        return gate(h_path, e_path, self.world.snapshot,
                    registry_path=self.world.registry_path)

    def test_honest_block_merges(self):
        ok, errs = self.gate(self.world.e_card())
        self.assertTrue(ok, errs)

    def test_phantom_block_rejected(self):
        blk = self.world.card["timeseries_block"]
        forged = dict(blk, block_corrs=[
            dict(b, corr_a=b["corr_a"] + 0.01, corr_b=b["corr_b"] + 0.01)
            for b in blk["block_corrs"]])
        ok, errs = self.gate(self.world.e_card(block=forged))
        self.assertFalse(ok)
        self.assertTrue(any("phantom or rescaled" in e for e in errs), errs)

    def test_lag_swap_named(self):
        h3 = self.world.h_card()
        h3["view"] = dict(h3["view"])
        h3["view"]["direction"] = dict(h3["view"]["direction"],
                                       signal="index_vol_z20(t-3)")
        private = viewcheck.evaluate_timeseries(self.world.snapshot, h3)
        blk3 = private["timeseries_block"]
        shipped = dict(blk3, lag=1)   # claims the registered lag
        ok, errs = self.gate(self.world.e_card(metrics=blk3["summary"],
                                               block=shipped,
                                               verdict=blk3["verdict"]))
        self.assertFalse(ok)
        self.assertTrue(any("lag-swap" in e and "lag 3" in e for e in errs),
                        errs)

    def test_lag_field_swap_named(self):
        blk = self.world.card["timeseries_block"]
        shipped = dict(blk, lag=3)
        ok, errs = self.gate(self.world.e_card(block=shipped))
        self.assertFalse(ok)
        self.assertTrue(any("E.timeseries_block.lag" in e for e in errs),
                        errs)

    def test_metrics_block_disagreement_named(self):
        metrics = dict(self.world.card["metrics"], rankic_mean=0.9)
        ok, errs = self.gate(self.world.e_card(metrics=metrics))
        self.assertFalse(ok)
        self.assertTrue(any("two stories" in e for e in errs), errs)


class TestWindowPin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.reg_path = self.root / "registry.jsonl"
        self.reg = Registry.open(self.reg_path)
        self.h = {"schema": "hypothesis", "hyp_id": "H-001",
                  "mechanism": "m", "falsifiable_condition": "ic <= 0",
                  "admission": {"required_metrics": ["rankic_mean"],
                                "thresholds": {"rankic_mean": {"op": ">=",
                                                               "value": 0}}},
                  "window": "20240101:20240301", "family": "t",
                  "ttl_days": 90, "status": "registered",
                  "created_at": "2026-12-02", "oos_window":
                      "20240101:20240301"}
        self.reg.register_hypothesis(self.h)

    def tearDown(self):
        self.tmp.cleanup()

    def test_window_recorded_and_readable(self):
        self.assertEqual(self.reg.hyp_window("H-001"),
                         "20240101:20240301")
        line = json.loads(self.reg_path.read_text().splitlines()[0])
        self.assertEqual(line["window"], "20240101:20240301")

    def test_legacy_line_without_window_skips_pin(self):
        # a pre-pin registry line (exactly the frozen file's shape)
        legacy = self.root / "legacy.jsonl"
        legacy.write_text(json.dumps(
            {"type": "hypothesis", "hyp_id": "H-009", "family": "viewcheck",
             "oos_window": "20260801:20260930", "seq": 1},
            sort_keys=True) + "\n")
        reg = Registry(legacy)
        self.assertIsNone(reg.hyp_window("H-009"))


class TestIngestSeries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        rows = ["date,close,volume", "2024-01-02,3000.1,100",
                "2024-01-03,3001.2,101"]
        self.csv = self.root / "index_daily.csv"
        self.csv.write_text("\n".join(rows) + "\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_column_face_enforced(self):
        bad = self.root / "bad.csv"
        bad.write_text("date,close,volume,turnover\n2024-01-02,1,1,2\n")
        with self.assertRaises(ValueError):
            ingest_series_csv(bad, self.root / "snap", name="index_daily",
                              value_cols=("close", "volume"))

    def test_breakpoint_must_equal_last_date(self):
        with self.assertRaises(ValueError):
            ingest_series_csv(self.csv, self.root / "snap",
                              name="index_daily",
                              value_cols=("close", "volume"),
                              disclosure_breakpoint="2024-01-05")

    def test_series_pinned_in_manifest(self):
        info = ingest_series_csv(self.csv, self.root / "snap",
                                 name="index_daily",
                                 value_cols=("close", "volume"),
                                 units={"close": "points"},
                                 disclosure_breakpoint="2024-01-03")
        man = info.manifest
        self.assertIn("series/index_daily.csv", man["files"])
        self.assertEqual(man["series"], ["index_daily"])
        meta = man["series_meta"]["index_daily"]
        self.assertEqual(meta["as_of"], "20240103")
        self.assertEqual(meta["disclosure_breakpoint"], "20240103")
        self.assertEqual(meta["units"], {"close": "points"})


class TestB9Emitter(TsWorldBase):
    def test_row_is_mechanical(self):
        e = self.world.e_card()
        row = viewcheck.b9_row(self.world.h_card(), e, n_trials=1)
        self.assertEqual(row["verdict"], e["verdict"])
        self.assertEqual(row["mechanical_verdict"],
                         e["timeseries_block"]["verdict"])
        self.assertEqual(row["evidence_chain"]["snapshot_hash"],
                         e["snapshot_hash"])
        # the synthetic world's honest numbers are near zero: the claim
        # fails its own 0.05 bar, so the story break is the bar itself
        self.assertIsNotNone(row["story_break"])

    def test_honest_failure_rate_reports_asis(self):
        rows = [viewcheck.b9_row(self.world.h_card(), self.world.e_card())]
        rate = viewcheck.honest_failure_rate(rows)
        self.assertEqual(rate["n_views"], 1)
        self.assertEqual(rate["fail"] + rate["pass"] +
                         rate["inconclusive"], 1)
        table = viewcheck.render_b9_markdown(rows)
        self.assertIn("|", table)
        self.assertIn(rows[0]["verdict"], table)


if __name__ == "__main__":
    unittest.main()
