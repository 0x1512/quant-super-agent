"""Evoloop core semantics — v0.3.0 Phase 2 dimension 6 (matrix #1-#6).

Pinned here, all offline on injected generators / a fake clock / a tmp
worktree (red line 3):

* #1  three stall rounds → fork in the SAME round (lineage+1, brief
      rebuilt — the forked hypothesis carries a freshly-built digest);
* #2  fork then stall again → kill into the graveyard v2 tiers
      (parked/thin, never a family ban) + slot refill with a new direction;
* #3  syntax/runtime repair gradient bounded 2/lineage and 4/order,
      exhaustion kills the lineage; a sandbox safety refusal is repaired
      ZERO times (direct verdict, the boundary is not negotiated);
* #4  results.tsv is append-only: a simulated crash + resume keeps the
      prefix byte-identical, an unterminated trailing row is skipped;
* #5  each budget ceiling (rounds / wall / llm_calls) forces
      settlement_forced, and forced settlement still walks the verdict
      gate (the gate is called, always — budget ends loops, not gates);
* #6  run_round without a failure_brief raises BEFORE anything happens;
      hypothesis rows pin the brief digest.
"""
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from qsa import evoloop as E
from qsa import graveyard as G
from qsa.evoloop import EvolutionLoop, LoopBudget


def tiny_inputs(n_dates: int = 170, n_tk: int = 12, seed: int = 7):
    # >=10 tickers (monthly_ic_series min_names) and >=6 months (a
    # non-empty OOS slice in offense.eval_signal's 60/20/20 split)
    rng = random.Random(seed)
    dates = [f"2023{1 + i // 28:02d}{1 + i % 28:02d}" for i in
             range(n_dates)]
    tks = [f"T{i}" for i in range(n_tk)]
    px = {tk: 10.0 for tk in tks}
    closes, opens, volumes = {}, {}, {}
    for tk in tks:
        closes[tk], opens[tk], volumes[tk] = {}, {}, {}
        for d in dates:
            px[tk] *= 1 + rng.gauss(0, 0.02)
            closes[tk][d] = round(px[tk], 4)
            opens[tk][d] = round(px[tk] * (1 + rng.gauss(0, 0.004)), 4)
            volumes[tk][d] = round(1e6 * (1 + rng.expovariate(2)), 1)
    return {"closes": closes, "opens": opens, "volumes": volumes,
            "dates": dates}


GOOD_FACTOR = """
def factor(closes, tickers, dates, i):
    out = {}
    for tk in tickers:
        row = closes.get(tk, {})
        vals = []
        for d in dates:
            v = row.get(d)
            if v is not None:
                vals.append(v)
        if len(vals) >= 2 and vals[-2]:
            out[tk] = vals[-1] / vals[-2] - 1
    return out
"""

BAD_SYNTAX = "def factor(closes, tickers, dates, i): return {"
BAD_RUNTIME = """
def factor(closes, tickers, dates, i):
    return {"T0": 1 / 0}
"""
BANNED_CALL = """
def factor(closes, tickers, dates, i):
    return {"T0": eval("1")}
"""


class LoopCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-evo-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.worktree = self.tmp / "wt"
        self.gy = self.tmp / "gy.json"
        self.inputs = tiny_inputs()

    def brief(self):
        return E.build_failure_brief(self.gy)

    def loop(self, gen, repair=None, *, blackboard=None, **kw):
        kw.setdefault("max_rounds", 50)
        loop = EvolutionLoop(self.worktree, gen, repair, inputs=self.inputs,
                             graveyard_path=self.gy, blackboard=blackboard,
                             **kw)
        return loop


