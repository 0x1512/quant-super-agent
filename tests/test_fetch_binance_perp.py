"""scripts/fetch_binance_perp.py — matrix #12 (§2.2), network-free.

The fetch/shape SEPARATION is the testable contract: the pure shaping
face (klines_to_rows / funding_to_daily / write_csv) is pinned against
canned fapi payloads — sorting, UTC daily aggregation, canonical
formatting, byte-identical re-runs — while the network face
(fetch_klines / fetch_funding) is deliberately exercised NOWHERE
(CI's zero-outbound red line). Importing the module touches no
network and no third-party dependency (red line 1).
"""
import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

from qsa import ingest

REPO = Path(__file__).resolve().parents[1]

# canned fapi /fapi/v1/klines payload: two 4h bars on 20240101 UTC and
# two on 20240102, deliberately OUT of order to pin the sort
KLINES = [
    # open_time,        open,    high,    low,     close,   vol
    ["1704081600000", "42000.1", "42500", "41800", "42250", "120.5", 0, "0", 0, "0", "0", "0"],
    ["1704067200000", "41000",   "41500", "40900", "41400", "98.25", 0, "0", 0, "0", "0", "0"],
    ["1704168000000", "43000",   "43500", "42800", "43100", "77.1", 0, "0", 0, "0", "0", "0"],
    ["1704153600000", "42250.5", "42900", "42100", "42300", "150",   0, "0", 0, "0", "0", "0"],
]
# canned fapi /fapi/v1/fundingRate payload: two events on 20240101, one on 20240102
FUNDING = [
    {"symbol": "BTCUSDT", "fundingTime": 1704067200000, "fundingRate": "0.0001"},
    {"symbol": "BTCUSDT", "fundingTime": 1704096000000, "fundingRate": "0.00005"},
    {"symbol": "BTCUSDT", "fundingTime": 1704182400000, "fundingRate": "-0.00002"},
]


def load_module():
    spec = importlib.util.spec_from_file_location(
        "fetch_binance_perp", REPO / "scripts" / "fetch_binance_perp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)            # imports cleanly: stdlib only
    return mod


class TestKlinesToRows(unittest.TestCase):

    def setUp(self):
        self.mod = load_module()
        self.rows = self.mod.klines_to_rows(KLINES, ticker="BTCUSDT-PERP")

    def test_daily_aggregation_first_high_low_last_sum(self):
        self.assertEqual(len(self.rows), 2)
        d1, d2 = self.rows
        self.assertEqual(d1["date"], "20240101")
        self.assertEqual(d1["open"], "41000")        # first open of the day
        self.assertEqual(d1["high"], "42500")        # max high
        self.assertEqual(d1["low"], "40900")         # min low
        self.assertEqual(d1["close"], "42250")       # last close
        self.assertEqual(d1["volume"], "218.75")     # summed volume
        self.assertEqual(d2["date"], "20240102")
        self.assertEqual(d2["close"], "43100")
        self.assertEqual(d2["volume"], "227.1")

    def test_sorted_and_ticker_tagged(self):
        dates = [r["date"] for r in self.rows]
        self.assertEqual(dates, sorted(dates))
        self.assertTrue(all(r["ticker"] == "BTCUSDT-PERP"
                            for r in self.rows))

    def test_deterministic_rerun(self):
        again = self.mod.klines_to_rows(list(reversed(KLINES)),
                                        ticker="BTCUSDT-PERP")
        self.assertEqual(again, self.rows)   # payload order irrelevant

    def test_single_daily_bar_passes_through(self):
        one = self.mod.klines_to_rows([KLINES[0]], ticker="BTCUSDT-PERP")
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["volume"], "120.5")


class TestFundingToDaily(unittest.TestCase):

    def setUp(self):
        self.mod = load_module()
        self.daily = self.mod.funding_to_daily(FUNDING)

    def test_summed_per_utc_day(self):
        self.assertEqual(self.daily["20240101"], "0.00015")
        self.assertEqual(self.daily["20240102"], "-2e-05")

    def test_sorted_and_deterministic(self):
        self.assertEqual(list(self.daily), sorted(self.daily))
        shuffled = [FUNDING[2], FUNDING[0], FUNDING[1]]
        self.assertEqual(self.mod.funding_to_daily(shuffled), self.daily)


class TestCsvAndSnapshot(unittest.TestCase):

    def setUp(self):
        self.mod = load_module()
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-bnb-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.rows = self.mod.klines_to_rows(KLINES, ticker="BTCUSDT-PERP")
        self.funding = self.mod.funding_to_daily(FUNDING)

    def test_csv_shape_with_funding_column(self):
        out = self.tmp / "btc.csv"
        self.mod.write_csv(out, self.rows, self.funding)
        text = out.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertEqual(lines[0], "date,ticker,open,high,low,close,"
                                   "volume,funding_rate")
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn("\r", text)

    def test_identical_window_identical_bytes(self):
        out1, out2 = self.tmp / "a.csv", self.tmp / "b.csv"
        rows2 = self.mod.klines_to_rows(list(reversed(KLINES)),
                                        ticker="BTCUSDT-PERP")
        funding2 = self.mod.funding_to_daily(
            [dict(reversed(list(f.items()))) for f in FUNDING])
        self.mod.write_csv(out1, self.rows, self.funding)
        self.mod.write_csv(out2, rows2, funding2)
        self.assertEqual(out1.read_bytes(), out2.read_bytes())

    def test_end_to_end_snapshot_without_network(self):
        # write_csv -> qsa.ingest.ingest_csv, exactly what main() does
        out = self.tmp / "btc.csv"
        self.mod.write_csv(out, self.rows, self.funding)
        info = ingest.ingest_csv(out, self.tmp / "snap",
                                 snapshot_id="BTCUSDT",
                                 volume_col="volume", open_col="open",
                                 high_col="high", low_col="low",
                                 funding_rate_col="funding_rate")
        from qsa import snapshot as SN
        loaded = SN._load_panel(self.tmp / "snap", "funding_rate")
        self.assertEqual(loaded["BTCUSDT-PERP"]["20240101"], 0.00015)
        self.assertEqual(len(info.manifest["files"]), 1)

    def test_no_third_party_imports_in_module(self):
        # red line 1: the script's own imports are stdlib + (lazily) qsa
        import sys
        before = set(sys.modules)
        load_module()
        new = set(sys.modules) - before
        third_party = {m.split(".")[0] for m in new
                       if m.split(".")[0] not in
                       sys.stdlib_module_names and m != "qsa"}
        self.assertEqual(third_party, set())


if __name__ == "__main__":                                     # pragma: no cover
    unittest.main()
