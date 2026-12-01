"""Router physical-isolation tests — v0.3.0 Phase 1 acceptance.

The G-1 pilot lesson (a model re-queued work against an explicit
operator instruction because its tool surface had no permission
layering) is pinned here as CONSTRUCTION assertions, per design §B-3:

1. the router's toolbox tool-name set has an EMPTY intersection with
   the forbidden capability list (no execution/write tool registered);
2. every forbidden capability is unreachable as a router attribute
   (getattr -> None) — a confused caller cannot duck-type its way in;
3. the router's whole export surface (dir()) contains none of the
   store's write-method names — no store write function is reachable
   from the decision plane (inspect-level check, not a naming hope).

Plus the thread-subscription DIRECT path: a bound thread bypasses the
decision plane entirely (decide_count stays EXACTLY 0); an unbound
thread goes through decide() (count increments); and the whitelist
itself refuses to register a forbidden tool (PermissionError).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qsa import router as R                    # noqa: E402
from qsa import store as S                     # noqa: E402


class FakeClock:
    """Deterministic clock (same double as test_store_core's)."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


class IsoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-iso-"))
        self.clock = FakeClock()
        self.store = S.Store(self.tmp / "qsa.db", clock=self.clock)
        self.addCleanup(self.store.close)


# The store's write-side method names (the capability set a decision
# plane must NOT be able to reach).
_STORE_WRITES = (
    "record_trigger", "mark_trigger", "create_order", "set_order_summary",
    "acquire_lease", "heartbeat", "bind_thread", "enqueue_outbox",
    "record_outbox_result", "save_checkpoint",
)


class TestRouterZeroExecution(IsoCase):
    def _router(self) -> R.Router:
        r = R.Router(store=self.store)
        r.toolbox.register("subscription_lookup",
                           lambda tid: self.store.lookup_subscription(tid))
        r.toolbox.register("blackboard_recall", lambda q: [])
        r.toolbox.register("dispatch_submit", lambda card: None)
        return r

    def test_toolbox_intersects_forbidden_list_is_empty(self):
        r = self._router()
        self.assertEqual(r.toolbox.names() & set(R.FORBIDDEN_TOOLS), set())
        # and the toolbox holds exactly the whitelisted four
        self.assertEqual(r.toolbox.names(), set(R.ROUTER_TOOL_WHITELIST))

    def test_forbidden_capability_unreachable_as_attribute(self):
        r = self._router()
        for name in R.FORBIDDEN_TOOLS:
            self.assertIsNone(getattr(r, name, None),
                              f"router exposes forbidden {name!r}")
            self.assertIsNone(getattr(r.toolbox, name, None),
                              f"toolbox exposes forbidden {name!r}")

    def test_store_write_surface_unreachable(self):
        r = self._router()
        # (a) via the toolbox: nothing that maps to a store write
        for name in r.toolbox.names():
            fn = r.toolbox.get(name)
            if fn is None:
                continue
            # the only store object reachable is the read-only view
            self.assertNotIsInstance(fn, S.Store)
        view = r.toolbox.get("store_query")
        self.assertIsInstance(view, R._StoreReadOnly)
        for w in _STORE_WRITES:
            self.assertFalse(hasattr(view, w),
                             f"store read-only view leaks {w!r}")
        # (b) via the router's whole export surface (inspect-level)
        surface = set(dir(r)) | set(dir(r.toolbox))
        self.assertEqual(surface & set(_STORE_WRITES), set())
        # (c) and the store itself is NOT an attribute of the router
        self.assertIsNone(getattr(r, "store", None))

    def test_whitelist_refuses_to_register_forbidden_tool(self):
        r = R.Router(store=self.store)
        with self.assertRaises(PermissionError):
            r.toolbox.register("backtest", lambda *a, **k: None)
        with self.assertRaises(PermissionError):
            r.toolbox.register("acquire_lease", self.store.acquire_lease)
        # nothing was registered by the refused calls
        self.assertEqual(r.toolbox.names() & set(R.FORBIDDEN_TOOLS), set())


class TestThreadDirect(IsoCase):
    def _bound_router(self):
        self.store.create_order("o1", thread_id="t1")
        worker = {"calls": []}
        self.store.acquire_lease("o1", "wA", ttl_s=300)
        self.store.bind_thread("t1", "o1", "wA")
        r = R.Router(store=self.store)
        r.toolbox.register(
            "subscription_lookup",
            lambda tid: self.store.lookup_subscription(tid))
        r.toolbox.register("dispatch_submit", worker["calls"].append)
        return r, worker

    def test_bound_thread_bypasses_decide_entirely(self):
        r, worker = self._bound_router()
        card = r.deliver({"thread_id": "t1", "text": "收紧换手率约束"})
        self.assertEqual(r.decide_count, 0)          # the exact assertion
        self.assertEqual(card["via"], "thread_direct")
        self.assertEqual(card["worker_id"], "wA")
        self.assertEqual(card["order_id"], "o1")
        self.assertEqual(len(worker["calls"]), 1)    # reached the worker

    def test_unbound_thread_goes_through_decide(self):
        r, worker = self._bound_router()
        card = r.deliver({"thread_id": "fresh-idea", "text": "新想法"})
        self.assertEqual(r.decide_count, 1)
        self.assertEqual(card["via"], "router_decide")

    def test_decide_count_accumulates_only_on_decisions(self):
        r, worker = self._bound_router()
        r.deliver({"thread_id": "t1", "text": "追问1"})     # direct: no count
        r.deliver({"thread_id": "t1", "text": "追问2"})     # direct: no count
        r.deliver({"thread_id": "t9", "text": "新单"})       # decide: +1
        self.assertEqual(r.decide_count, 1)
        r.deliver({"thread_id": "t10", "text": "再来一单"})  # decide: +1
        self.assertEqual(r.decide_count, 2)
        self.assertEqual(len(r.dispatched), 4)

    def test_worker_sees_only_direct_cards_not_decisions(self):
        # the holding worker is reached by the direct path with its own
        # order_id — cross-thread messages never leak into its lane.
        r, worker = self._bound_router()
        r.deliver({"thread_id": "t1", "text": "追问"})
        r.deliver({"thread_id": "other", "text": "别的事"})
        direct = [c for c in worker["calls"] if c["via"] == "thread_direct"]
        self.assertEqual(len(direct), 1)
        self.assertEqual(direct[0]["order_id"], "o1")


if __name__ == "__main__":
    unittest.main()
