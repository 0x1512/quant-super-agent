"""F-b (Phase 2 gate audit qsa-v030-phase2-gate-20261201.md): the
byte-level replay pin — the SAME inputs run twice through the lockstep
loop produce a BYTE-IDENTICAL results.tsv (asserted via sha256 over the
raw bytes) and an identical settlement dict.

The audit proved the property with an out-of-repo two-run experiment
(good/bad generator alternating to excite the repair + stall + fork
paths) and asked for it nailed as an in-repo regression test. Why it
must hold (evoloop docstring): every ledger row is uniquely decided by
 ``(round, slot)``, slot order is sorted, the clock is injected and the
generator/repairer are injected callables — offline the loop is a pure
function of (inputs, callables, clock).

All offline (red line 3), NEW file (red line 2); imports the canned
factor fixtures from test_evoloop_core (same-face reuse, zero copies).
"""
from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from qsa import evoloop as E
from qsa.evoloop import EvolutionLoop

from test_evoloop_core import BAD_RUNTIME, GOOD_FACTOR, tiny_inputs


def _one_run(work_root: Path, seed: int = 7) -> tuple[dict, bytes, list[dict]]:
    """One full loop run on its own worktree. The generator alternates
    good / broken (every 3rd proposal is the runtime-error factor) so
    the repair, stall and fork paths are all excited — two identical
    EMPTY ledgers would prove nothing."""
    inputs = tiny_inputs(seed=seed)           # same seed → same inputs
    graveyard = work_root / "gy.json"
    seq = {"n": 0}

    def generate(brief, family):
        seq["n"] += 1
        return GOOD_FACTOR if seq["n"] % 3 else BAD_RUNTIME

    def repair(code, error_class, error_text, brief):
        return GOOD_FACTOR

    loop = EvolutionLoop(work_root / "wt", generate, repair,
                         inputs=inputs, max_rounds=6,
                         graveyard_path=graveyard)
    settlement = loop.run(brief=E.build_failure_brief(graveyard))
    data = (work_root / "wt" / "results.tsv").read_bytes()
    return settlement, data, loop.ledger.raw_rows()


class TestByteLevelReplay(unittest.TestCase):

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-replay-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_two_runs_results_tsv_sha256_identical(self):
        s1, d1, rows1 = _one_run(self.tmp / "a")
        s2, d2, rows2 = _one_run(self.tmp / "b")
        # non-triviality guard: the alternating generator must have
        # exercised repair + fork + forced settlement (audit's method)
        events = {r["event"] for r in rows1}
        self.assertIn("repair", events)
        self.assertIn("fork", events)
        self.assertIn("settlement_forced", events)
        self.assertGreater(len(rows1), 10)
        # the property itself: byte-for-byte, not just row-for-row
        self.assertEqual(hashlib.sha256(d1).hexdigest(),
                         hashlib.sha256(d2).hexdigest())
        self.assertEqual(d1, d2)
        self.assertEqual(s1, s2)              # settlement dict too
        self.assertEqual(len(rows1), len(rows2))

    def test_distinct_inputs_diverge(self):
        # negative control: different seeds MUST produce different
        # bytes — otherwise the equality above proves nothing
        _, d1, _ = _one_run(self.tmp / "a")
        _, d2, _ = _one_run(self.tmp / "c", seed=99)
        self.assertNotEqual(hashlib.sha256(d1).hexdigest(),
                            hashlib.sha256(d2).hexdigest())


if __name__ == "__main__":
    unittest.main()
