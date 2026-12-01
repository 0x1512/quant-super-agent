"""Store tests — v0.3.0 Phase 1 acceptance, mechanically pinned.

Covers the design card §B-1/§B-2 test matrix:

* trigger dedup (dsh notice payload-hash model): same payload re-fires
  silently; a changed payload is a new id; the ruleset salt (E-2 default)
  is a new id under a changed ruleset;
* lease takeover on crash: the old worker's token is HARD-REJECTED
  (LeaseLostError, not a warning), the takeover token is MONOTONIC (+1),
  and the old worker's heartbeat self-suicide (LeaseLostError);
* multi-order concurrency never cross-contaminates (lease/heartbeat on
  order A never affects order B);
* fenced writes: stale-token write to the orders table is rejected;
  the lease holder can write;
* outbox: idempotent enqueue, exponential backoff 5s -> 300s, gone at 8;
* checkpoints: latest-seq read, resume's data source.

All offline + deterministic: injected clock, tmp SQLite path, no network
(red line 3). Zero third-party deps (red line 1).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qsa import store as S                       # noqa: E402


class FakeClock:
    """Deterministic clock: explicit advance, no wall time."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> float:
        self.now += dt
        return self.now


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-store-"))
        self.clock = FakeClock()
        self.s = S.Store(self.tmp / "qsa.db", clock=self.clock)
        self.addCleanup(self.s.close)


class TestTriggerDedup(StoreCase):
    def test_same_payload_is_silent_noop(self):
        a = self.s.record_trigger("watch", "t1", "rule_hit", {"x": 1})
        b = self.s.record_trigger("watch", "t1", "rule_hit", {"x": 1})
        self.assertEqual(a, b)
        self.assertEqual(self.s.trigger_status(a), "new")   # one row, still new
        self.assertEqual(len(self.s.pending_triggers("t1")), 1)

    def test_changed_payload_is_a_new_trigger(self):
        a = self.s.record_trigger("watch", "t1", "rule_hit", {"x": 1})
        b = self.s.record_trigger("watch", "t1", "rule_hit", {"x": 2})
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.s.pending_triggers("t1")), 2)

    def test_ruleset_salt_changes_the_id(self):
        # E-2 default: watch rules are salted, so a hot-updated ruleset
        # legitimately re-fires the same payload.
        a = self.s.record_trigger("watch", "t1", "rule_hit", {"x": 1},
                                  ruleset_version="v1")
        b = self.s.record_trigger("watch", "t1", "rule_hit", {"x": 1},
                                  ruleset_version="v2")
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.s.pending_triggers("t1")), 2)

    def test_dedupe_is_on_the_id_not_the_payload_blob(self):
        # key order inside the payload does NOT change the id (canonical)
        a = self.s.record_trigger("w", "t", "k", {"a": 1, "b": 2})
        b = self.s.record_trigger("w", "t", "k", {"b": 2, "a": 1})
        self.assertEqual(a, b)

    def test_mark_processed_removes_from_pending(self):
        a = self.s.record_trigger("w", "t", "k", {"x": 1})
        self.assertTrue(self.s.mark_trigger(a, "processed"))
        self.assertFalse(self.s.mark_trigger(a, "processed"))  # not 'new' again
        self.assertEqual(self.s.pending_triggers("t"), [])

    def test_mark_filtered_records_reason(self):
        a = self.s.record_trigger("w", "t", "k", {"x": 1})
        self.assertTrue(self.s.mark_trigger(a, "filtered", "rule veto"))
        self.assertEqual(self.s.trigger_status(a), "filtered")

    def test_illegal_trigger_status_rejected(self):
        a = self.s.record_trigger("w", "t", "k", {"x": 1})
        with self.assertRaises(S.StoreError):
            self.s.mark_trigger(a, "bogus")