class TestStallFork(LoopCase):                                   # matrix #1

    def test_three_stall_rounds_fork_in_same_round(self):
        from qsa.blackboard import Blackboard
        bb = Blackboard(self.tmp / "bb.jsonl")
        gen = lambda brief, family: GOOD_FACTOR                 # noqa: E731
        loop = self.loop(gen, max_slots=1, max_rounds=6, blackboard=bb)
        loop.run_round(self.brief())            # r1: baseline score
        self.assertEqual(loop.slots[0].stall_count, 0)
        loop.run_round(self.brief())            # r2: stall 1
        loop.run_round(self.brief())            # r3: stall 2
        self.assertEqual(loop.slots[0].forks_used, 0)
        # the board moves between rounds; the fork's rebuilt brief must
        # SEE the new entry (rebuild = fresh read, not a cached object)
        bb.post("order_note", "successor note", "prior slot stalled")
        loop.run_round(self.brief())            # r4: stall 3 → fork NOW
        slot = loop.slots[0]
        self.assertEqual(slot.forks_used, 1)    # forked THIS round
        self.assertEqual(slot.lineage, 1)
        self.assertEqual(slot.stall_count, 0)   # design: stall reset on fork
        rows = loop.ledger.raw_rows()
        fork_rows = [r for r in rows if r["event"] == "fork"]
        self.assertEqual(len(fork_rows), 1)
        self.assertEqual(fork_rows[0]["round"], "4")   # same round as trigger
        self.assertEqual(fork_rows[0]["slot"], "0")
        # a NEW hypothesis was generated for the forked lineage, carrying
        # the REBUILT digest (≠ the round-1 digest the caller passed)
        hyp = [r for r in rows if r["event"] == "hypothesis"]
        self.assertEqual(len(hyp), 2)
        r1_digest = E._note_field(hyp[0]["note"], "brief")
        fork_digest = E._note_field(hyp[1]["note"], "brief")
        self.assertNotEqual(r1_digest, fork_digest)
        self.assertEqual(fork_digest, E.build_failure_brief(self.gy, bb)
                         ["digest"])
        # the direction rotated with the lineage (anti-anchoring)
        self.assertNotEqual(E.direction_for(0, 0), E.direction_for(0, 1))
        self.assertEqual(E._note_field(hyp[1]["note"], "family"),
                         E.direction_for(0, 1))


class TestForkThenKill(LoopCase):                                # matrix #2

    def test_fork_then_stall_kills_into_graveyard_and_refills(self):
        gen = lambda brief, family: GOOD_FACTOR                 # noqa: E731
        loop = self.loop(gen, max_slots=1, max_rounds=7)
        loop.run(brief=self.brief())
        # r1 baseline; r2-r4 stall → fork at r4; r5-r7 stall → kill at r7
        slot = loop.slots[0]
        self.assertEqual(slot.status, "killed")
        kills = [r for r in loop.ledger.raw_rows() if r["event"] == "kill"]
        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0]["round"], "7")
        tier = E._note_field(kills[0]["note"], "tier")
        self.assertIn(tier, ("parked", "thin"))   # v2: NO family ban
        yard = G.load(self.gy)
        rec = yard["cells"][slot.family]
        self.assertEqual(rec["tier"], "parked")   # judged fail → parked
        self.assertNotEqual(rec["tier"], "banned")
        # the killed slot refills NEXT round with a fresh lineage
        loop.run_round(self.brief())              # r8
        self.assertEqual(loop.slots[0].status, "alive")
        self.assertEqual(loop.slots[0].lineage, 2)
        self.assertEqual(loop.slots[0].repairs_used, 0)
        self.assertEqual(loop.slots[0].forks_used, 0)
        refill_families = {E._note_field(r["note"], "family")
                           for r in loop.ledger.raw_rows()
                           if r["round"] == "8" and r["event"] == "hypothesis"}
        self.assertEqual(refill_families, {E.direction_for(0, 2)})

    def test_unjudgeable_death_is_thin_not_parked(self):
        # every candidate refused → never judged → thin (data-plane bound)
        gen = lambda brief, family: BANNED_CALL                 # noqa: E731
        loop = self.loop(gen, max_slots=1, max_rounds=3)
        loop.run(brief=self.brief())
        yard = G.load(self.gy)
        rec = list(yard["cells"].values())[0]
        self.assertEqual(rec["tier"], "thin")
        kills = [r for r in loop.ledger.raw_rows() if r["event"] == "kill"]
        self.assertTrue(kills)
        self.assertTrue(all(r["note"].startswith("refused:sandbox")
                            for r in kills))
        self.assertNotIn("repair", [r["event"]
                                    for r in loop.ledger.raw_rows()])

    def test_refill_ceiling_stops_the_kill_refill_churn(self):
        gen = lambda brief, family: BANNED_CALL                 # noqa: E731
        loop = self.loop(gen, max_slots=1, max_rounds=12)
        s = loop.run(brief=self.brief())
        # ceiling = max_slots × MAX_REFILL_FACTOR = 2 refills, then the
        # dead slot stays dead — the loop cannot churn budget forever
        self.assertEqual(loop.slots[0].refills_used, 2)
        self.assertEqual(loop.slots[0].status, "killed")
        hyp_rounds = sorted({r["round"] for r in loop.ledger.raw_rows()
                             if r["event"] == "hypothesis"})
        self.assertEqual(len(hyp_rounds), 3)    # initial + 2 refills
        self.assertEqual(s["forced"], "rounds")


