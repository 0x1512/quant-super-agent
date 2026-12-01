"""M1 统一 CLI：argv 映射 / ask 规划一致 / 双写 / 触发器幂等 / 收据 / 自动准入。

Design §5.2 matrix #1..#5. Everything is offline: no network,
deterministic planner, injected clock.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from qsa import cli as cli_mod
from qsa import orders as orders_mod
from qsa import planner as planner_mod
from qsa import store as store_mod
from qsa.cli import ask, ls, main, open_order


def _capture(fn, *args, **kwargs):
    """Run fn capturing stdout/stderr; return (rc, stdout_text, stderr)."""
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = fn(*args, **kwargs)
    return rc, buf.getvalue(), err.getvalue()


def _offline():
    os.environ["QSA_PROVIDER"] = "offline"


def _cleanup_offline():
    os.environ.pop("QSA_PROVIDER", None)


class HelpMappingTest(unittest.TestCase):
    """#1: `qsa --help` maps each subcommand to its module line."""

    def test_help_lists_all_commands(self):
        rc, out, _ = _capture(main, ["--help"])
        self.assertEqual(rc, 0)
        for cmd in ("ask", "team", "ls", "watch", "board",
                    "open", "explain", "triggers", "worker"):
            self.assertIn(f"qsa {cmd}", out)

    def test_help_contains_mapping_table(self):
        _, out, _ = _capture(main, ["--help"])
        # Mapping table present (code strings, not README)
        self.assertIn("python -m qsa.watch", out)
        self.assertIn("python -m qsa.board", out)
        self.assertIn("python -m qsa.demo", out)
        self.assertIn("python -m qsa.watchdog explain", out)
        self.assertIn("并存不互替", out)

    def test_unknown_command_returns_2(self):
        rc, _, err = _capture(main, ["bogus-cmd"])
        self.assertEqual(rc, 2)
        self.assertIn("未知命令", err)


class AskConsistencyTest(unittest.TestCase):
    """#2: ask 的计划树指纹 == python -m qsa.planner 同 goal."""

    def test_ask_fingerprint_matches_planner_module(self):
        goal = "测试：双写一致"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()

            rc, out, _ = _capture(ask, [goal, "--root", str(root),
                                        "--json"])
            self.assertEqual(rc, 0)
            obj = json.loads(out)
            expected = planner_mod.fingerprint(planner_mod.intent_to_plan(goal))
            self.assertEqual(obj["fingerprint"], expected)
        finally:
            tmp.cleanup()
            _cleanup_offline()


