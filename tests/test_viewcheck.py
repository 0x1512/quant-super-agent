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


# ---- v1.1 CROSS-side: spec path / conditioning / intraday target ---------

import random  # noqa: E402
import shutil  # noqa: E402
from datetime import date, datetime, timedelta  # noqa: E402

from qsa import deflation, engine, replication  # noqa: E402
from qsa.ingest import ingest_csv  # noqa: E402
from qsa.sandbox import run_factor  # noqa: E402
from qsa.snapshot import sha256_bytes  # noqa: E402

_CROSS_TICKERS = [f"0000{n:02d}.SZ" for n in range(1, 13)]
_ADMISSION = {"required_metrics": ["rankic_mean", "rankic_tstat", "n_dates",
                                   "coverage"],
              "thresholds": {"rankic_mean": {"op": ">=", "value": -10.0}},
              "min_observations": 5}


_CROSS_END = "20220630"   # month-aligned window (the TOM mask refuses a
                          # partial month — the strict registered behavior)


def _business_days(start: str, end: str) -> list[str]:
    # compact dates need strptime: fromisoformat gains YYYYMMDD support
    # only in 3.11+, but the CI matrix floor is 3.10
    d, out = datetime.strptime(start, "%Y%m%d").date(), []
    while True:
        if d.weekday() < 5:
            out.append(d.isoformat().replace("-", ""))
        if d.isoformat().replace("-", "") >= end:
            break
        d += timedelta(days=1)
    return out


