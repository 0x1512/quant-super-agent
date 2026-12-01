"""Daemon lease-patrol tests — v0.3.0 Phase 1 integration point.

The patrol is OPT-IN (config ``lease_store``); without it the daemon is
bit-identical to its legacy behavior (asserted here too, so the 576
existing tests' world is untouched).

Acceptance pinned:
* an expired worker lease is taken over by the patrol: fencing token
  monotonically +1, a ``lease-takeover`` incident lands with the
  latest checkpoint seq noted;
* the OLD worker is then dead by construction: its heartbeat (and any
  fenced write) raises LeaseLostError — the suicide path;
* a LIVE lease is never taken over;
* no ``lease_store`` config -> zero patrol activity, no incidents.

Determinism: the STORE's injected clock decides expiry; the daemon
itself stays wall-clock-free for this decision (it only reads).
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qsa import daemon as dm                     # noqa: E402
from qsa import store as S                       # noqa: E402


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> float:
        self.now += dt
        return self.now


class LeasePatrolCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-patrol-"))
        self.clock = FakeClock()
        self.store = S.Store(self.tmp / "qsa.db", clock=self.clock)
        self.addCleanup(self.store.close)
        self.root = self.tmp / "work"
        self.root.mkdir()
        self.config = {"services": [], "lease_store": str(self.tmp / "qsa.db")}

    def _incidents(self) -> list[dict]:
        p = self.root / "daemon" / "incidents.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in
                p.read_text("utf-8").splitlines() if x.strip()]


class TestLeasePatrol(LeasePatrolCase):
    def test_expired_lease_taken_over_token_plus_one(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.save_checkpoint("o1", 2, "mine", {"round": 2})
        self.store.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)                    # wA dies silently
        d = dm.Daemon(self.root, self.config, tick_s=0.01, clock=self.clock)
        taken = d._lease_patrol_tick()
        self.assertEqual(len(taken), 1)
        self.assertEqual(taken[0]["order_id"], "o1")
        self.assertEqual(taken[0]["from_token"], 1)
        self.assertEqual(taken[0]["token"], 2)    # monotonic +1
        lease = self.store.current_lease("o1")
        self.assertEqual(lease["worker_id"], "daemon-patrol")
        self.assertEqual(lease["fencing_token"], 2)
        # the incident carries the resume point (E-2 lesson: structured
        # fields, not string-scanned evidence)
        inc = [i for i in self._incidents() if i["kind"] == "lease-takeover"]
        self.assertEqual(len(inc), 1)
        self.assertIn("seq=2", inc[0]["detail"])
        self.assertIn("stage=mine", inc[0]["detail"])
        d.close_lease_store()

    def test_old_worker_suicide_after_patrol_takeover(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)
        d = dm.Daemon(self.root, self.config, tick_s=0.01, clock=self.clock)
        d._lease_patrol_tick()
        # wA resynchronizes after its crash: heartbeat and writes are
        # HARD-rejected — the worker must kill itself, not retry.
        with self.assertRaises(S.LeaseLostError):
            self.store.heartbeat("o1", "wA", fencing_token=1, ttl_s=30)
        with self.assertRaises(S.LeaseLostError):
            self.store.set_order_summary("o1", {"late": True},
                                         worker_id="wA", fencing_token=1)
        d.close_lease_store()

    def test_live_lease_is_never_taken(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.acquire_lease("o1", "wA", ttl_s=300)
        self.clock.advance(30)                    # slow heartbeat, live lease
        d = dm.Daemon(self.root, self.config, tick_s=0.01, clock=self.clock)
        self.assertEqual(d._lease_patrol_tick(), [])
        self.assertEqual(self.store.current_lease("o1")["worker_id"], "wA")
        self.assertEqual([i for i in self._incidents()
                          if i["kind"] == "lease-takeover"], [])
        d.close_lease_store()

    def test_no_lease_store_config_is_a_noop(self):
        d = dm.Daemon(self.root, {"services": []}, tick_s=0.01,
                  clock=self.clock)
        self.assertEqual(d._lease_patrol_tick(), [])
        self.assertIsNone(d._lease_store)         # store never opened
        self.assertEqual(self._incidents(), [])

    def test_patrol_runs_inside_the_tick_loop(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)
        cfg = dict(self.config)
        cfg["services"] = []                      # no child processes
        d = dm.Daemon(self.root, cfg, tick_s=0.01, clock=self.clock)
        d.run(max_ticks=1)
        self.assertEqual(self.store.current_lease("o1")["fencing_token"], 2)
        kinds = [i["kind"] for i in self._incidents()]
        self.assertIn("lease-takeover", kinds)
        self.assertIn("shutdown", kinds)


if __name__ == "__main__":
    unittest.main()
