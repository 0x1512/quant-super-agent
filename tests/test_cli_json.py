"""cli_json — the machine tool face (Phase 4 §1.2/§1.4).

Tool-face unit tests (pure function level, no subprocess): every tool
is a thin wrapper — each test pins the wrapper against the wrapped
module's own direct call (same value, same dict). Plus the console
parity pins: ``qsa ask`` output bytes are unchanged by the ask_core
extraction (golden captured pre-refactor, verbatim).
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from qsa import admission, cli_json, engine, snapshot
from qsa.cli import ask_core
from qsa.cli_json import TOOLS, run_tool

REQUIRED = ["rankic_mean", "rankic_tstat", "quintile_spread",
            "monotonicity_proxy", "n_dates"]
THRESHOLDS = {
    "rankic_mean": {"op": ">=", "value": 0.02},
    "quintile_spread": {"op": ">=", "value": 0.0},
}

# console parity golden (captured from pre-ask_core `qsa ask`, byte
# for byte — this is the 对拍 pin: console argv behaviour zero change)
GOLDEN_OID = "ORD-ef795e0c74"
GOLDEN_FP = "6c23357904eda330"
GOLDEN_TEXT = (
    f"order {GOLDEN_OID} 已受理（auto-admit，计划树指纹 {GOLDEN_FP}）\n"
    "工作组：4 角色 × 3 槽位（DataEngineer、FactorAnalyst、RiskOfficer、ResearchManager）\n"
    "进度：qsa watch   （或 qsa board --port 8787 挂副屏）\n"
    f"成果：完成后 qsa open {GOLDEN_OID}\n")
GOLDEN_JSON = {
    "order_id": GOLDEN_OID, "thread_id": f"cli:{GOLDEN_OID}",
    "fingerprint": GOLDEN_FP, "autonomy": "auto-admit", "state": "admitted",
    "workers": 4, "slots": 3,
    "roles": ["DataEngineer", "FactorAnalyst", "RiskOfficer",
              "ResearchManager"],
    "notes": [],
    "next": {"progress": "qsa watch", "result": f"qsa open {GOLDEN_OID}"},
}
GOLDEN_DEDUP = {"order_id": GOLDEN_OID, "thread_id": "t1",
                "fingerprint": GOLDEN_FP, "deduped": True}


class ToolCatalogueTest(unittest.TestCase):
    """tools/list is the single source of truth (SKILL.md renders it)."""

    def test_six_tools_exact_names(self):
        self.assertEqual(
            [t["name"] for t in TOOLS],
            ["qsa_submit_order", "qsa_order_status", "qsa_watch_snapshot",
             "qsa_recall_memory", "qsa_verify_candidate",
             "qsa_watchdog_explain"])

    def test_every_description_is_research_only(self):
        for t in TOOLS:
            self.assertTrue(t["description"].startswith("research-only:"),
                            t["name"])
            self.assertEqual(t["inputSchema"]["type"], "object")

    def test_dispatch_covers_every_tool(self):
        for t in TOOLS:
            self.assertIn(t["name"], cli_json._DISPATCH)


class SubmitToolTest(unittest.TestCase):
    """submit = ask_core (the ask double-write), zero new write path."""

    def test_double_write_and_receipt_shape(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            out = run_tool("qsa_submit_order",
                           {"goal": "动量策略测试"}, root=root)
            self.assertEqual(out["order_id"], GOLDEN_OID)
            self.assertEqual(out["fingerprint"], GOLDEN_FP)
            self.assertEqual(out["crew"], "4 roles x 3 slots")
            self.assertEqual(out["status"], "admitted")
            self.assertIn("qsa watch", out["watch"])
            self.assertFalse(out["deduped"])

            # double-write: the order exists in BOTH the hash-chain book
            # and the store (same assertion face as test_cli_ask)
            from qsa.orders import OrderBook
            from qsa.store import Store
            self.assertIn(GOLDEN_OID, OrderBook(root / "orders.jsonl").orders)
            st = Store(root / "qsa.db")
            try:
                row = st.get_order(GOLDEN_OID)
            finally:
                st.close()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "admitted")

            # fingerprint == planner direct compile (ask consistency)
            from qsa import planner
            self.assertEqual(out["fingerprint"],
                             planner.fingerprint(
                                 planner.intent_to_plan("动量策略测试")))
        finally:
            tmp.cleanup()

    def test_missing_goal_is_value_error(self):
        with self.assertRaises(ValueError):
            run_tool("qsa_submit_order", {}, root="work")


class ConsoleParityTest(unittest.TestCase):
    """对拍: console faces byte-identical to pre-extraction golden."""

    def _ask_text(self, root):
        from qsa import cli
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = cli.ask(["动量策略测试", "--root", str(root)])
        return rc, buf.getvalue()

    def test_text_receipt_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            rc, out = self._ask_text(Path(tmp.name))
            self.assertEqual(rc, 0)
            self.assertEqual(out, GOLDEN_TEXT)
        finally:
            tmp.cleanup()

    def test_json_receipt_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            from qsa import cli
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = cli.ask(["动量策略测试", "--root", str(tmp.name),
                              "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue()), GOLDEN_JSON)
        finally:
            tmp.cleanup()

    def test_dedup_replay_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            from qsa import cli
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(io.StringIO()):
                cli.ask(["动量策略测试", "--thread", "t1",
                         "--root", str(tmp.name), "--json"])
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = cli.ask(["动量策略测试", "--thread", "t1",
                              "--root", str(tmp.name), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf2.getvalue()), GOLDEN_DEDUP)
        finally:
            tmp.cleanup()


class StatusAndSnapshotToolTest(unittest.TestCase):
    """status/snapshot = the store row + the liveboard face, verbatim."""

    def test_status_reflects_admitted_order(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            submit = run_tool("qsa_submit_order",
                              {"goal": "动量策略测试"}, root=root)
            out = run_tool("qsa_order_status",
                           {"order_id": submit["order_id"]}, root=root)
            self.assertEqual(out["status"], "admitted")
            self.assertEqual(out["slots"], [])
            self.assertEqual(out["worktree"], None)
            self.assertEqual(out["usage"], {"calls": 0, "layers": {}})
        finally:
            tmp.cleanup()

    def test_watch_snapshot_is_liveboard_snapshot_same_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            run_tool("qsa_submit_order", {"goal": "动量策略测试"}, root=root)
            from qsa import liveboard
            out = run_tool("qsa_watch_snapshot", {}, root=root)
            direct = liveboard.snapshot(root)
            self.assertEqual(
                json.dumps(out, sort_keys=True, ensure_ascii=False),
                json.dumps(direct, sort_keys=True, ensure_ascii=False))
            self.assertEqual(out["orders_count"].get("admitted"), 1)
        finally:
            tmp.cleanup()

    def test_unknown_tool_raises_key_error(self):
        with self.assertRaises(KeyError):
            run_tool("qsa_nonexistent", {}, root="work")


class RecallToolTest(unittest.TestCase):
    """recall = Blackboard.search/entries + memreport.ratchet_check."""

    def test_seed_search_and_ratchet_same_values(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            out = run_tool("qsa_recall_memory",
                           {"text": "tushare"}, root=root)
            from qsa.blackboard import bootstrapped
            board = bootstrapped(root / "blackboard.jsonl")
            self.assertEqual(
                [e["title"] for e in out["entries"]],
                [e["title"] for e in board.search("tushare")])
            self.assertGreaterEqual(len(out["entries"]), 1)
            self.assertIn("ok", out["ratchet"])
            self.assertIsInstance(out["ratchet"]["ok"], bool)
            # kind filter path
            out2 = run_tool("qsa_recall_memory",
                            {"kind": "data_pitfall", "limit": 2}, root=root)
            self.assertLessEqual(len(out2["entries"]), 2)
            self.assertTrue(
                all(e["kind"] == "data_pitfall" for e in out2["entries"]))
        finally:
            tmp.cleanup()


class VerifyToolTest(unittest.TestCase):
    """verify_candidate = verify.gate (report-only, honest false legal)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.snap = snapshot.build_snapshot(cls.root / "snapshot",
                                           seed=42, tickers=12, days=90)
        cls.window = f"{cls.snap.manifest['start']}:{cls.snap.manifest['as_of']}"
        as_of = cls.snap.manifest["as_of"]
        cls.as_of_iso = f"{as_of[:4]}-{as_of[4:6]}-{as_of[6:]}"
        result = engine.run(str(cls.root / "snapshot"), k=10)
        cls.metrics = result["metrics"]
        cls.attribution = result["attribution"]
        cls.verdict, _ = admission.evaluate(
            {"required_metrics": REQUIRED, "thresholds": THRESHOLDS,
             "min_observations": 30}, cls.metrics)
        cls.h, cls.e = cls._write_pair(cls.root / "cards")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def _write_pair(cls, d: Path):
        from qsa.verify import gate            # noqa: F401  (shape parity)
        h = {
            "schema": "hypothesis", "hyp_id": "H-0001",
            "mechanism": "momentum continuation",
            "falsifiable_condition": "IC <= 0",
            "admission": {"required_metrics": REQUIRED,
                          "thresholds": THRESHOLDS, "min_observations": 30},
            "window": cls.window, "ttl_days": 90, "status": "registered",
            "created_at": cls.as_of_iso,
        }
        e = {
            "schema": "experiment_result", "exp_id": "E-0001",
            "hyp_id": "H-0001", "window": cls.window,
            "snapshot_hash": cls.snap.manifest_hash,
            "engine": engine.ENGINE_ID, "metrics": dict(cls.metrics),
            "attribution": cls.attribution, "verdict": cls.verdict,
            "settled_at": cls.as_of_iso,
        }
        d.mkdir(parents=True, exist_ok=True)
        (d / "H.json").write_text(json.dumps(h))
        (d / "E.json").write_text(json.dumps(e))
        return d / "H.json", d / "E.json"

    def test_honest_pair_passes_and_matches_gate_direct(self):
        from qsa.verify import gate
        out = run_tool("qsa_verify_candidate",
                       {"hypothesis": str(self.h), "result": str(self.e),
                        "snapshot": str(self.root / "snapshot")},
                       root=self.root)
        ok, errs = gate(self.h, self.e, self.root / "snapshot")
        self.assertEqual(out["ok"], ok)
        self.assertEqual(out["errors"], errs)
        self.assertEqual(out["fib_classes_covered"], "1,3,4,7,14,15")

    def test_tampered_pair_blocked_with_errors(self):
        d = self.root / "cards_tampered"
        e_obj = json.loads(self.e.read_text())
        e_obj["metrics"]["rankic_mean"] = \
            e_obj["metrics"]["rankic_mean"] + 0.5     # a blatant lie
        d.mkdir(parents=True, exist_ok=True)
        e_path = d / "E.json"
        e_path.write_text(json.dumps(e_obj))
        out = run_tool("qsa_verify_candidate",
                       {"hypothesis": str(self.h), "result": str(e_path),
                        "snapshot": str(self.root / "snapshot")},
                       root=self.root)
        self.assertFalse(out["ok"])          # ok=false is a legal answer
        self.assertTrue(out["errors"])

    def test_missing_required_argument_is_value_error(self):
        with self.assertRaises(ValueError):
            run_tool("qsa_verify_candidate",
                     {"hypothesis": "H", "result": "E"}, root="work")