class AskDoubleWriteTest(unittest.TestCase):
    """#3/#4: OrderBook + SQLite 双写, 触发器幂等."""

    def test_double_write(self):
        goal = "动量策略测试"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()

            rc, out, _ = _capture(ask, [goal, "--root", str(root),
                                        "--json"])
            self.assertEqual(rc, 0)
            obj = json.loads(out)
            oid1 = obj["order_id"]
            self.assertNotIn("deduped", obj, msg="first run must not dedup")

            # store row
            st = store_mod.Store(root / "qsa.db")
            row = st.get_order(oid1)
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "admitted")
            self.assertEqual(row["autonomy_mode"], "auto-admit")
            self.assertTrue(row["params_hash"])
            self.assertTrue(row["thread_id"])
            st.close()

            # book state
            book = orders_mod.OrderBook(root / "orders.jsonl")
            self.assertIn(oid1, book.orders)
            self.assertEqual(book.orders[oid1]["state"], "admitted")
        finally:
            tmp.cleanup()
            _cleanup_offline()

    def test_trigger_idempotent_replay(self):
        goal = "动量策略测试"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()

            rc1, out1, _ = _capture(ask, [goal, "--thread", "t1",
                                          "--root", str(root), "--json"])
            self.assertEqual(rc1, 0)
            obj1 = json.loads(out1)
            oid1 = obj1["order_id"]

            rc2, out2, _ = _capture(ask, [goal, "--thread", "t1",
                                          "--root", str(root), "--json"])
            self.assertEqual(rc2, 0)
            obj2 = json.loads(out2)
            self.assertTrue(obj2.get("deduped"))
            self.assertEqual(obj2["order_id"], oid1)

            # exactly ONE order in book and store
            book = orders_mod.OrderBook(root / "orders.jsonl")
            self.assertEqual(len(book.orders), 1)
            st = store_mod.Store(root / "qsa.db")
            n = len(st._conn.execute(
                "SELECT order_id FROM orders").fetchall())
            st.close()
            self.assertEqual(n, 1)
        finally:
            tmp.cleanup()
            _cleanup_offline()

    def test_receipt_max_5_lines(self):
        goal = "测试收据"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()

            rc, out, _ = _capture(ask, [goal, "--root", str(root)])
            self.assertEqual(rc, 0)
            lines = out.strip().split("\n")
            self.assertLessEqual(len(lines), 5)
            self.assertIn("已受理", out)
            self.assertIn("工作组", out)
            self.assertIn("进度", out)
            self.assertIn("成果", out)
        finally:
            tmp.cleanup()
            _cleanup_offline()

    def test_auto_admit_params_frozen(self):
        goal = "参数冻结测试"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()

            rc, out, _ = _capture(ask, [goal, "--root", str(root),
                                        "--json"])
            self.assertEqual(rc, 0)
            obj = json.loads(out)
            self.assertEqual(obj["autonomy"], "auto-admit")
            self.assertEqual(obj["state"], "admitted")
            self.assertIn("workers", obj)
            self.assertIn("slots", obj)
            # params frozen in the book
            book = orders_mod.OrderBook(root / "orders.jsonl")
            self.assertTrue(book.orders[obj["order_id"]].get("params_hash"))
        finally:
            tmp.cleanup()
            _cleanup_offline()

    def test_hold_drafts(self):
        goal = "hold 测试"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()

            rc, out, _ = _capture(ask, [goal, "--hold", "--root", str(root),
                                        "--json"])
            self.assertEqual(rc, 0)
            obj = json.loads(out)
            self.assertEqual(obj["autonomy"], "hold")
            self.assertEqual(obj["state"], "drafted")
            book = orders_mod.OrderBook(root / "orders.jsonl")
            self.assertEqual(book.orders[obj["order_id"]]["state"], "drafted")
        finally:
            tmp.cleanup()
            _cleanup_offline()

    def test_ls_json_shape(self):
        goal = "ls 测试"
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _offline()
            rc, out, _ = _capture(ask, [goal, "--root", str(root),
                                        "--json"])
            self.assertEqual(rc, 0)
            oid = json.loads(out)["order_id"]
            rc2, out2, _ = _capture(ls, ["--root", str(root), "--json"])
            self.assertEqual(rc2, 0)
            rows = json.loads(out2)["orders"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["order_id"], oid)
            self.assertEqual(rows[0]["state"], "admitted")
        finally:
            tmp.cleanup()
            _cleanup_offline()


class OpenOrderTest(unittest.TestCase):
    """#5: open 定位 deliver/<oid>/brief.html."""

    def test_open_missing_stderr(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            rc, _, err = _capture(open_order, ["o1", "--root", str(root)])
            self.assertEqual(rc, 1)
            self.assertIn("deliver/o1/brief.html", err)
        finally:
            tmp.cleanup()

    def test_open_print_only(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            brief = root / "deliver" / "o1" / "brief.html"
            brief.parent.mkdir(parents=True)
            brief.write_text("<html></html>", encoding="utf-8")
            rc, out, _ = _capture(open_order, ["o1", "--root", str(root),
                                               "--print"])
            self.assertEqual(rc, 0)
            self.assertEqual(out.strip(), str(brief))
        finally:
            tmp.cleanup()

    def test_open_calls_injected_opener(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            brief = root / "deliver" / "o2" / "brief.html"
            brief.parent.mkdir(parents=True)
            brief.write_text("<html></html>", encoding="utf-8")
            opened = []
            rc = open_order(["o2", "--root", str(root)],
                            opener=lambda p: opened.append(p) or True)
            self.assertEqual(rc, 0)
            self.assertEqual(opened, [str(brief)])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