class CrossWorld:
    """A tiny deterministic panel world with open/volume columns and the
    two pinned meta files (monthly caps + extra high panel) — the minimum
    the CROSS routes read. Ticker 0 rises monotonically (its high sits just
    below close, so the last day engineers a breakout + volume surge);
    ticker 1 falls monotonically above its high (never breaks out)."""

    def __init__(self, root: Path, open_shift: float | None = None):
        self.dir = root
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dates = _business_days("20220103", _CROSS_END)
        rng = random.Random(20261203)
        closes: dict[str, dict[str, float]] = {tk: {} for tk in _CROSS_TICKERS}
        opens: dict[str, dict[str, float]] = {tk: {} for tk in _CROSS_TICKERS}
        vols: dict[str, dict[str, float]] = {tk: {} for tk in _CROSS_TICKERS}
        for j, tk in enumerate(_CROSS_TICKERS):
            p = 20.0
            for pos, d in enumerate(self.dates):
                prev = p
                if j == 0:
                    p *= 1.005       # monotone up: guaranteed breakouts
                elif j == 1:
                    p *= 0.995       # monotone down: never breaks out
                else:
                    p *= 1.0 + rng.uniform(-0.02, 0.02)
                o = prev * (1.0 + rng.uniform(-0.01, 0.01))
                closes[tk][d] = round(p, 4)
                opens[tk][d] = round(o, 4)
                v = 1_000_000 * (1 + rng.uniform(-0.3, 0.3))
                if j in (2, 3) and pos % 9 == j + 2:  # engineered surge days
                    v = 4_000_000.0
                vols[tk][d] = round(v)
        if open_shift is not None:
            # perturb one open: the R3 intraday target plane must notice
            d0 = self.dates[len(self.dates) // 2]
            opens[_CROSS_TICKERS[0]][d0] = round(
                opens[_CROSS_TICKERS[0]][d0] * (1.0 + open_shift), 4)
        # engineer the volume surge on ticker 0's final day (before ingest)
        last, prior = self.dates[-1], self.dates[-21:-1]
        vols[_CROSS_TICKERS[0]][last] = round(
            2.5 * sum(vols[_CROSS_TICKERS[0]][d] for d in prior) / 20)
        rows: list[str] = ["date,ticker,close,open,volume"]
        for d in self.dates:
            for tk in _CROSS_TICKERS:
                rows.append(f"{d},{tk},{closes[tk][d]:.4f},"
                            f"{opens[tk][d]:.4f},{vols[tk][d]}")
        panel = self.dir / "panel.csv"
        panel.write_text("\n".join(rows) + "\n", encoding="utf-8")

        meta = self.dir / "meta"
        meta.mkdir(exist_ok=True)
        months = sorted({d[:6] for d in self.dates})
        cap_rows = ["month,ticker,cap_proxy"]
        for m in months:
            for tk in _CROSS_TICKERS:
                cap_rows.append(f"{m},{tk},{100 + rng.uniform(0, 50):.2f}")
        (meta / "monthly_caps.csv").write_text("\n".join(cap_rows) + "\n",
                                               encoding="utf-8")
        # extra panel: high sits just BELOW ticker 0's close (breakouts),
        # just ABOVE ticker 1's (never breaks out), and a hair below the
        # rest (a rising day breaks out) — pinned like every meta file
        extra_rows = ["date,ticker,high"]
        for d in self.dates:
            for j, tk in enumerate(_CROSS_TICKERS):
                f = 0.999 if j == 0 else (1.001 if j == 1 else 0.9995)
                extra_rows.append(f"{d},{tk},{closes[tk][d] * f:.4f}")
        (meta / "extra_panel.csv").write_text("\n".join(extra_rows) + "\n",
                                              encoding="utf-8")

        self.snap = self.dir / "snap"
        ingest_csv(panel, self.snap, volume_col="volume", open_col="open",
                   snapshot_id="cross-test-world", meta_dir=meta)
        from qsa import snapshot as _snap
        self.manifest_hash = _snap.fingerprint(self.snap).manifest_hash

    def h_card(self, hyp_id: str = "H-0001", factor_code: str = "",
               evaluator: str = "engine.evaluate_signal",
               window: str | None = None) -> dict:
        return {
            "schema": "hypothesis", "hyp_id": hyp_id,
            "mechanism": "cross-route test card",
            "falsifiable_condition": "rankic_mean <= 0",
            "admission": dict(_ADMISSION),
            "window": window or f"{self.dates[0]}:{self.dates[-1]}",
            "family": "viewcheck", "ttl_days": 3650,
            "status": "registered",
            "created_at": "2026-12-02",
            "view": {"direction": "pos",
                     "feasibility": {"evaluator": evaluator}},
            "factor_code": factor_code,
        }

    def registry(self, name: str = "registry.jsonl",
                 h: dict | None = None) -> Path:
        p = self.dir / name
        reg = Registry.open(p)
        reg.register_hypothesis(h or self.h_card())
        return p


TOM_CODE = ("tom_flag = is_last_k_trading_days_of_month(k=5)\n"
            "tom_prem_i = mean(ret_i | tom_flag, lookback_months=12) - "
            "mean(ret_i | not tom_flag, lookback_months=12)\n"
            "factor = tom_prem_i  # evaluated on TOM days only "
            "(conditioned subsample)")
CAP_CODE = ("factor_i = ln(cap_proxy_month(i))  # merge-as-of monthly meta; "
            "large cap -> low return (neg)")
EXT_CODE = ("breakout_i = close_i > rolling_max(high_i, lookback=20)\n"
            "vol_surge_i = volume_i >= 2 * rolling_mean(volume_i, "
            "lookback=20)\n"
            "factor = breakout_i & vol_surge_i  # EXT: uses extra.high; "
            "direction=pos")
INTRA_CODE = ("overnight_i = open_i / close_i.prev - 1\n"
              "factor = rolling_mean(overnight_i, lookback=21, lag=1)   "
              "# t-1 overnight avg -> t intraday\n"
              "target  = close_i / open_i - 1              "
              "# intraday return of day t")

# Executable implementations (what an E card carries and the gate reruns;
# shortened lookbacks keep the tiny world fast — the gate's recompute uses
# the same code, so equivalence holds mechanically).

EXEC_TOM_CODE = '''def factor(closes, tickers, dates, i):
    out = {}
    k = 5
    lookback = 60
    past = dates[:i]
    if len(past) < lookback + 1:
        return {}
    win = past[-(lookback + 1):]
    groups = []
    cur = ""
    for pos, d in enumerate(win):
        m = d[:6]
        if m != cur:
            groups.append([pos])
            cur = m
        else:
            groups[-1].append(pos)
    is_tom = {}
    for grp in groups:
        start_pos = grp[0]
        if len(grp) > k:
            start_pos = grp[len(grp) - k]
        for pos in grp:
            if pos >= start_pos:
                is_tom[pos] = True
            else:
                is_tom[pos] = False
    for tk in tickers:
        row = closes.get(tk, {})
        tom_r, oth_r = [], []
        for pos in range(1, len(win)):
            a = row.get(win[pos - 1])
            b = row.get(win[pos])
            if a and b and a > 0:
                r = b / a - 1.0
                if is_tom[pos]:
                    tom_r.append(r)
                else:
                    oth_r.append(r)
        if tom_r and oth_r:
            out[tk] = sum(tom_r) / len(tom_r) - sum(oth_r) / len(oth_r)
    return out
'''

EXEC_INTRA_CODE = '''def factor(closes, opens, volumes, tickers, dates, i):
    out = {}
    lookback = 10
    past = dates[:i]
    if len(past) < lookback + 1:
        return {}
    win = past[-(lookback + 1):]
    for tk in tickers:
        cl, op = closes.get(tk, {}), opens.get(tk, {})
        nights = []
        for pos in range(1, len(win)):
            c_prev = cl.get(win[pos - 1])
            o = op.get(win[pos])
            if c_prev and o and c_prev > 0:
                nights.append(o / c_prev - 1.0)
        if len(nights) == lookback:
            out[tk] = sum(nights) / lookback
    return out
'''


class TestCrossSpecParsing(unittest.TestCase):
    def test_routes_parse_off_the_face(self):
        cases = [
            (TOM_CODE, "engine.evaluate_signal (conditioned subsample)",
             {"conditioning": {"kind": "tom", "k": 5}, "target": None,
              "factor_spec": None}),
            ("mon_ret_i = mean(ret_i | weekday==Mon, lookback_weeks=52)\n"
             "factor = mon_ret_i  # evaluated on Mondays only "
             "(conditioned subsample)",
             "engine.evaluate_signal (Monday conditioned subsample)",
             {"conditioning": {"kind": "weekday", "day": "Mon"},
              "target": None, "factor_spec": None}),
            (CAP_CODE, "engine.evaluate_signal",
             {"conditioning": None, "target": None,
              "factor_spec": {"kind": "engine_cap_proxy",
                              "transform": viewcheck._CAP_TRANSFORM}}),
            (EXT_CODE, "engine.evaluate_signal",
             {"conditioning": None, "target": None,
              "factor_spec": {"kind": "engine_ext_breakout",
                              "transform": "close>rolling_max(high,20) & "
                                           "volume>=2*rolling_mean("
                                           "volume,20)",
                              "lookback": 20, "volume_lookback": 20}}),
            (INTRA_CODE, "engine.evaluate_signal",
             {"conditioning": None,
              "target": {"kind": "intraday", "expr": "close/open-1"},
              "factor_spec": None}),
        ]
        for code, evaluator, want in cases:
            h = {"view": {"direction": "pos",
                          "feasibility": {"evaluator": evaluator}},
                 "factor_code": code}
            got = viewcheck.parse_cross_spec(h)
            for key in ("conditioning", "target", "factor_spec"):
                self.assertEqual(got[key], want[key], (key, code[:40]))

    def test_two_conditioning_rules_refused(self):
        h = {"view": {"direction": "pos", "feasibility": {"evaluator": "x"}},
             "factor_code": "a = is_last_k_trading_days_of_month(k=5)\n"
                            "b = weekday==Mon"}
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_cross_spec(h)

    def test_conditioning_without_declared_subsample_refused(self):
        h = {"view": {"direction": "pos",
                      "feasibility": {"evaluator": "engine.evaluate_signal"}},
             "factor_code": TOM_CODE}
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_cross_spec(h)

    def test_declared_subsample_without_rule_refused(self):
        h = {"view": {"direction": "pos", "feasibility": {"evaluator":
                                 "engine.evaluate_signal (conditioned "
                                 "subsample)"}},
             "factor_code": "factor = mom_i"}
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_cross_spec(h)

    def test_cap_spec_without_merge_note_refused(self):
        h = {"view": {"direction": "pos",
                      "feasibility": {"evaluator": "engine.evaluate_signal"}},
             "factor_code": "factor_i = ln(cap_proxy_month(i))  # big"}
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_cross_spec(h)

    def test_half_declared_ext_refused(self):
        h = {"view": {"direction": "pos",
                      "feasibility": {"evaluator": "engine.evaluate_signal"}},
             "factor_code": "breakout_i = close_i > rolling_max(high_i, "
                            "lookback=20)\nfactor = breakout_i  # EXT: "
                            "uses extra.high"}
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_cross_spec(h)

    def test_series_grammar_cards_parse_to_empty(self):
        h = {"view": {"direction": {"sign": "pos", "signal": "x(t-1)",
                                    "target": "y(t)"}},
             "factor_code": None}
        got = viewcheck.parse_cross_spec(h)
        self.assertEqual(got, {"conditioning": None, "target": None,
                               "factor_spec": None})


class TestConditionMask(unittest.TestCase):
    def test_tom_mask_is_last_k_of_each_month(self):
        dates = _business_days("20220103", "20220630")
        mask = viewcheck._condition_mask(dates, {"kind": "tom", "k": 5})
        by_month: dict[str, list[str]] = {}
        for d in dates:
            by_month.setdefault(d[:6], []).append(d)
        for m, ds in by_month.items():
            self.assertEqual({d for d in ds if d in mask},
                             set(ds[-5:]), m)
        self.assertTrue(mask)

    def test_weekday_mask_matches_calendar(self):
        dates = _business_days("20220103", "20220630")
        mask = viewcheck._condition_mask(dates, {"kind": "weekday",
                                                 "day": "Mon"})
        for d in dates:
            want = date(int(d[:4]), int(d[4:6]),
                        int(d[6:])).weekday() == 0
            self.assertEqual(d in mask, want, d)

    def test_unknown_kind_refused(self):
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck._condition_mask(["20220103"], {"kind": "phase_of_moon"})

    def test_short_month_refused(self):
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck._condition_mask(["20220103", "20220104"],
                                      {"kind": "tom", "k": 5})


class TestEvaluateCross(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.w = CrossWorld(Path(cls.tmp.name) / "w")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_conditioned_metrics_live_inside_subsample(self):
        # ruling #4: n_dates counts ONLY the masked days
        w, h = self.w, self.w.h_card(factor_code=TOM_CODE,
                                     evaluator="engine.evaluate_signal "
                                               "(conditioned subsample)")
        frame = engine.load_frame(w.snap, h["window"])
        mask = viewcheck._condition_mask(frame.dates,
                                         {"kind": "tom", "k": 5})
        signal = {tk: {d: float(j) for d in frame.dates if d in mask}
                  for j, tk in enumerate(frame.tickers)}
        ev = viewcheck.evaluate_cross(frame, signal,
                                      {"conditioning": {"kind": "tom",
                                                        "k": 5},
                                       "target": None})
        self.assertEqual(set(ev["metrics"]), {"rankic_mean", "rankic_tstat",
                                              "n_dates", "coverage"})
        # every masked day is scored except the window's final day (whose
        # close-to-close target does not exist yet)
        self.assertEqual(ev["metrics"]["n_dates"], len(mask) - 1)
        # the conditioning block carries one segment per month
        self.assertEqual(len(ev["conditioning"]["segments"]),
                         len({d[:6] for d in mask}))

    def test_intraday_target_reads_opens(self):
        # R3: the target plane is live — perturbing ONE open must change
        # that month's target digest (a silent close-to-close downgrade
        # would leave every digest untouched)
        digests = []
        for shift in (None, 0.05):
            if shift is None:
                w = self.w
            else:
                w = CrossWorld(Path(self.tmp.name) / f"w{shift}",
                               open_shift=shift)
            h = w.h_card(factor_code=INTRA_CODE)
            frame = engine.load_frame(w.snap, h["window"])
            signal = {tk: {d: float(j) for d in frame.dates}
                      for j, tk in enumerate(frame.tickers)}
            ev = viewcheck.evaluate_cross(
                frame, signal,
                {"conditioning": None,
                 "target": {"kind": "intraday", "expr": "close/open-1"}})
            segs = {s["month"]: s["digest"] for s in ev["target"]["segments"]}
            digests.append(segs)
        perturbed_month = self.w.dates[len(self.w.dates) // 2][:6]
        self.assertNotEqual(digests[0][perturbed_month],
                            digests[1][perturbed_month])

    def test_dual_implementation_refuses_disagreement(self):
        w, h = self.w, self.w.h_card(factor_code=INTRA_CODE)
        frame = engine.load_frame(w.snap, h["window"])
        signal = {tk: {d: float(j) for d in frame.dates}
                  for j, tk in enumerate(frame.tickers)}
        saved = engine.spearman
        engine.spearman = lambda a, b: 0.5  # implementation A lies
        try:
            with self.assertRaises(viewcheck.ViewcheckError):
                viewcheck.evaluate_cross(
                    frame, signal,
                    {"conditioning": None,
                     "target": {"kind": "intraday",
                                "expr": "close/open-1"}})
        finally:
            engine.spearman = saved


class TestSpecPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.w = CrossWorld(Path(cls.tmp.name) / "w")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_cap_signal_is_ln_of_pinned_caps(self):
        import math
        w = self.w
        h = w.h_card(factor_code=CAP_CODE)
        spec = viewcheck.parse_cross_spec(h)["factor_spec"]
        frame = engine.load_frame(w.snap, h["window"])
        signal, segments = viewcheck.build_spec_signal(w.snap, spec, frame)
        caps = replication.load_monthly_meta(w.snap)["caps"]
        d0 = frame.dates[10]
        for tk in frame.tickers[:3]:
            self.assertAlmostEqual(signal[tk][d0],
                                   math.log(caps[d0[:6]][tk]), places=9)
        self.assertEqual(len(segments), len({d[:6] for d in frame.dates}))

    def test_ext_flag_engineers_breakout_and_surge(self):
        w = self.w
        h = w.h_card(factor_code=EXT_CODE)
        spec = viewcheck.parse_cross_spec(h)["factor_spec"]
        frame = engine.load_frame(w.snap, h["window"])
        signal, _ = viewcheck.build_spec_signal(w.snap, spec, frame)
        last = frame.dates[-1]
        self.assertEqual(signal[_CROSS_TICKERS[0]][last], 1.0)
        self.assertEqual(signal[_CROSS_TICKERS[1]][last], 0.0)

    def test_unpinned_extra_panel_refused(self):
        # a snapshot whose manifest does not pin meta/extra_panel.csv is
        # refused by name even when the file sits on disk — the EXT path
        # reads only pinned meta
        bare = CrossWorld(Path(self.tmp.name) / "w3")
        ingest_csv(bare.dir / "panel.csv",
                   Path(self.tmp.name) / "snap_bare",
                   volume_col="volume", open_col="open",
                   snapshot_id="unpinned-world")
        (Path(self.tmp.name) / "snap_bare" / "meta").mkdir(exist_ok=True)
        shutil.copyfile(bare.snap / "meta" / "extra_panel.csv",
                        Path(self.tmp.name) / "snap_bare" / "meta"
                        / "extra_panel.csv")
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.load_extra_highs(
                Path(self.tmp.name) / "snap_bare")


class TestGateCrossBranch(unittest.TestCase):
    """The gate's cross branch: honest cards merge, both mandated
    fabrications (R2 signal segment / R3 target segment) are rejected by
    name, and semantics swaps are named."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.w = CrossWorld(Path(cls.tmp.name) / "w")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _gated(self, h, e):
        hp = self.w.dir / f"{h['hyp_id']}.json"
        ep = self.w.dir / f"{h['hyp_id']}-e.json"
        hp.write_text(json.dumps(h, indent=2) + "\n")
        ep.write_text(json.dumps(e, indent=2) + "\n")
        return gate(hp, ep, self.w.snap,
                    registry_path=self.w.registry(f"r-{h['hyp_id']}.jsonl", h))

    def _cross_e(self, h, code, n_trials=1):
        full = engine.load_frame(self.w.snap)
        signal = run_factor(code, full.closes, full.tickers, full.dates,
                            full.volumes, full.opens)
        cb = viewcheck.cross_block(self.w.snap, h, signal)
        e = {"schema": "experiment_result", "exp_id": "E-0001",
             "hyp_id": h["hyp_id"], "window": h["window"],
             "snapshot_hash": self.w.manifest_hash,
             "engine": viewcheck.CROSS_EVAL_ID,
             "factor_code": code,
             "factor_code_sha256": sha256_bytes(code.encode("utf-8")),
             "metrics": dict(cb["summary"]), "cross_block": cb,
             "settled_at": "2026-06-30"}
        e["verdict"], _ = deflation.deflated_evaluate(h["admission"],
                                                      e["metrics"], n_trials)
        return e

    def test_conditioned_honest_card_merges(self):
        h = self.w.h_card(hyp_id="H-2001", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        ok, errs = self._gated(h, self._cross_e(h, EXEC_TOM_CODE))
        self.assertTrue(ok, errs)

    def test_intraday_honest_card_merges(self):
        h = self.w.h_card(hyp_id="H-2002", factor_code=INTRA_CODE)
        ok, errs = self._gated(h, self._cross_e(h, EXEC_INTRA_CODE))
        self.assertTrue(ok, errs)

    def test_r2_signal_segment_tamper_rejected(self):
        # negative control (R2): one flipped segment digest is a phantom
        # segment — the gate must name the section
        h = self.w.h_card(hyp_id="H-2003", factor_code=CAP_CODE)
        e = self._spec_e(h)
        segs = e["cross_block"]["signal_segments"]
        segs[0]["digest"] = "0" * 64
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("signal_segments" in x for x in errs), errs)

    def test_r3_target_segment_tamper_rejected(self):
        # negative control (R3): a doctored intraday target segment must
        # not survive the gate
        h = self.w.h_card(hyp_id="H-2004", factor_code=INTRA_CODE)
        e = self._cross_e(h, EXEC_INTRA_CODE)
        segs = e["cross_block"]["target"]["segments"]
        segs[0]["digest"] = "f" * 64
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("E.cross_block.target" in x for x in errs), errs)

    def test_metrics_summary_two_stories_refused(self):
        h = self.w.h_card(hyp_id="H-2005", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["metrics"]["rankic_mean"] += 0.5
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("two stories" in x for x in errs), errs)

    def test_engine_pin_refused_on_cross_card(self):
        h = self.w.h_card(hyp_id="H-2006", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["engine"] = engine.EVAL_ID
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("E.engine" in x for x in errs), errs)

    def test_conditioned_route_without_code_refused(self):
        h = self.w.h_card(hyp_id="H-2007", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        e = self._cross_e(h, EXEC_TOM_CODE)
        del e["factor_code"], e["factor_code_sha256"]
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("no factor_code" in x for x in errs), errs)

    def test_unregistered_semantics_swap_refused(self):
        # a conditioned card whose conditioning block claims k=3 while the
        # face says k=5 — the recomputed mask cannot match
        h = self.w.h_card(hyp_id="H-2008", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["cross_block"]["conditioning"]["k"] = 3
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("conditioning" in x for x in errs), errs)

    # -- R2 spec path (no code travels) ------------------------------------

    def _spec_e(self, h):
        cb = viewcheck.cross_block(self.w.snap, h)
        e = {"schema": "experiment_result", "exp_id": "E-0002",
             "hyp_id": h["hyp_id"], "window": h["window"],
             "snapshot_hash": self.w.manifest_hash,
             "engine": viewcheck.CROSS_EVAL_ID,
             "metrics": dict(cb["summary"]), "cross_block": cb,
             "settled_at": "2026-06-30"}
        e["verdict"], _ = deflation.deflated_evaluate(h["admission"],
                                                      e["metrics"], 1)
        return e

    def test_spec_honest_card_merges_without_code(self):
        h = self.w.h_card(hyp_id="H-2009", factor_code=CAP_CODE)
        e = self._spec_e(h)
        self.assertNotIn("factor_code", e)  # R2: no code travels
        ok, errs = self._gated(h, e)
        self.assertTrue(ok, errs)

    def test_ext_spec_honest_card_merges(self):
        h = self.w.h_card(hyp_id="H-2010", factor_code=EXT_CODE)
        ok, errs = self._gated(h, self._spec_e(h))
        self.assertTrue(ok, errs)

    def test_spec_summary_tamper_rejected(self):
        h = self.w.h_card(hyp_id="H-2011", factor_code=CAP_CODE)
        e = self._spec_e(h)
        e["cross_block"]["summary"]["coverage"] += 0.1
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("summary" in x for x in errs), errs)

    def test_verdict_flip_refused(self):
        h = self.w.h_card(hyp_id="H-2012", factor_code=CAP_CODE)
        e = self._spec_e(h)
        e["verdict"] = "pass" if e["verdict"] != "pass" else "fail"
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("E.verdict" in x for x in errs), errs)

    # -- U2 (ruling 2026-12-06): registered standalone bar enters the ------
    # -- family arithmetic at every N (max(standalone, z_N)) ---------------

    def _sig_h(self, hyp_id, bar_line):
        h = self.w.h_card(hyp_id=hyp_id, factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        h["view"] = dict(h["view"])
        h["view"]["significance"] = {
            "standalone_bar": bar_line,
            "family_rule": "Bonferroni floor at N (alpha=0.05, two-sided); "
                           "family bar = max(standalone, z_N)",
        }
        return h

    def test_standalone_bar_registered_spellings_parse(self):
        h0 = self.w.h_card()  # no significance block -> None (scoping)
        self.assertIsNone(viewcheck.parse_standalone_bar(h0))
        self.assertEqual(viewcheck.parse_standalone_bar(self._sig_h(
            "H-2100", "|rankic_tstat| >= 2.0 (baseline)")), 2.0)
        self.assertEqual(viewcheck.parse_standalone_bar(self._sig_h(
            "H-2100", "|rankic_tstat| >= 2.5758 (view-level stricter bar, "
            "x5 correction)")), 2.5758)
        self.assertEqual(viewcheck.parse_standalone_bar(self._sig_h(
            "H-2100", "baseline 2.0 binds only the directional t component "
            "(N5 scoping)")), 2.0)
        with self.assertRaises(viewcheck.ViewcheckError):
            viewcheck.parse_standalone_bar(self._sig_h("H-2100", "t big"))

    def test_standalone_floor_bites_at_n1(self):
        m = {"rankic_mean": 0.5, "rankic_tstat": 1.5, "n_dates": 60,
             "coverage": 0.9}  # threshold (>= -10) passes, |t| < 2.0
        v_plain, _ = deflation.deflated_evaluate(_ADMISSION, m, 1)
        self.assertEqual(v_plain, "pass")  # default: historical behavior
        v_floor, reasons = deflation.deflated_evaluate(
            _ADMISSION, m, 1, standalone_floor=2.0)
        self.assertEqual(v_floor, "fail")
        self.assertTrue(any("standalone floor 2.0" in r for r in reasons))

    def test_gate_applies_registered_bar(self):
        bar = ("|rankic_tstat| >= 4.0 (view-level stricter bar, correction "
               "declared: test)")
        h = self._sig_h("H-2101", bar)
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["exp_id"] = "E-2101"
        t = e["metrics"]["rankic_tstat"]
        self.assertLess(abs(t), 4.0)  # the registered bar actually bites
        # one registration; the same registry gates both verdict claims
        reg = self.w.registry(f"r-{h['hyp_id']}.jsonl", h)
        e_plain = dict(e)
        e_plain["verdict"] = "pass"   # what the arithmetic says without U2
        hp = self.w.dir / f"{h['hyp_id']}.json"
        ep = self.w.dir / f"{h['hyp_id']}-e.json"
        hp.write_text(json.dumps(h, indent=2) + "\n")
        ep.write_text(json.dumps(e_plain, indent=2) + "\n")
        ok, errs = gate(hp, ep, self.w.snap, registry_path=reg)
        self.assertFalse(ok)
        self.assertTrue(any("deflation" in x for x in errs), errs)
        e_floor = dict(e)
        e_floor["verdict"], _ = deflation.deflated_evaluate(
            h["admission"], e["metrics"], 1, standalone_floor=4.0)
        ep.write_text(json.dumps(e_floor, indent=2) + "\n")
        ok, errs = gate(hp, ep, self.w.snap, registry_path=reg)
        self.assertTrue(ok, errs)

    # -- U1 (ruling 2026-12-06): materialized top-level oos_window is ------
    # -- the one-shot settle claim the gate checks like the settle path ----

    def test_gate_oos_window_matches_schedule(self):
        h = self.w.h_card(hyp_id="H-2102", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        h["oos_window"] = "20220101:20220131"
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["exp_id"] = "E-2102"
        e["oos_window"] = h["oos_window"]
        ok, errs = self._gated(h, e)
        self.assertTrue(ok, errs)

    def test_gate_oos_window_swap_refused_by_name(self):
        h = self.w.h_card(hyp_id="H-2103", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        h["oos_window"] = "20220101:20220131"
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["exp_id"] = "E-2103"
        e["oos_window"] = "20220201:20220228"
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("E.oos_window" in x and "swapped" in x
                            for x in errs), errs)

    def test_gate_oos_window_unregistered_slice_refused(self):
        h = self.w.h_card(hyp_id="H-2104", factor_code=TOM_CODE,
                          evaluator="engine.evaluate_signal (conditioned "
                                    "subsample)")
        e = self._cross_e(h, EXEC_TOM_CODE)
        e["exp_id"] = "E-2104"
        e["oos_window"] = "20220101:20220131"  # hypothesis registered none
        ok, errs = self._gated(h, e)
        self.assertFalse(ok)
        self.assertTrue(any("never registered" in x for x in errs), errs)


if __name__ == "__main__":
    unittest.main()
