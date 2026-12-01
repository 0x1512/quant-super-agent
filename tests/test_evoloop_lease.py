"""Evoloop × store leases — v0.3.0 Phase 2 matrix #7 (§1.7).

The Phase-1 fencing machinery (audit C-1's BEGIN IMMEDIATE write path)
gets its FIRST PRODUCTION CALLER here. Pinned:

* round-start heartbeat + the two round-end fenced writes
  (set_order_summary / save_checkpoint_fenced) run under the worker's
  fencing token;
* after a takeover, the OLD worker's heartbeat AND both fenced writes
  are hard-rejected (LeaseLostError) — double rejection, not warnings;
* a LeaseLostError mid-run leaves the results ledger untouched (the
  stale token must not be able to append even one line);
* resume rebuilds slot state from the checkpoint and records the
  takeover boundary as a ``lease_lost`` ledger row (written by the NEW
  worker — the dead predecessor wrote nothing);
* a rolled-back ledger (fewer lines than the checkpoint cursor) is
  rebuilt FROM THE LEDGER — the ledger is the factual source.
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from qsa import evoloop as E
from qsa import store as S
from qsa.evoloop import EvolutionLoop, acquire_worker_lease

from test_evoloop_core import tiny_inputs, GOOD_FACTOR


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class LeaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-evo-lease-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = FakeClock()
        # the store shares the loop's clock domain (Phase 1 lesson: a
        # wall-clock store judging fake-clock leases mis-decides expiry)
        self.store = S.Store(self.tmp / "state.db", clock=self.clock)
        self.addCleanup(self.store.close)
        self.store.create_order("o1", thread_id="t1")
        self.inputs = tiny_inputs()
        self.brief = E.build_failure_brief(self.tmp / "gy.json")

    def loop(self, worker_id, token, **kw):
        kw.setdefault("max_rounds", 50)
        return EvolutionLoop(
            self.tmp / f"wt-{worker_id}", lambda b, f: GOOD_FACTOR,
            inputs=self.inputs, clock=self.clock, store=self.store,
            order_id="o1", worker_id=worker_id, fencing_token=token,
            lease_ttl_s=30.0, graveyard_path=self.tmp / "gy.json", **kw)

    def summaries(self):
        row = self.store.get_order("o1")
        return json.loads(row["summary_json"]) if row["summary_json"] else None

    def checkpoints(self):
        out = []
        seq = 1
        while True:
            cp = self.store.load_checkpoint("o1", seq)
            if cp is None:
                break
            out.append(cp)
            seq += 1
        return out


class TestRoundFencedWrites(LeaseCase):

    def test_round_end_writes_summary_and_checkpoint_under_token(self):
        token = acquire_worker_lease(self.store, "o1", "wA", ttl_s=30.0,
                                     worktree=self.tmp / "wt-wA")
        self.assertEqual(token, 1)              # fresh order starts at 1
        loop = self.loop("wA", token, max_slots=1, max_rounds=1)
        loop.run(brief=self.brief)
        summary = self.summaries()
        self.assertIsNotNone(summary)
        self.assertEqual(summary["order_id"], "o1")
        self.assertEqual(summary["round"], 1)
        self.assertEqual(summary["slots"][0]["slot_id"], 0)
        self.assertIsNotNone(summary["best_score"])
        cps = self.checkpoints()
        self.assertEqual(len(cps), 1)
        self.assertEqual(cps[0]["seq"], 1)
        self.assertEqual(cps[0]["stage"], "evoloop")
        snap = json.loads(cps[0]["snapshot_json"])
        # the round-end cursor: hypothesis + score rows (the two
        # settlement rows append AFTER the fence, at settle time)
        self.assertEqual(snap["ledger_lines"], 2)
        self.assertEqual(snap["slots"][0]["family"], "momentum")
        lease = self.store.current_lease("o1")
        self.assertEqual(lease["worktree_path"], str(self.tmp / "wt-wA"))

    def test_fenced_checkpoint_hard_rejects_without_lease(self):
        # save_checkpoint_fenced walks the C-1 write path: no live lease
        # matching (worker, token) → LeaseLostError, nothing persisted
        with self.assertRaises(S.LeaseLostError):
            self.store.save_checkpoint_fenced(
                "o1", 1, "evoloop", {"round": 1}, worker_id="ghost",
                fencing_token=99)
        self.assertIsNone(self.store.load_checkpoint("o1"))
        # ...and the unfenced Phase-1 variant is untouched for its
        # existing callers (write lands, no token check)
        self.store.save_checkpoint("o1", 1, "legacy", {"x": 1})
        self.assertEqual(self.store.load_checkpoint("o1")["stage"], "legacy")

    def test_live_lease_refuses_a_second_worker(self):
        acquire_worker_lease(self.store, "o1", "wA", ttl_s=300.0,
                             worktree=self.tmp / "wt-wA")
        with self.assertRaises(E.LeaseBusyError):
            acquire_worker_lease(self.store, "o1", "wB", ttl_s=300.0,
                                 worktree=self.tmp / "wt-wB")


class TestTakeoverSuicide(LeaseCase):                        # matrix #7

    def _run_one_round_then_die(self):
        token_a = acquire_worker_lease(self.store, "o1", "wA", ttl_s=30.0,
                                       worktree=self.tmp / "wt-wA")
        loop_a = self.loop("wA", token_a, max_slots=1, max_rounds=1)
        loop_a.run(brief=self.brief)
        lines_after_a = loop_a.ledger.line_count()
        self.clock.advance(31)                  # wA dies without a word
        res = self.store.takeover_lease("o1", "daemon-patrol", ttl_s=300)
        self.assertTrue(res["taken"])
        self.assertEqual(res["token"], 2)       # monotonic +1
        return loop_a, lines_after_a, token_a

    def test_old_worker_heartbeat_and_writes_double_hard_reject(self):
        loop_a, _, token_a = self._run_one_round_then_die()
        with self.assertRaises(S.LeaseLostError):
            self.store.heartbeat("o1", "wA", fencing_token=token_a,
                                 ttl_s=30.0)
        with self.assertRaises(S.LeaseLostError):
            self.store.set_order_summary("o1", {"late": True},
                                         worker_id="wA",
                                         fencing_token=token_a)
        with self.assertRaises(S.LeaseLostError):
            self.store.save_checkpoint_fenced(
                "o1", 2, "evoloop", {"round": 2}, worker_id="wA",
                fencing_token=token_a)
        # nothing of the zombie landed
        self.assertEqual(len(self.checkpoints()), 1)
        self.assertEqual(self.summaries()["round"], 1)

    def test_lease_lost_means_zero_appends(self):
        loop_a, lines_after_a, _ = self._run_one_round_then_die()
        loop = self.loop("wA", loop_a.fencing_token, max_slots=1)
        with self.assertRaises(S.LeaseLostError):
            loop.run(brief=self.brief)          # round-start heartbeat dies
        self.assertEqual(loop.ledger.line_count(), lines_after_a)
        self.assertEqual(loop.ledger.line_count(),
                         (self.tmp / "wt-wA" / "results.tsv")
                         .read_text().count("\n") - 1)   # header excluded


class TestResume(LeaseCase):

    def test_resume_rebuilds_from_checkpoint_and_marks_lease_lost(self):
        token_a = acquire_worker_lease(self.store, "o1", "wA", ttl_s=30.0,
                                       worktree=self.tmp / "wt-wA")
        loop_a = self.loop("wA", token_a, max_slots=1, max_rounds=2)
        loop_a.run(brief=self.brief)
        best_a = loop_a.slots[0].best_score
        self.assertIsNotNone(best_a)
        self.clock.advance(31)
        token_b = acquire_worker_lease(self.store, "o1", "wB", ttl_s=30.0,
                                       worktree=self.tmp / "wt-wB")
        self.assertEqual(token_b, 2)
        loop_b = self.loop("wB", token_b, max_slots=1)
        snap = loop_b.resume_from_checkpoint()
        self.assertEqual(loop_b.round_no, 2)     # rebuilt round cursor
        self.assertEqual(loop_b.slots[0].best_score, best_a)
        self.assertEqual(loop_b._checkpoint_seq, 2)
        # the takeover boundary is a ledger row, written by the NEW worker
        lost = [r for r in loop_b.ledger.raw_rows()
                if r["event"] == "lease_lost"]
        self.assertEqual(len(lost), 1)
        self.assertEqual(lost[0]["slot"], "-")
        # B continues the loop: round 3, fenced writes succeed under
        # token 2, checkpoint seq advances
        loop_b.run_round(self.brief)
        cps = self.checkpoints()
        self.assertEqual(cps[-1]["seq"], 3)
        self.assertEqual(self.summaries()["round"], 3)

    def test_rolled_back_ledger_rebuilds_from_ledger_truth(self):
        token_a = acquire_worker_lease(self.store, "o1", "wA", ttl_s=30.0,
                                       worktree=self.tmp / "wt-wA")
        loop_a = self.loop("wA", token_a, max_slots=1, max_rounds=2)
        loop_a.run(brief=self.brief)
        cp_lines = json.loads(
            self.store.load_checkpoint("o1")["snapshot_json"])["ledger_lines"]
        path = loop_a.ledger.path
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        # the worktree ROLLED BACK below the checkpoint cursor: only the
        # header + round-1 rows survive (hypothesis + score)
        path.write_text("".join(lines[:3]), encoding="utf-8")
        self.assertLess(loop_a.ledger.line_count(), cp_lines)
        self.clock.advance(31)
        token_b = acquire_worker_lease(self.store, "o1", "wB", ttl_s=30.0,
                                       worktree=self.tmp / "wt-wB")
        loop_b = self.loop("wB", token_b, max_slots=1)
        loop_b.resume_from_checkpoint()
        # the checkpoint claimed cp_lines; the ledger has fewer → the
        # LEDGER won: state matches what the ledger can prove
        self.assertEqual(loop_b.slots[0].family, "momentum")
        self.assertIsNotNone(loop_b.slots[0].best_score)
        self.assertEqual(loop_b.round_no, 1)
        # B appends (torn-prefix discipline keeps the file coherent) and
        # continues: next fenced checkpoint reflects the ledger truth
        n_before = loop_b.ledger.line_count()
        loop_b.run_round(self.brief)
        self.assertEqual(loop_b.ledger.line_count(), n_before + 2)


if __name__ == "__main__":                                     # pragma: no cover
    unittest.main()