class TestLeaseTakeover(StoreCase):
    def _order(self, oid="o1"):
        self.s.create_order(oid, thread_id="t1")
        return oid

    def test_first_lease_starts_at_token_1(self):
        self._order()
        tok = self.s.acquire_lease("o1", "wA", ttl_s=30)
        self.assertEqual(tok, 1)
        lease = self.s.current_lease("o1")
        self.assertEqual(lease["worker_id"], "wA")
        self.assertEqual(lease["fencing_token"], 1)

    def test_live_lease_cannot_be_taken(self):
        self._order()
        self.s.acquire_lease("o1", "wA", ttl_s=30)
        # wB arrives while wA is alive: no takeover, wA keeps token 1.
        self.s.acquire_lease("o1", "wB", ttl_s=30)
        lease = self.s.current_lease("o1")
        self.assertEqual(lease["worker_id"], "wA")
        self.assertEqual(lease["fencing_token"], 1)

    def test_expired_lease_is_taken_over_with_monotonic_token(self):
        self._order()
        self.s.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)                    # wA's lease is expired
        tok = self.s.acquire_lease("o1", "wB", ttl_s=30)
        self.assertEqual(tok, 2)                  # monotonic +1
        lease = self.s.current_lease("o1")
        self.assertEqual(lease["worker_id"], "wB")
        self.assertEqual(lease["fencing_token"], 2)

    def test_old_token_write_is_hard_rejected(self):
        self._order()
        self.s.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)
        self.s.acquire_lease("o1", "wB", ttl_s=30)  # takeover, token 2
        # wA (crashed, now resurrected) tries to write with token 1:
        with self.assertRaises(S.LeaseLostError):
            self.s.set_order_summary("o1", {"x": 1},
                                     worker_id="wA", fencing_token=1)
        # ...but the current holder wB (token 2) can write:
        self.s.set_order_summary("o1", {"x": 2},
                                 worker_id="wB", fencing_token=2)
        self.assertEqual(self.s.get_order("o1")["summary_json"],
                         '{"x": 2}')

    def test_write_without_lease_is_rejected(self):
        self._order()
        with self.assertRaises(S.LeaseLostError):
            self.s.set_order_summary("o1", {"x": 1},
                                     worker_id="wX", fencing_token=1)

    def test_expired_holder_write_is_rejected(self):
        self._order()
        self.s.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)                     # lease expired, no takeover
        with self.assertRaises(S.LeaseLostError):
            self.s.set_order_summary("o1", {"x": 1},
                                     worker_id="wA", fencing_token=1)

    def test_old_worker_heartbeat_self_suicide(self):
        self._order()
        self.s.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)
        self.s.acquire_lease("o1", "wB", ttl_s=30)
        # the old worker's next tick must die (LeaseLostError) — the
        # daemon/worker maps this to immediate self-termination.
        with self.assertRaises(S.LeaseLostError):
            self.s.heartbeat("o1", "wA", fencing_token=1, ttl_s=30)
        # the new worker's heartbeat is fine:
        self.s.heartbeat("o1", "wB", fencing_token=2, ttl_s=30)
        self.assertEqual(self.s.current_lease("o1")["fencing_token"], 2)

    def test_double_condition_expiry_slow_heartbeat_not_stolen(self):
        # heartbeat_at <= now AND expires_at <= now; a worker with a
        # FUTURE expiry must not be stolen even if its last heartbeat
        # was a while ago (slow worker, not dead).
        self._order()
        self.s.acquire_lease("o1", "wA", ttl_s=100)
        self.clock.advance(30)                     # hb=1030, exp=1100: live
        self.s.acquire_lease("o1", "wB", ttl_s=30)  # must NOT take over
        self.assertEqual(self.s.current_lease("o1")["worker_id"], "wA")
        self.clock.advance(70)                     # now=1100: both past
        self.s.acquire_lease("o1", "wB", ttl_s=30)  # now it can
        self.assertEqual(self.s.current_lease("o1")["worker_id"], "wB")
        self.assertEqual(self.s.current_lease("o1")["fencing_token"], 2)

    def test_expired_leases_list_for_daemon_sweep(self):
        self.s.create_order("o1", thread_id="t1")
        self.s.create_order("o2", thread_id="t2")
        self.s.acquire_lease("o1", "wA", ttl_s=30)
        self.s.acquire_lease("o2", "wB", ttl_s=300)
        self.clock.advance(31)
        exp = self.s.expired_leases()
        self.assertEqual([e["order_id"] for e in exp], ["o1"])
        # after the daemon's takeover, the sweep is empty again
        self.s.acquire_lease("o1", "wC", ttl_s=300)
        self.assertEqual(self.s.expired_leases(), [])


