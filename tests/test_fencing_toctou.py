"""Fenced-write TOCTOU regression — audit qsa-v030-phase1-gate-20261201 C-1.

The audit's finding: ``_fenced_write`` used to run its token-recheck
SELECT in autocommit (the sqlite3 legacy driver only opens the implicit
transaction at the first DML), so between the validation and the UPDATE
another connection could ``BEGIN IMMEDIATE``, take the lease over
(token +1) and commit — and the stale-token write still landed. A zombie
write: exactly what fencing exists to make impossible.

Fix under test: the fenced write now BEGINs IMMEDIATE — the write lock
is held from the first statement, so no takeover can interleave between
the validation and the write; a caller whose lease was already taken
over is hard-rejected with LeaseLostError and leaves zero residue.

Both tests use TWO Store connections on one SQLite file with separate
injected clock domains (worker A suspended while the takeover side's
clock moved on — how the race looks in production), tmp path, offline,
deterministic.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qsa import store as S                     # noqa: E402


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> float:
        self.now += dt
        return self.now


class TwoConnectionCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-toctou-"))
        self.clock_a = FakeClock(start=1000.0)   # worker A's domain
        self.clock_b = FakeClock(start=1000.0)   # takeover side's domain
        db = self.tmp / "qsa.db"
        self.a = S.Store(db, clock=self.clock_a)
        self.b = S.Store(db, clock=self.clock_b)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)
        # fast-fail B's lock waits so the mutual-exclusion assertion is
        # quick; production keeps busy_timeout=5000 (it would then simply
        # WAIT for the fenced write to commit — same verdict, slower).
        self.b._conn.execute("PRAGMA busy_timeout=20")
        self.a.create_order("o1", thread_id="t1")


class TestFencingToctou(TwoConnectionCase):
    def test_stale_token_write_after_takeover_hard_rejected_zero_residue(self):
        """The order's literal scenario: A holds an old token, B takes
        over, A's write must LeaseLostError and leave zero residue.

        A's clock domain still reads 1000 (pre-expiry) — the partitioned
        clock proves the rejection comes from TOKEN fencing, not from
        A's own expiry check.
        """
        tok_a = self.a.acquire_lease("o1", "wA", ttl_s=30)     # token 1
        self.assertEqual(tok_a, 1)
        self.clock_b.advance(31)          # B's domain: lease expired
        tok_b = self.b.acquire_lease("o1", "wB", ttl_s=300)    # takeover: token 2
        self.assertEqual(tok_b, 2)
        self.assertEqual(self.b.current_lease("o1")["worker_id"], "wB")

        with self.assertRaises(S.LeaseLostError):
            self.a.set_order_summary("o1", {"zombie": True},
                                     worker_id="wA", fencing_token=tok_a)
        # zero residue: the summary is untouched, the lease untouched.
        self.assertIsNone(self.a.get_order("o1")["summary_json"])
        lease = self.b.current_lease("o1")
        self.assertEqual(lease["worker_id"], "wB")
        self.assertEqual(lease["fencing_token"], 2)

    def test_takeover_cannot_interleave_inside_an_in_flight_fenced_write(self):
        """The TOCTOU window itself. ``fn`` is the hook the audit's
        interleaving lands in: it runs inside A's fenced write, between
        the token validation and the UPDATE — exactly where a takeover
        used to be able to commit. It must NOT be able to.
        """
        tok_a = self.a.acquire_lease("o1", "wA", ttl_s=30)     # token 1, exp 1030
        self.clock_b.advance(31)          # B's domain: expired from its view
        events = []

        def hostile_fn(cur, tok_now):
            # the audit's interleaving point, deterministic: try to take
            # the lease over from connection B right here.
            try:
                stolen = self.b.acquire_lease("o1", "wB", ttl_s=300)
                events.append(f"takeover SUCCEEDED with token {stolen}")
            except sqlite3.OperationalError as e:
                events.append(f"takeover blocked ({e})")
            # A's write proceeds either way (A was live when validated).
            cur.execute("UPDATE orders SET summary_json=? WHERE order_id=?",
                        ('{"by": "wA"}', "o1"))

        self.a._fenced_write("o1", hostile_fn,
                             fencing_token=tok_a, worker_id="wA")

        # the takeover could NOT interleave into the in-flight write
        self.assertEqual(len(events), 1, events)
        self.assertIn("blocked", events[0], events)
        # A was the live holder at write time: its write landed and the
        # lease row is untouched — no token bump slipped in mid-write.
        lease = self.b.current_lease("o1")
        self.assertEqual(lease["worker_id"], "wA")
        self.assertEqual(lease["fencing_token"], 1)
        self.assertEqual(self.a.get_order("o1")["summary_json"],
                         '{"by": "wA"}')
        # B retries AFTER the write commits and now legitimately wins:
        self.assertEqual(self.b.acquire_lease("o1", "wB", ttl_s=300), 2)
        # ...and A's token is stale from here on — hard reject.
        with self.assertRaises(S.LeaseLostError):
            self.a.set_order_summary("o1", {"late": True},
                                     worker_id="wA", fencing_token=tok_a)
        self.assertEqual(self.a.get_order("o1")["summary_json"],
                         '{"by": "wA"}')          # the late write left no trace


if __name__ == "__main__":
    unittest.main()