class ExplainToolTest(unittest.TestCase):
    """explain = watchdog.explain (rule template, deterministic clock)."""

    def test_matches_direct_call_and_text_nonempty(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            fixed = 1_700_000_000.0
            submit = run_tool("qsa_submit_order",
                              {"goal": "动量策略测试"}, root=root)
            out = run_tool("qsa_watchdog_explain",
                           {"order_id": submit["order_id"]},
                           root=root, clock=lambda: fixed)
            from qsa.store import Store
            from qsa import watchdog
            st = Store(root / "qsa.db")
            try:
                direct = watchdog.explain(submit["order_id"], root,
                                          store=st, clock=lambda: fixed,
                                          gateway=False)
            finally:
                st.close()
            self.assertEqual(
                json.dumps(out, sort_keys=True, ensure_ascii=False),
                json.dumps(direct, sort_keys=True, ensure_ascii=False))
            self.assertTrue(out["text"].strip())
            self.assertEqual(out["status"], "admitted")
            self.assertEqual(out["checked_at"], fixed)
        finally:
            tmp.cleanup()


class StdlibOnlyTest(unittest.TestCase):
    """红线 1 机器化: importing both new modules loads zero third-party
    top-level packages (beyond qsa itself)."""

    def test_sys_modules_no_third_party(self):
        before = set(sys.modules)
        import qsa.cli_json                                   # noqa: F401
        import qsa.mcp_bridge                                 # noqa: F401
        stdlib = set(sys.stdlib_module_names)
        new = set(sys.modules) - before
        foreign = sorted(
            m.split(".")[0] for m in new
            if m.split(".")[0] not in stdlib
            and not m.split(".")[0].startswith(("_", "qsa")))
        self.assertEqual(foreign, [], msg=f"third-party imports: {foreign}")


if __name__ == "__main__":
    unittest.main()