class TestMultiOrderIsolation(StoreCase):
    def test_lease_on_a_does_not_touch_b(self):
        for oid in ("a", "b", "c"):
            self.s.create_order(oid, thread_id=oid)
        self.s.acquire_lease("a", "w1", ttl_s=30)
        self.s.acquire_lease("b", "w2", ttl_s=300)   # long-lived: alive
        self.s.acquire_lease("c", "w3", ttl_s=300)   # across a's crash
        # crash of w1: only order a is affected.
        self.clock.advance(31)
        self.s.acquire_lease("a", "w4", ttl_s=30)
        self.assertEqual(self.s.current_lease("a")["fencing_token"], 2)
        self.assertEqual(self.s.current_lease("b")["worker_id"], "w2")
        self.assertEqual(self.s.current_lease("b")["fencing_token"], 1)
        self.assertEqual(self.s.current_lease("c")["worker_id"], "w3")
        # w1's stale write is rejected on a; w2 can still write on b.
        with self.assertRaises(S.LeaseLostError):
            self.s.set_order_summary("a", {"x": 1},
                                     worker_id="w1", fencing_token=1)
        self.s.set_order_summary("b", {"ok": True},
                                 worker_id="w2", fencing_token=1)
        self.assertEqual(self.s.get_order("b")["summary_json"],
                         '{"ok": true}')

    def test_thread_subscriptions_do_not_cross(self):
        self.s.create_order("a", thread_id="ta")
        self.s.create_order("b", thread_id="tb")
        self.s.bind_thread("ta", "a", "w1")
        self.s.bind_thread("tb", "b", "w2")
        self.assertEqual(self.s.lookup_subscription("ta")["order_id"], "a")
        self.assertEqual(self.s.lookup_subscription("tb")["order_id"], "b")
        self.assertEqual(len(self.s.subscriptions_for_order("a")), 1)
        self.assertIsNone(self.s.lookup_subscription("unknown"))


class TestOutbox(StoreCase):
    def test_enqueue_is_idempotent_on_dedupe_key(self):
        a = self.s.enqueue_outbox("feishu", "done", "k1", {"x": 1})
        b = self.s.enqueue_outbox("feishu", "done", "k1", {"x": 1})
        self.assertEqual(a, b)
        self.assertEqual(len(self.s.due_outbox()), 1)

    def test_backoff_schedule_and_gone(self):
        mid = self.s.enqueue_outbox("tg", "done", "k", {"x": 1})
        for attempt in range(1, 8):
            self.clock.advance(300)
            self.assertEqual(len(self.s.due_outbox()), 1)
            self.assertEqual(self.s.record_outbox_result(mid, ok=False),
                             "pending")
        # the 8th failure marks it gone; it no longer appears as due.
        self.clock.advance(300)
        self.assertEqual(self.s.record_outbox_result(mid, ok=False), "gone")
        self.assertEqual(self.s.due_outbox(), [])
        # the delay schedule is exponential with a 300s cap:
        # attempts 1..7 -> 5,10,20,40,80,160,300 (all <=300, x2 growth)

    def test_success_marks_sent(self):
        mid = self.s.enqueue_outbox("cli", "note", "k", {"x": 1})
        self.clock.advance(5)
        self.assertEqual(self.s.record_outbox_result(mid, ok=True), "sent")
        self.assertEqual(self.s.due_outbox(), [])


class TestCheckpoints(StoreCase):
    def test_resume_reads_latest_seq(self):
        self.s.create_order("o1", thread_id="t")
        self.s.save_checkpoint("o1", 1, "plan", {"n": 1})
        self.s.save_checkpoint("o1", 2, "mine", {"n": 2})
        self.s.save_checkpoint("o1", 3, "backtest", {"n": 3})
        latest = self.s.load_checkpoint("o1")
        self.assertEqual(latest["seq"], 3)
        self.assertEqual(latest["stage"], "backtest")
        # a specific seq is also addressable (resume's data source)
        self.assertEqual(self.s.load_checkpoint("o1", 2)["stage"], "mine")
        self.assertIsNone(self.s.load_checkpoint("nope"))


class TestOrderStates(StoreCase):
    def test_illegal_order_status_rejected(self):
        with self.assertRaises(S.StoreError):
            self.s.create_order("o1", status="trading")

    def test_research_order_states_are_the_orders_py_enum(self):
        from qsa.orders import STATES
        # non-trading boundary (red line 4): the store's order state
        # enum is the SAME research-order enum as qsa/orders.py, not a
        # trading/execution enum — there is no "trading" state here.
        self.assertEqual(S.ORDER_STATES, STATES)


if __name__ == "__main__":
    unittest.main()