class TestRepairGradient(LoopCase):                              # matrix #3

    def test_runtime_error_repairs_bounded_then_exhaustion_kills(self):
        gen_queue = [BAD_RUNTIME, BAD_RUNTIME, BAD_RUNTIME, BAD_RUNTIME]

        def gen(brief, family):
            return gen_queue.pop(0)

        def repair(code, cls, text, brief):
            return BAD_RUNTIME                  # repairs never help here

        loop = self.loop(gen, repair, max_slots=1, max_rounds=4)
        loop.run(brief=self.brief())
        slot = loop.slots[0]
        self.assertLessEqual(slot.repairs_used, 2)      # lineage budget 2
        self.assertEqual(loop.order_repairs, 4)         # order ceiling hit
        events = [r["event"] for r in loop.ledger.raw_rows()]
        self.assertIn("repair", events)
        self.assertIn("repair_exhausted", events)
        self.assertIn("kill", events)
        exhausted = [r for r in loop.ledger.raw_rows()
                     if r["event"] == "repair_exhausted"]
        self.assertTrue(all("class=runtime" in r["note"] for r in exhausted))

    def test_repair_success_flows_back_to_scoring(self):
        gen_queue = [BAD_RUNTIME]

        def gen(brief, family):
            return gen_queue.pop(0) if gen_queue else BAD_RUNTIME

        def repair(code, cls, text, brief):
            return GOOD_FACTOR                    # first repair fixes it

        loop = self.loop(gen, repair, max_slots=1, max_rounds=2)
        loop.run(brief=self.brief())
        repairs = [r for r in loop.ledger.raw_rows()
                   if r["event"] == "repair"]
        self.assertEqual(len(repairs), 1)
        scores = [r for r in loop.ledger.raw_rows() if r["event"] == "score"]
        self.assertTrue(scores)                   # repaired code got scored
        self.assertEqual(loop.order_repairs, 1)

    def test_sandbox_refusal_zero_repairs_direct_kill(self):
        repairs_attempted = []

        def repair(code, cls, text, brief):
            repairs_attempted.append(cls)
            return GOOD_FACTOR

        loop = self.loop(lambda b, f: BANNED_CALL, repair,
                         max_slots=1, max_rounds=1)
        loop.run(brief=self.brief())
        self.assertEqual(repairs_attempted, [])   # ZERO repair attempts
        rows = loop.ledger.raw_rows()
        kills = [r for r in rows if r["event"] == "kill"]
        self.assertEqual(len(kills), 1)
        self.assertTrue(kills[0]["note"].startswith("refused:sandbox"))
        self.assertEqual(E._note_field(kills[0]["note"], "tier"), "thin")
        self.assertNotIn("repair", [r["event"] for r in rows])

    def test_syntax_error_is_its_own_repair_class(self):
        seen = []

        def repair(code, cls, text, brief):
            seen.append(cls)
            return GOOD_FACTOR

        loop = self.loop(lambda b, f: BAD_SYNTAX, repair,
                         max_slots=1, max_rounds=1)
        loop.run(brief=self.brief())
        self.assertEqual(seen, ["syntax"])


