"""M4 HTML 简报（dim 7）：render_brief_html / collect_brief /
evolution_svg / deliver 第五文件。

Design qsa-v030-design-phase3.md §4 + §5.2 matrix #18..#21. Offline,
tmp fixture roots, real worker runs (planted panel), injected clock —
byte-deterministic faces pinned; existing tests untouched (new file
only).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from qsa import cli
from qsa import orders as orders_mod
from qsa import researchreport as rr
from qsa import showcase as sc
from qsa import store as store_mod
from qsa import worker as worker_mod
from qsa.deliver import build as deliver_build, verify as deliver_verify
from qsa.teamdemo import GOOD_MOMENTUM, offline_repair, planted_inputs


# --------------------------------------------------------------- fixtures
def _run_order(root: Path, oid: str, *, planted: bool,
               worker_id: str, write_brief=None, notify=None) -> dict:
    os.environ.setdefault("QSA_PROVIDER", "offline")
    return worker_mod.run_order(
        root, oid, worker_id=worker_id,
        inputs=planted_inputs(planted=planted),
        generate_fn=lambda b, f: GOOD_MOMENTUM, repair_fn=offline_repair,
        write_brief=write_brief, notify=notify)


def _worker_root(root: Path, n: int = 2,
                 default_brief: bool = True) -> "list[str]":
    """n orders run through the REAL worker (planted → verified,
    noise → honest-negative). default_brief=True keeps the worker's
    default write_brief face (the §4 production path)."""
    os.environ["QSA_PROVIDER"] = "offline"
    params = {"source": "test", "seed": 42}
    book = orders_mod.OrderBook(root / "orders.jsonl")
    st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
    oids = []
    for i in range(n):
        oid = book.create(f"简报测试单 {i}", params, note="test",
                          origin="machine")
        book.admit(oid, params)
        st.create_order(oid, thread_id=f"test:{oid}",
                        params_hash=book.param_hash(params),
                        autonomy_mode="auto-admit", status="admitted")
        st.bind_thread(f"test:{oid}", oid, worker_id="-")
        oids.append(oid)
    st.close()
    book = orders_mod.OrderBook(root / "orders.jsonl")   # fresh chain view
    for i, oid in enumerate(oids):
        res = _run_order(root, oid, planted=(i % 2 == 0),
                         worker_id=f"w{i}",
                         write_brief=None if default_brief
                         else (lambda **kw: None))
        assert res["status"] == "settled", res
    return oids


# ------------------------------------------------------------------ #18
class RenderBriefHtmlTest(unittest.TestCase):
    """#18: brief 夹具→单页 golden；零 script/零 CDN；两种徽章同版式."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.tmp = tmp
        cls.root = Path(tmp.name) / "work"
        cls.root.mkdir(parents=True)
        cls.oids = _worker_root(cls.root, n=2)
        cls.briefs = {oid: rr.collect_brief(cls.root, oid)
                      for oid in cls.oids}
        cls.pages = {oid: rr.render_brief_html(b)
                     for oid, b in cls.briefs.items()}

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("QSA_PROVIDER", None)
        cls.tmp.cleanup()

    def test_self_contained_zero_script_zero_cdn(self):
        page = self.pages[self.oids[0]]
        self.assertIn("<!doctype html>", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("javascript:", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertNotIn("src=", page)          # no external assets at all
        self.assertNotIn("<link", page)         # zero CDN stylesheets
        # inline CSS only, one <style> block
        self.assertEqual(page.count("<style>"), 1)

    def test_verified_badge_and_four_questions(self):
        page = self.pages[self.oids[0]]
        self.assertIn("VERIFIED", page)
        self.assertIn('class="badge verified"', page)
        for q in ("① 得到什么", "② 多快", "③ 凭什么信", "④ 现在做什么"):
            self.assertIn(q, page, q)
        # verdict 人话 template, not a raw enum dump
        self.assertIn("通过验证门", page)
        # 可复现折叠区: best code hash, manifest/reproduce faces
        self.assertIn("<details>", page)
        self.assertIn("deliver --verify", page)

    def test_honest_negative_same_layout_not_shrunk(self):
        page = self.pages[self.oids[1]]
        self.assertIn("HONEST NEGATIVE", page)
        self.assertIn('class="badge negative"', page)
        self.assertIn("诚实阴性", page)
        # same layout: the one shared CSS constant and the same
        # four-question skeleton on BOTH pages (两种终态同版式同高度)
        for other in self.pages.values():
            self.assertIn(rr.BRIEF_CSS, other)
        for q in ("① 得到什么", "② 多快", "③ 凭什么信", "④ 现在做什么"):
            self.assertIn(q, page, q)
        # the negative page still carries the (empty→honest) survivors
        # row and the evolution frame — nothing vanishes
        self.assertIn("诚实阴性", page)
        self.assertIn("<svg", page)

    def test_byte_deterministic_given_same_files(self):
        oid = self.oids[0]
        b1 = rr.collect_brief(self.root, oid)
        b2 = rr.collect_brief(self.root, oid)
        self.assertEqual(json.dumps(b1, sort_keys=True),
                         json.dumps(b2, sort_keys=True),
                         "collect_brief not deterministic")
        self.assertEqual(rr.render_brief_html(b1),
                         rr.render_brief_html(b2),
                         "render_brief_html not byte-stable")


# ------------------------------------------------------------------ #19
class EvolutionSvgTest(unittest.TestCase):
    """#19: slot×round 折线 + fork/kill 标记 + 结算终点坐标可断言."""

    ROWS = [
        {"round": "1", "slot": "0", "event": "hypothesis",
         "code_hash": "aa", "score": "-", "note": "family=momentum"},
        {"round": "1", "slot": "0", "event": "score",
         "code_hash": "aa", "score": "0.50", "note": "gain=true"},
        {"round": "2", "slot": "0", "event": "score",
         "code_hash": "aa", "score": "0.62", "note": "stall=1"},
        {"round": "2", "slot": "0", "event": "fork",
         "code_hash": "-", "score": "-", "note": "family=reversal"},
        {"round": "3", "slot": "0", "event": "score",
         "code_hash": "bb", "score": "0.71", "note": "gain=true"},
        {"round": "1", "slot": "1", "event": "score",
         "code_hash": "cc", "score": "0.31", "note": "gain=true"},
        {"round": "3", "slot": "1", "event": "kill",
         "code_hash": "-", "score": "-", "note": "stalled"},
        {"round": "3", "slot": "0", "event": "settled",
         "code_hash": "bb", "score": "0.71", "note": "verdict=pass;"
                                                    "verified=true"},
        {"round": "3", "slot": "1", "event": "settled",
         "code_hash": "cc", "score": "0.31",
         "note": "verdict=inconclusive;verified=false;reason=x"},
    ]

    def test_polyline_fork_kill_and_settlement_endpoints(self):
        svg = sc.evolution_svg(self.ROWS)
        # one polyline per scoring slot
        self.assertEqual(svg.count("<polyline"), 2)
        self.assertIn('data-slot="0"', svg)
        self.assertIn('data-slot="1"', svg)
        # fork (gold) and kill (red) markers carry structured coords
        self.assertIn('data-event="fork"', svg)
        self.assertIn('data-event="kill"', svg)
        self.assertIn('data-round="2"', svg)
        # settlement endpoints: verified square + negative square
        self.assertIn('data-event="settled"', svg)
        self.assertIn('data-verified="True"', svg)
        self.assertIn('data-verified="False"', svg)

    def test_coordinates_are_assertable_not_pixels(self):
        svg = sc.evolution_svg(self.ROWS)
        # rounds 1..3 on [10, 630]: x(1)=10.0, x(2)=320.0, x(3)=630.0
        # (EVOLUTION_W=640, pad=10) — the polyline's first/last points
        self.assertIn("10.0,", svg)
        self.assertIn("320.0,", svg)
        self.assertIn("630.0,", svg)

    def test_empty_and_flat_rows_still_render_a_frame(self):
        empty = sc.evolution_svg([])
        self.assertIn("<svg", empty)
        self.assertIn("</svg>", empty)
        self.assertNotIn("<polyline", empty)
        flat = sc.evolution_svg([{"round": "1", "slot": "0",
                                  "event": "score", "score": "0.5",
                                  "note": ""}])
        self.assertIn("<polyline", flat)
        # deterministic bytes, twice
        self.assertEqual(sc.evolution_svg(self.ROWS),
                         sc.evolution_svg(self.ROWS))

    def test_real_ledger_rows_flow_through(self):
        # the SVG inside the brief is built from the run's results.tsv
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            oids = _worker_root(root, n=1)
            brief = rr.collect_brief(root, oids[0])
            self.assertIn("<svg", brief["evolution_svg"])
            from qsa.evoloop import ResultsLedger
            rows = ResultsLedger(
                root / "worktrees" / oids[0] / "results.tsv").raw_rows()
            self.assertEqual(
                brief["evolution_svg"], sc.evolution_svg(rows))
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


# ------------------------------------------------------------------ #20
class CollectBriefTest(unittest.TestCase):
    """#20: 全结构化采集（results.tsv 列解析/chain head/manifest/usage）；
    缺数据记 null 不编造."""

    def test_structured_faces_only(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            (oid,) = _worker_root(root, n=1)
            brief = rr.collect_brief(root, oid)
            # settle results ride the book's chain verbatim
            self.assertEqual(brief["verdict"], "verified")
            self.assertEqual(brief["results"]["verdict"], "verified")
            self.assertIsInstance(brief["results"].get("oos_ic"), float)
            # results.tsv rows parsed by the ledger's own column face
            from qsa.evoloop import ResultsLedger
            rows = ResultsLedger(
                root / "worktrees" / oid / "results.tsv").raw_rows()
            self.assertEqual(brief["events"], rows)
            settled = [r for r in rows if r["event"] == "settled"]
            self.assertEqual(len(brief["survivors"]), len(settled))
            self.assertTrue(all(s["verified"] for s in brief["survivors"]))
            # chain head + per-order event count from the hash chain
            book = orders_mod.OrderBook(root / "orders.jsonl")
            events = [ev for ev in book._events
                      if ev.get("order_id") == oid]
            self.assertEqual(brief["chain"]["n_events"], len(events))
            self.assertEqual(brief["chain"]["head"],
                             events[-1]["chain"][:16])
            self.assertEqual(len(brief["chain"]["head"]), 16)
            # budget block from the store's fenced summary
            self.assertIn("max_rounds", brief["budget"])
            # offline templates report zero calls — a REAL sum, not None
            self.assertEqual(brief["usage"].get("calls"), 0)
            # code text is NOT invented when no bank holds it
            self.assertIsNone(brief["best"].get("code"))
            self.assertIsNotNone(brief["best"].get("code_hash"))
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_missing_data_is_null_never_invented(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            # a settled order with NO worktree / no store row
            params = {"source": "test", "seed": 1}
            book = orders_mod.OrderBook(root / "orders.jsonl")
            oid = book.create("无 worktree 的结算单", params, note="t",
                              origin="machine")
            book.admit(oid, params)
            book.start(oid, params)
            book.settle(oid, {"verdict": "honest-negative",
                              "oos_ic": None})
            brief = rr.collect_brief(root, oid)
            self.assertEqual(brief["verdict"], "honest-negative")
            self.assertEqual(brief["events"], [])       # no tsv → []
            self.assertEqual(brief["survivors"], [])
            self.assertIsNone(brief["best"].get("code_hash"))
            self.assertIsNone(brief["manifest_hash"])   # no snapshot face
            self.assertIsNone(brief["budget"].get("max_rounds"))
            # a root with NO book at all: skeleton, not an exception
            empty = rr.collect_brief(root / "nowhere", "ORD-missing")
            self.assertIsNone(empty["verdict"])
            self.assertEqual(empty["events"], [])
            self.assertEqual(empty["chain"], {})
        finally:
            tmp.cleanup()

    def test_worker_default_writes_brief_html(self):
        """The worker seam default (None) = the §4 face: the settle path
        lands deliver/<oid>/brief.html and the notify payload carries
        the real path (F-e closure), NOT null."""
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            params = {"source": "test", "seed": 42}
            book = orders_mod.OrderBook(root / "orders.jsonl")
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            oid = book.create("默认简报面", params, note="t",
                              origin="machine")
            book.admit(oid, params)
            st.create_order(oid, thread_id=f"test:{oid}",
                            params_hash=book.param_hash(params),
                            autonomy_mode="auto-admit", status="admitted")
            st.bind_thread(f"test:{oid}", oid, worker_id="-")
            st.close()
            seen: list[dict] = []
            res = _run_order(root, oid, planted=True, worker_id="w0",
                             notify=lambda **kw: seen.append(kw))
            self.assertEqual(res["status"], "settled")
            p = Path(res["brief"])
            self.assertEqual(p, root / "deliver" / oid / "brief.html")
            self.assertTrue(p.exists())
            self.assertIn("<!doctype html>", p.read_text("utf-8"))
            # F-e: the order_done payload now carries the real path
            self.assertEqual(seen[0]["kind"], "order_done")
            self.assertEqual(seen[0]["payload"]["brief"], str(p))
            # qsa open finds it (§1.4 face, print-only, injected opener)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.open_order([oid, "--root", str(root), "--print"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), str(p))
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


# ------------------------------------------------------------------ #21
class DeliverFifthFileTest(unittest.TestCase):
    """#21: brief.html 进 MANIFEST 且尺寸门自洽；deliver --verify 对含
    简报包通过；无简报包保持既有四文件面（存量测试零触碰）."""

    def test_brief_is_the_fifth_file_and_verify_passes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            (oid,) = _worker_root(root, n=1, default_brief=True)
            out = root / "deliver" / oid          # the worker's own dir
            self.assertTrue((out / "brief.html").exists())
            man = deliver_build(root, oid, out)
            self.assertIn("brief.html", man["files"])
            self.assertEqual(
                sorted(man["files"]),
                ["MANIFEST.json", "brief.html", "conclusion.md",
                 "evidence.json", "reproduce.txt"])
            self.assertFalse(man["needs_split"])
            self.assertEqual(man["total_bytes"],
                             sum(man["files"].values()))
            res = deliver_verify(out, root)
            self.assertEqual(res["order_id"], oid)
            self.assertGreaterEqual(res["events_verified"], 4)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_no_brief_package_keeps_legacy_four_files(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            (oid,) = _worker_root(root, n=1, default_brief=False)
            out = Path(tmp.name) / "pkg"          # a CLEAN out dir
            man = deliver_build(root, oid, out)
            self.assertEqual(
                sorted(man["files"]),
                ["MANIFEST.json", "conclusion.md", "evidence.json",
                 "reproduce.txt"])
            deliver_verify(out, root)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_brief_bytes_survive_the_size_door(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name) / "work"
            root.mkdir(parents=True)
            (oid,) = _worker_root(root, n=1)
            out = root / "deliver" / oid
            man = deliver_build(root, oid, out, size_door=64)
            self.assertTrue(man["needs_split"])
            self.assertIn("brief.html", man["split_suggestion"])
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


if __name__ == "__main__":
    unittest.main()
