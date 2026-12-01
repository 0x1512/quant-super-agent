"""ingest v0.3.0 Phase 2 additions — matrix #11 (§2.1), purely additive.

Pinned, all offline on tmp paths:

* funding_rate joins the all-or-nothing panel mechanism (every row or
  refuse), rides daily/prices.csv, and is pinned by the manifest's
  content hash — a funding-value swap breaks the fingerprint exactly
  like a price swap (PIT for free);
* costs v2: fee_per_side_bps + slippage_per_side_bps land separately;
  the legacy per_side_bps stays byte-readable; giving legacy AND v2 is
  an ambiguity hard-error; giving half the v2 pair is an error too;
* effective_per_side_bps: v2 answers with the sum, legacy unchanged,
  absent costs → None (never a silent convention).
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from qsa import ingest
from qsa.snapshot import canonical_json, fingerprint, sha256_file

CSV_ALL = (
    "date,ticker,open,high,low,close,volume,funding\n"
    "20240102,A,10.0,10.8,9.9,10.5,12000,0.0001\n"
    "20240103,A,10.5,10.9,10.4,10.1,13000,0.00012\n"
)
CSV_GAP = (
    "date,ticker,open,high,low,close,volume,funding\n"
    "20240102,A,10.0,10.8,9.9,10.5,12000,0.0001\n"
    "20240103,A,10.5,10.9,10.4,10.1,13000,\n"
)
CSV_PLAIN = (
    "date,ticker,close\n"
    "20240102,A,10.5\n"
    "20240103,A,10.1\n"
)


class IngestFundingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-ing-fr-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _csv(self, text, name="prices.csv"):
        p = self.tmp / name
        p.write_text(text, encoding="utf-8")
        return p


class TestFundingPanel(IngestFundingCase):

    def test_funding_rate_is_an_all_or_nothing_panel_column(self):
        info = ingest.ingest_csv(self._csv(CSV_ALL), self.tmp / "snap",
                                 funding_rate_col="funding")
        prices = (self.tmp / "snap" / "daily" / "prices.csv").read_text()
        header = prices.splitlines()[0]
        self.assertIn("funding_rate", header.split(","))
        # the panel loads through the generic loader like its siblings
        panel = fingerprint(self.tmp / "snap")
        from qsa import snapshot as SN
        loaded = SN._load_panel(self.tmp / "snap", "funding_rate")
        self.assertEqual(loaded["A"]["20240102"], 0.0001)
        self.assertEqual(loaded["A"]["20240103"], 0.00012)

    def test_partial_funding_column_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            ingest.ingest_csv(self._csv(CSV_GAP), self.tmp / "snap",
                              funding_rate_col="funding")
        self.assertIn("all-or-nothing", str(ctx.exception))
        self.assertFalse((self.tmp / "snap" / "MANIFEST.json").exists())

    def test_no_funding_requested_unchanged_behavior(self):
        # the default path is byte-identical to the pre-Phase-2 shape
        info = ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap")
        header = (self.tmp / "snap" / "daily" / "prices.csv").read_text()
        self.assertEqual(header.splitlines()[0], "date,ticker,close")
        self.assertNotIn("funding", header)

    def test_funding_value_swap_breaks_the_fingerprint(self):
        # PIT for free: the funding column rides the manifest's files hash
        info1 = ingest.ingest_csv(self._csv(CSV_ALL, "a.csv"),
                                  self.tmp / "snap1",
                                  funding_rate_col="funding")
        swapped = CSV_ALL.replace("0.00012", "0.00099")
        info2 = ingest.ingest_csv(self._csv(swapped, "b.csv"),
                                  self.tmp / "snap2",
                                  funding_rate_col="funding")
        self.assertNotEqual(info1.manifest_hash, info2.manifest_hash)
        self.assertNotEqual(info1.manifest["files"]["daily/prices.csv"],
                            info2.manifest["files"]["daily/prices.csv"])


class TestCostsV2(IngestFundingCase):

    def test_v2_costs_land_split_and_sum(self):
        info = ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap",
                                 fee_per_side_bps=5.0,
                                 slippage_per_side_bps=3.0)
        self.assertEqual(info.manifest["costs"],
                         {"fee_per_side_bps": 5.0,
                          "slippage_per_side_bps": 3.0})
        self.assertEqual(ingest.effective_per_side_bps(info.manifest), 8.0)

    def test_legacy_costs_unchanged_and_readable(self):
        info = ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap",
                                 per_side_bps=8.0)
        self.assertEqual(info.manifest["costs"], {"per_side_bps": 8.0})
        self.assertEqual(ingest.effective_per_side_bps(info.manifest), 8.0)

    def test_legacy_plus_v2_is_a_hard_ambiguity_error(self):
        for kw in ({"per_side_bps": 8.0, "fee_per_side_bps": 5.0,
                    "slippage_per_side_bps": 3.0},
                   {"per_side_bps": 8.0, "fee_per_side_bps": 5.0},
                   {"per_side_bps": 8.0, "slippage_per_side_bps": 3.0}):
            with self.assertRaises(ValueError):
                ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap",
                                  **kw)
        self.assertFalse((self.tmp / "snap" / "MANIFEST.json").exists())

    def test_half_v2_pair_is_an_error(self):
        with self.assertRaises(ValueError):
            ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap",
                              fee_per_side_bps=5.0)

    def test_missing_costs_answer_is_none(self):
        info = ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap")
        self.assertNotIn("costs", info.manifest)
        self.assertIsNone(ingest.effective_per_side_bps(info.manifest))

    def test_negative_costs_refused(self):
        with self.assertRaises(ValueError):
            ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap",
                              fee_per_side_bps=-1.0,
                              slippage_per_side_bps=3.0)
        with self.assertRaises(ValueError):
            ingest.ingest_csv(self._csv(CSV_PLAIN), self.tmp / "snap",
                              per_side_bps=-1.0)

    def test_legacy_manifest_dict_reads_through(self):
        # a hand-carried v1 manifest (the replication fixture shape)
        legacy = {"costs": {"per_side_bps": 6.5}}
        self.assertEqual(ingest.effective_per_side_bps(legacy), 6.5)
        v2 = {"costs": {"fee_per_side_bps": 4.0,
                        "slippage_per_side_bps": 2.5}}
        self.assertEqual(ingest.effective_per_side_bps(v2), 6.5)
        self.assertIsNone(ingest.effective_per_side_bps({}))


if __name__ == "__main__":                                     # pragma: no cover
    unittest.main()