class TestLedgerImmutability(LoopCase):                          # matrix #4

    def test_crash_resume_prefix_byte_identical_and_torn_row_skipped(self):
        gen = lambda brief, family: GOOD_FACTOR                 # noqa: E731
        loop = self.loop(gen, max_slots=1, max_rounds=2)
        loop.run(brief=self.brief())
        path = self.worktree / "results.tsv"
        prefix = path.read_bytes()
        self.assertTrue(prefix.endswith(b"\n"))
        # crash: a torn (unterminated) trailing row lands in the file
        with path.open("a", encoding="utf-8") as fh:
            fh.write("3\t0\tscore\tabc123")       # NO trailing newline
        self.assertEqual(path.read_bytes()[:len(prefix)], prefix)
        # a resumed worker's parser skips the torn row — and keeps the
        # prefix byte-identical when it appends
        loop2 = EvolutionLoop(self.worktree, gen, inputs=self.inputs,
                              max_rounds=2, graveyard_path=self.gy)
        rows = loop2.ledger.raw_rows()
        self.assertEqual([r for r in rows if r["round"] == "3"], [])
        loop2.ledger.append(3, 0, "score", score=0.01, note="resumed")
        after = path.read_bytes()
        self.assertEqual(after[:len(prefix)], prefix)     # PREFIX IMMUTABLE
        self.assertIn(b"resumed\n", after)
        self.assertEqual(len(loop2.ledger.raw_rows()), len(rows) + 1)


class TestBudgetForcedSettlement(LoopCase):                      # matrix #5

    def _forced(self, **kw):
        gate_calls = []

        def gate(row):
            gate_calls.append(row)
            return None, ["fixture: never passes"]

        loop = self.loop(lambda b, f: GOOD_FACTOR, max_slots=1,
                         settle_gate=gate, **kw)
        s = loop.run(brief=self.brief())
        return loop, s, gate_calls

    def test_rounds_ceiling_forces_settlement_through_gate(self):
        loop, s, gate_calls = self._forced(max_rounds=2)
        self.assertEqual(s["forced"], "rounds")
        rows = loop.ledger.raw_rows()
        forced = [r for r in rows if r["event"] == "settlement_forced"]
        self.assertEqual(len(forced), 1)
        self.assertEqual(forced[0]["note"], "budget:rounds")
        self.assertTrue(gate_calls)             # the gate RAN — not skipped
        settled = [r for r in rows if r["event"] == "settled"]
        self.assertTrue(settled)
        self.assertIn("verified=false", settled[0]["note"])

    def test_wall_ceiling_forces_settlement(self):
        clock = {"t": 1000.0}
        loop = self.loop(lambda b, f: GOOD_FACTOR, max_slots=1,
                         max_rounds=50, wall_clock_s=10.0,
                         clock=lambda: clock["t"])

        def slow_generate(brief, family):
            clock["t"] += 6.0                   # each proposal burns wall
            return GOOD_FACTOR

        loop.generate_fn = slow_generate
        s = loop.run(brief=self.brief())
        self.assertEqual(s["forced"], "wall")
        forced = [r for r in loop.ledger.raw_rows()
                  if r["event"] == "settlement_forced"]
        self.assertEqual(forced[0]["note"], "budget:wall")

    def test_llm_calls_ceiling_forces_settlement(self):
        loop, s, _ = self._forced(max_rounds=50, max_llm_calls=2)
        self.assertEqual(s["forced"], "llm_calls")
        self.assertGreaterEqual(loop.budget.llm_calls, 2)
        forced = [r for r in loop.ledger.raw_rows()
                  if r["event"] == "settlement_forced"]
        self.assertEqual(forced[0]["note"], "budget:llm_calls")

    def test_passing_gate_settles_verified(self):
        loop = self.loop(lambda b, f: GOOD_FACTOR, max_slots=1,
                         max_rounds=1,
                         settle_gate=lambda row: ("pass", []))
        s = loop.run(brief=self.brief())
        self.assertEqual(s["forced"], "rounds")   # ceiling forced the settle
        settled = [r for r in loop.ledger.raw_rows()
                   if r["event"] == "settled"]
        self.assertEqual(len(settled), 1)
        self.assertIn("verified=true", settled[0]["note"])
        self.assertEqual(len(s["verified"]), 1)

    def test_no_survivors_is_an_honest_negative(self):
        loop = self.loop(lambda b, f: BANNED_CALL, max_slots=1,
                         max_rounds=1)
        s = loop.run(brief=self.brief())
        self.assertEqual(s["forced"], "rounds")
        settled = [r for r in loop.ledger.raw_rows()
                   if r["event"] == "settled"]
        self.assertEqual(len(settled), 1)
        self.assertIn("negative", settled[0]["note"])
        self.assertEqual(s["verified"], [])


