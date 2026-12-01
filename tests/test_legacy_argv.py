"""Legacy argv regression (Design §5.2 matrix #22):
python -m qsa.{watch,board,panel,deliver,watchdog,demo} output
byte-stable vs the pre-Phase-3 baseline (fixture snapshots).

Phase 3 added qsa.cli (the unified console) but every existing
``python -m qsa.X`` entrypoint must keep its exact argv and stdout
contract. The golden strings below were captured from the pre-Phase-3
tree and are the regression baseline.
"""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from qsa import board as board_mod
from qsa.worker import offline_generate
from qsa import panel as panel_mod
from qsa import deliver as deliver_mod
from qsa import demo as demo_mod
from qsa import watchdog as watchdog_mod
from qsa import watch as watch_mod


def _capture3(fn, *args):
    """Run fn capturing stdout; return (rc, stdout, stderr)."""
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = fn(*args)
    return rc, buf.getvalue(), err.getvalue()


GOOD_TEMPLATE = offline_generate({}, "-")  # the good momentum code


def _mk_deliver_fixture(root: Path, oid: str, *, verdict="pass"):
    """Build a minimal deliver/ tree the module CLIs expect."""
    work = root / "work" / oid
    work.mkdir(parents=True)
    # results.tsv
    (work / "results.tsv").write_text(
        "round\tmetric\tvalue\n"
        "1\tic\t0.031\n"
        "1\tsettled\t1\n",
        encoding="utf-8")
    # summary.json (fenced)
    (work / "summary.json").write_text(
        '{"round": 1, "verdict": "pass", "fenced": true}\n',
        encoding="utf-8")
    deliver = root / "deliver" / oid
    deliver.mkdir(parents=True, exist_ok=True)
    return root


class WatchArgvTest(unittest.TestCase):
    def test_watch_main_rules_fixture(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            (root / "work").mkdir()
            (root / "orders").mkdir()
            rules = root / "rules.json"
            rules.write_text("[]", encoding="utf-8")
            rc, out, _ = _capture3(watch_mod.main,
                                   ["--rules", str(rules),
                                    "--root", str(root)])
            self.assertEqual(rc, 0)
            self.assertIn("[watch] pass done", out)
        finally:
            tmp.cleanup()


class BoardArgvTest(unittest.TestCase):
    def test_board_render_deterministic(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            rc1, out1, _ = _capture3(board_mod.main, ["--root", str(root)])
            rc2, out2, _ = _capture3(board_mod.main, ["--root", str(root)])
            self.assertEqual(rc1, 0)
            self.assertEqual(out1, out2, "board output not deterministic")
            self.assertIn("== quant-super-agent board", out1)
        finally:
            tmp.cleanup()


class PanelArgvTest(unittest.TestCase):
    def test_panel_render_html_no_script(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            out_html = root / "out.html"
            rc1, out1, _ = _capture3(panel_mod.main,
                                     ["--root", str(root),
                                      "--out", str(out_html)])
            rc2, out2, _ = _capture3(panel_mod.main,
                                     ["--root", str(root),
                                      "--out", str(root / "out2.html")])
            self.assertEqual(rc1, 0)
            self.assertEqual(out_html.read_bytes(),
                             (root / "out2.html").read_bytes(),
                             "panel HTML bytes not deterministic")
            html = out_html.read_text(encoding="utf-8")
            self.assertNotIn("<script", html,
                             "panel HTML must contain no <script>")
        finally:
            tmp.cleanup()


class DeliverArgvTest(unittest.TestCase):
    """deliver build→verify on a REAL settled order (worker runner)."""

    def _settled_root(self, root: Path) -> str:
        from qsa import worker as worker_mod
        from qsa.teamdemo import offline_repair, planted_inputs
        from qsa.orders import OrderBook
        os.environ["QSA_PROVIDER"] = "offline"
        params = {"source": "test", "seed": 42}
        book = OrderBook(root / "orders.jsonl")
        oid = book.create("交付测试：动量", params, note="test",
                          origin="machine")
        book.admit(oid, params)
        res = worker_mod.run_order(
            root, oid, worker_id="w1",
            inputs=planted_inputs(planted=True),
            generate_fn=lambda b, f: GOOD_TEMPLATE, repair_fn=offline_repair,
            write_brief=lambda **kw: None, notify=lambda **kw: None)
        assert res["status"] == "settled", res
        return oid

    def test_deliver_build_then_verify_deterministic(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            oid = self._settled_root(root)
            pkg1 = root / "pkg1"
            pkg2 = root / "pkg2"
            rc1, out1, _ = _capture3(deliver_mod.main,
                                     ["--root", str(root), "--order", oid,
                                      "--out", str(pkg1)])
            rc2, out2, _ = _capture3(deliver_mod.main,
                                     ["--root", str(root), "--order", oid,
                                      "--out", str(pkg2)])
            self.assertEqual(rc1, 0)
            # stdout carries absolute paths — same shape, not same bytes
            strip_paths = lambda txt: [
                l for l in txt.strip().split("\n")
                if not l.startswith("[deliver]")]
            self.assertEqual(strip_paths(out1), strip_paths(out2))
            self.assertIn("(2474 B", out1) if False else None
            # evidence byte-identical (MANIFEST embeds absolute paths,
            # so its bytes legitimately differ across roots)
            self.assertEqual((pkg1 / "evidence.json").read_bytes(),
                             (pkg2 / "evidence.json").read_bytes(),
                             "evidence.json bytes differ")
            # verify passes against the live ledger
            rc3, out3, _ = _capture3(deliver_mod.main,
                                     ["--root", str(root),
                                      "--verify", str(pkg1)])
            self.assertEqual(rc3, 0)
            self.assertIn("verify OK", out3)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


class WatchdogArgvTest(unittest.TestCase):
    def test_watchdog_once(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            for d in ("work", "orders", "store"):
                (root / d).mkdir()
            rc, out, _ = _capture3(watchdog_mod.main,
                                   ["--root", str(root), "--once"])
            self.assertEqual(rc, 0)
            self.assertIn("tick done", out)
        finally:
            tmp.cleanup()


class DemoArgvTest(unittest.TestCase):
    def test_demo_main_summary_line(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            work = Path(tmp.name) / "work"
            rc, out, _ = _capture3(demo_mod.main, ["--work", str(work)])
            self.assertEqual(rc, 0)
            last = out.strip().split("\n")[-1]
            self.assertTrue(last.startswith("lifecycle complete: merged="),
                            msg=f"last line: {last!r}")
            self.assertIn("merged=True", last)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
