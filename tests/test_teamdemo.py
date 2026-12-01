"""M1 teamdemo: 零 Key 三订单四角色 → 修复一次 → 2 verified + 1 honest-negative;
两次 run 字节一致; 零网络。

Design §5.2 matrix #8. Offline templates, injected clock.
"""
from __future__ import annotations

import contextlib
import io
import os
import socket
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from qsa import teamdemo as teamdemo_mod
from qsa import orders as orders_mod


class TeamDemoRunTest(unittest.TestCase):
    """#8: run() 端到端 (offline, deterministic, zero-key)."""

    def _run(self, root):
        os.environ["QSA_PROVIDER"] = "offline"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = teamdemo_mod.run(buf, root=root, keep_root=True)
        return result, buf.getvalue()

    def tearDown(self):
        os.environ.pop("QSA_PROVIDER", None)

    def test_two_verified_one_negative(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            result, out = self._run(tmp.name)
            self.assertEqual(result["n_verified"], 2)
            self.assertEqual(result["n_negative"], 1)
            self.assertEqual(len(result["orders"]), 3)
            self.assertGreaterEqual(result["repair_events"], 1)

            # all three settled in the book
            book = orders_mod.OrderBook(Path(tmp.name) / "orders.jsonl")
            self.assertEqual(len(book.by_state("settled")), 3)

            # verdicts by order: #2 (the bad-once generator) is the
            # honest negative, #1/#3 verified
            verdicts = [(r["order_id"],
                         (r.get("results") or {}).get("verdict"))
                        for r in result["receipts"]]
            self.assertEqual([v for _, v in verdicts],
                             ["verified", "honest-negative", "verified"])
        finally:
            tmp.cleanup()

    def test_zero_network(self):
        """The entire demo run must perform zero network calls."""
        tmp = tempfile.TemporaryDirectory()
        try:
            def _no_socket(*a, **k):
                raise AssertionError("teamdemo made a network call")

            os.environ["QSA_PROVIDER"] = "offline"
            with unittest.mock.patch.object(socket, "socket", _no_socket):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    result = teamdemo_mod.run(buf, root=tmp.name,
                                              keep_root=True)
            self.assertEqual(result["n_verified"], 2)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_two_runs_results_tsv_byte_identical(self):
        """Two runs from scratch → per-order results.tsv bytes identical."""
        tmp1 = tempfile.TemporaryDirectory()
        tmp2 = tempfile.TemporaryDirectory()
        try:
            r1, _ = self._run(tmp1.name)
            r2, _ = self._run(tmp2.name)
            self.assertEqual(r1["orders"], r2["orders"])
            for oid in r1["orders"]:
                p1 = Path(tmp1.name) / "worktrees" / oid / "results.tsv"
                p2 = Path(tmp2.name) / "worktrees" / oid / "results.tsv"
                self.assertTrue(p1.exists(), f"missing {p1}")
                self.assertEqual(p1.read_bytes(), p2.read_bytes(),
                                 msg=f"results.tsv bytes differ for {oid}")
        finally:
            tmp1.cleanup()
            tmp2.cleanup()

    def test_runtime_under_60s(self):
        """The demo must complete well under 60s (target 30s)."""
        tmp = tempfile.TemporaryDirectory()
        try:
            t0 = time.monotonic()
            result, _ = self._run(tmp.name)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 60.0,
                            msg=f"demo took {elapsed:.1f}s (target <60s)")
        finally:
            tmp.cleanup()

    def test_main_argparse(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                self.assertRaises(SystemExit) as se:
            teamdemo_mod.main(["--help"])
        self.assertEqual(se.exception.code, 0)
        self.assertIn("team", buf.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