class TestBriefEnforcement(LoopCase):                            # matrix #6

    def test_missing_brief_raises_before_anything(self):
        loop = self.loop(lambda b, f: GOOD_FACTOR, max_slots=1)
        with self.assertRaises(ValueError):
            loop.run_round(None)
        with self.assertRaises(ValueError):
            loop.run_round({"banned": []})              # no digest
        self.assertEqual(loop.ledger.line_count(), 0)   # nothing was written
        self.assertEqual(loop.round_no, 0)

    def test_hypothesis_row_pins_brief_digest(self):
        loop = self.loop(lambda b, f: GOOD_FACTOR, max_slots=1,
                         max_rounds=1)
        brief = self.brief()
        loop.run(brief=brief)
        hyp = [r for r in loop.ledger.raw_rows()
               if r["event"] == "hypothesis"]
        self.assertEqual(len(hyp), 1)
        self.assertEqual(E._note_field(hyp[0]["note"], "brief"),
                         brief["digest"])
        self.assertEqual(E._note_field(hyp[0]["note"], "family"),
                         E.direction_for(0, 0))


class TestBriefConstruction(unittest.TestCase):                  # §1.4

    def test_brief_reads_graveyard_tiers_and_blackboard(self):
        import json
        tmp = Path(tempfile.mkdtemp(prefix="qsa-evo-brief-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        gy = tmp / "gy.json"
        yard = G.new_graveyard()
        G.record_verdict(yard, "fam-a", "impl-1", "fail", ["x"], {},
                         "gate", 1)                      # parked
        G.record_verdict(yard, "fam-a", "impl-2", "fail", ["y"], {},
                         "gate", 2)                      # banned (2 impls)
        G.record_verdict(yard, "fam-b", "impl-1", None, ["thin"], {},
                         "gate", 1)                      # thin
        G.save(gy, yard)
        from qsa.blackboard import Blackboard
        bb = Blackboard(tmp / "bb.jsonl")
        bb.post("data_pitfall", "tushare field trap", "vol vs volume")
        brief = E.build_failure_brief(gy, bb)
        self.assertIn("fam-a", brief["banned"])
        self.assertEqual([p["cell"] for p in brief["parked"]], [])
        self.assertIn("fam-b", [t["cell"] for t in brief["thin"]])
        self.assertEqual(brief["board"][0]["kind"], "data_pitfall")
        self.assertEqual(len(brief["digest"]), 16)
        # determinism: same inputs → same digest
        self.assertEqual(E.build_failure_brief(gy, bb)["digest"],
                         brief["digest"])
        # a moved graveyard → a moved digest (the brief is re-derived)
        yard2 = json.loads(gy.read_text())
        yard2["cells"]["fam-c"] = {"tier": "parked",
                                   "fail_implementations": ["i"],
                                   "implementations": {}, "history": []}
        G.save(gy, yard2)
        self.assertNotEqual(E.build_failure_brief(gy, bb)["digest"],
                            brief["digest"])

    def test_parked_not_banned_single_implementation(self):
        tmp = Path(tempfile.mkdtemp(prefix="qsa-evo-brief2-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        gy = tmp / "gy.json"
        yard = G.new_graveyard()
        G.record_verdict(yard, "fam", "impl-1", "fail", ["x"], {},
                         "gate", 1)
        G.save(gy, yard)
        brief = E.build_failure_brief(gy)
        self.assertEqual(brief["banned"], [])
        self.assertEqual([p["cell"] for p in brief["parked"]], ["fam"])


class TestBudgetClass(unittest.TestCase):

    def test_exhausted_fixed_check_order_and_injected_clock(self):
        clock = {"t": 0.0}
        b = LoopBudget(2, wall_clock_s=10, max_llm_calls=5,
                       clock=lambda: clock["t"])
        self.assertIsNone(b.exhausted())
        b.rounds_used = 2
        self.assertEqual(b.exhausted(), "rounds")   # rounds checked first
        b.rounds_used = 1
        clock["t"] = 10.0
        self.assertEqual(b.exhausted(), "wall")
        clock["t"] = 5.0
        b.llm_calls = 5
        self.assertEqual(b.exhausted(), "llm_calls")
        with self.assertRaises(ValueError):
            LoopBudget(-1)


if __name__ == "__main__":                                     # pragma: no cover
    unittest.main()
