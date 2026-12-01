"""Lease-patrol sweep→takeover race regression — audit
qsa-v030-phase1-gate-20261201 F-2.

The patrol used to sweep ``expired_leases()`` and then record a takeover
unconditionally. If the worker's late heartbeat renewed the lease inside
the sweep→takeover window, the atomic ``BEGIN IMMEDIATE`` re-read saw a
LIVE lease, refused the takeover (``taken=False``, token = the
still-current holder's) — and the patrol STILL logged a
``lease-takeover`` incident and misreported the ``taken[]`` result. No
wrong eviction, no wrong authorization: pure log distortion, but the
incident log is evidence.

Fix under test: the patrol judges by the ATOMIC takeover result
(``Store.takeover_lease()["taken"]``); a lost race records nothing, a
genuinely dead lease is still taken over (+1 token, incident).

Deterministic construction: the sweep is interposed (single seam) to run
the worker's revival heartbeat AFTER the real sweep returned its rows
but BEFORE the patrol's takeover attempt — the exact race window, in
one thread, no sleeps. Two Store connections (worker / patrol) on one
SQLite file, injected clock, tmp path, offline.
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


class PatrolRaceCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-patrol-race-"))
        self.clock = FakeClock()
        db = self.tmp / "qsa.db"
        # the worker's own connection (writes the leases, revives them)
        self.worker = S.Store(db, clock=self.clock)
        self.addCleanup(self.worker.close)
        self.root = self.tmp / "work"
        self.root.mkdir()
        self.config = {"services": [], "lease_store": str(db)}

    def _incidents(self) -> list[dict]:
        p = self.root / "daemon" / "incidents.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in
                p.read_text("utf-8").splitlines() if x.strip()]

    def _daemon_with_interposed_sweep(self, revive: str | None) -> "dm.Daemon":
        """A daemon whose patrol-store sweep runs the worker's revival
        heartbeat between the real sweep and the takeover attempt — the
        audit's race window, made deterministic."""
        d = dm.Daemon(self.root, self.config, tick_s=0.01, clock=self.clock)
        # same lazy-init shape _lease_patrol_tick uses; injected here so
        # the sweep can be interposed without real sleeping/racing.
        d._lease_store = S.Store(self.config["lease_store"], clock=self.clock)
        real_sweep = d._lease_store.expired_leases

        def sweep_then_maybe_revive():
            rows = real_sweep()               # saw the pre-revival state
            if revive is not None:
                self.worker.heartbeat(revive, "wA",
                                      fencing_token=1, ttl_s=300)
            return rows                       # stale rows: race window

        d._lease_store.expired_leases = sweep_then_maybe_revive
        self.addCleanup(d.close_lease_store)
        return d


class TestPatrolRace(PatrolRaceCase):
    def test_late_heartbeat_wins_race_patrol_records_nothing(self):
        """The audit's F-2 interleaving: sweep saw o1 expired, the
        worker's late heartbeat renewed it, the atomic takeover refused
        — the patrol must record NOTHING (no incident, taken == [])."""
        self.worker.create_order("o1", thread_id="t1")
        self.worker.acquire_lease("o1", "wA", ttl_s=30)       # token 1
        self.clock.advance(31)                 # expired from the sweep's view
        d = self._daemon_with_interposed_sweep(revive="o1")

        taken = d._lease_patrol_tick()

        self.assertEqual(taken, [])            # NOT a takeover — race lost
        lease = self.worker.current_lease("o1")
        self.assertEqual(lease["worker_id"], "wA")       # holder unchanged
        self.assertEqual(lease["fencing_token"], 1)      # token NOT bumped
        self.assertEqual([i for i in self._incidents()
                          if i["kind"] == "lease-takeover"], [])
        # and the store's own atomic result is honest about it:
        res = d._lease_store.takeover_lease("o1", "daemon-patrol", ttl_s=300)
        self.assertFalse(res["taken"])
        self.assertEqual(res["holder"], "wA")

    def test_race_is_per_order_real_takeover_still_recorded(self):
        """The taken-branch must swallow ONLY the lost race: in the same
        sweep, a genuinely dead lease (o2) is still taken over (+1
        token, incident) while the revived one (o1) is left alone."""
        self.worker.create_order("o1", thread_id="t1")
        self.worker.create_order("o2", thread_id="t2")
        self.worker.acquire_lease("o1", "wA", ttl_s=30)       # token 1
        self.worker.acquire_lease("o2", "wA", ttl_s=30)       # token 1
        self.clock.advance(31)
        d = self._daemon_with_interposed_sweep(revive="o1")

        taken = d._lease_patrol_tick()

        # o1 skipped (revived), o2 genuinely taken over
        self.assertEqual(len(taken), 1)
        self.assertEqual(taken[0]["order_id"], "o2")
        self.assertEqual(taken[0]["from_token"], 1)
        self.assertEqual(taken[0]["token"], 2)          # monotonic +1
        lease1 = self.worker.current_lease("o1")
        self.assertEqual((lease1["worker_id"], lease1["fencing_token"]),
                         ("wA", 1))                     # untouched
        lease2 = self.worker.current_lease("o2")
        self.assertEqual((lease2["worker_id"], lease2["fencing_token"]),
                         ("daemon-patrol", 2))
        inc = [i for i in self._incidents()
               if i["kind"] == "lease-takeover"]
        self.assertEqual(len(inc), 1)                   # only the real one
        self.assertIn("o2", inc[0]["detail"])


if __name__ == "__main__":
    unittest.main()
