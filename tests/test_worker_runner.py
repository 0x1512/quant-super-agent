"""M1 worker runner: lease→EvolutionLoop→settle→brief→notify→release,
LeaseLost 自杀零追加写, busy 抢占分支, checkpoint 续跑。

Design §5.2 matrix #7. Offline templates, planted inputs, injected clock.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from qsa import evoloop
from qsa import orders as orders_mod
from qsa import store as store_mod
from qsa import worker as worker_mod
from qsa.teamdemo import planted_inputs, offline_repair, GOOD_MOMENTUM


class _StaticGen:
    """Always emits the good momentum template (deterministic)."""

    def __init__(self):
        self.calls = 0

    def __call__(self, brief, family):
        self.calls += 1
        return GOOD_MOMENTUM


def _mk_root(tmpdir):
    root = Path(tmpdir)
    os.environ["QSA_PROVIDER"] = "offline"
    return root


def _mk_admitted_order(root, seed=42):
    """One admitted order + store row + thread binding (ask's face)."""
    params = {"source": "test", "seed": seed}
    book = orders_mod.OrderBook(root / "orders.jsonl")
    oid = book.create("订单测试：动量", params, note="test", origin="machine")
    book.admit(oid, params)
    st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
    st.create_order(oid, thread_id=f"test:{oid}",
                    params_hash=book.param_hash(params),
                    autonomy_mode="auto-admit", status="admitted")
    st.bind_thread(f"test:{oid}", oid, worker_id="-")
    st.close()
    return oid


def _no_brief(root, order_id, results, worktree):
    return None


def _no_notify(kind, order_id, payload):
    return None


class WorkerRunnerSettleTest(unittest.TestCase):
    """settle→summary(fenced)→brief→notify→release 顺序与终态."""

    def test_settled_order_and_release(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            oid = _mk_admitted_order(root)

            events = []
            res = worker_mod.run_order(
                root, oid, worker_id="w1",
                inputs=planted_inputs(planted=True),
                generate_fn=_StaticGen(), repair_fn=offline_repair,
                write_brief=lambda **kw: events.append(("brief", kw)) or None,
                notify=lambda **kw: events.append(("notify", kw)) or None,
            )

            self.assertEqual(res["status"], "settled")
            self.assertEqual(res["results"]["verdict"], "verified")
            self.assertGreater(res["results"]["oos_ic"], 0.03)

            # brief BEFORE notify, notify BEFORE release
            kinds = [e[0] for e in events]
            self.assertEqual(kinds, ["brief", "notify"])
            self.assertEqual(events[1][1]["kind"], "order_done")

            # book settled
            book = orders_mod.OrderBook(root / "orders.jsonl")
            self.assertEqual(book.orders[oid]["state"], "settled")

            # fenced summary written
            st = store_mod.Store(root / "qsa.db")
            row = st.get_order(oid)
            self.assertIsNotNone(row["summary_json"])
            self.assertIn("verdict", row["summary_json"])

            # lease released — no leftover rows
            self.assertEqual(st.list_leases(), [])
            st.close()

            # results.tsv has a settled row
            tsv = root / "worktrees" / oid / "results.tsv"
            self.assertTrue(tsv.exists())
            self.assertIn("settled", tsv.read_text(encoding="utf-8"))

            # checkpoint left behind for the next order (resume face)
            st2 = store_mod.Store(root / "qsa.db")
            st2.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_already_settled_short_circuit(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            oid = _mk_admitted_order(root)
            res1 = worker_mod.run_order(
                root, oid, worker_id="w1",
                inputs=planted_inputs(planted=True),
                generate_fn=_StaticGen(), repair_fn=offline_repair,
                write_brief=_no_brief, notify=_no_notify)
            self.assertEqual(res1["status"], "settled")
            res2 = worker_mod.run_order(
                root, oid, worker_id="w2",
                inputs=planted_inputs(planted=True),
                generate_fn=_StaticGen(), repair_fn=offline_repair,
                write_brief=_no_brief, notify=_no_notify)
            self.assertEqual(res2["status"], "already_settled")
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_busy_when_lease_taken(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            oid = _mk_admitted_order(root)

            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            evoloop.acquire_worker_lease(st, oid, "w-other", ttl_s=900.0,
                                         worktree=root / "worktrees" / oid)
            st.close()

            res = worker_mod.run_order(
                root, oid, worker_id="w1", clock=lambda: 0.5,
                inputs=planted_inputs(planted=True),
                generate_fn=_StaticGen(), repair_fn=offline_repair,
                write_brief=_no_brief, notify=_no_notify)
            self.assertEqual(res["status"], "busy")
            self.assertIn("w-other", res["reason"])
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


class WorkerLeaseLostTest(unittest.TestCase):
    """LeaseLost 自杀 — 零追加写（不结算、不写简报、不通知、不动租约行）."""

    def test_lease_lost_zero_settle(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            oid = _mk_admitted_order(root)

            heartbeat_calls = [0]

            class FlakyStore(store_mod.Store):
                """Real store; the 2nd heartbeat rejects the token —
                exactly the takeover-by-successor contract, staged
                deterministically."""

                def heartbeat(self, order_id, worker_id, *, fencing_token,
                              ttl_s):
                    heartbeat_calls[0] += 1
                    if heartbeat_calls[0] >= 2:
                        raise store_mod.LeaseLostError(
                            f"heartbeat rejected: order {order_id!r} "
                            f"no longer held by {worker_id!r}")
                    return super().heartbeat(order_id, worker_id,
                                             fencing_token=fencing_token,
                                             ttl_s=ttl_s)

            st = FlakyStore(root / "qsa.db", clock=lambda: 0.0)
            events = []
            res = worker_mod.run_order(
                root, oid, worker_id="w1", store=st, max_rounds=3,
                inputs=planted_inputs(planted=False),   # forces round 2
                generate_fn=_StaticGen(), repair_fn=offline_repair,
                write_brief=lambda **kw: events.append(("brief", kw)),
                notify=lambda **kw: events.append(("notify", kw)))
            self.assertEqual(res["status"], "lease_lost")

            # suicide protocol: no settle-path writes at all. (Round 1's
            # fenced summary is a PRE-loss write and legitimately exists;
            # the settle summary — verdict key — and the book settle must
            # not.)
            self.assertEqual(events, [], msg="brief/notify after lease loss")
            summ = st.get_order(oid)["summary_json"]
            if summ is not None:
                obj = json.loads(summ)
                self.assertNotIn("verdict", obj,
                                 msg="settle summary written after loss")
                self.assertEqual(obj.get("round"), 1)

            book = orders_mod.OrderBook(root / "orders.jsonl")
            self.assertNotEqual(book.orders[oid]["state"], "settled")

            tsv = root / "worktrees" / oid / "results.tsv"
            if tsv.exists():
                self.assertNotIn("settled",
                                 tsv.read_text(encoding="utf-8"))

            # the dead worker must NOT touch the lease row (the
            # successor's takeover boundary is someone else's story)
            leases = st.list_leases()
            self.assertEqual(len(leases), 1)
            self.assertEqual(leases[0]["worker_id"], "w1")
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


class WorkerCLIArgvTest(unittest.TestCase):
    def test_worker_help(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as se:
            worker_mod.main(["--help"])
        self.assertEqual(se.exception.code, 0)
        self.assertIn("worker", buf.getvalue())
        self.assertIn("--order", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
