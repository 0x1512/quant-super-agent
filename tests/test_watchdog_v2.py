"""Watchdog v2 tests — v0.3.0 Phase 2 matrix #13-#17 (dimension 9).

Layer1 hard rules (W1-W4) each get a positive and a negative case, the
tick budget assertion (<0.3s), the Layer2 spin pure function (6-round
microtune fires / 5 rounds does not / structured columns only), the
daemon opt-in wiring, the F-4 structured incident fields, and the
explain subcommand (text + --json + gateway fallback + legacy argv
untouched). All offline (red line 3): injected clocks, tmp dirs, an
unreachable 127.0.0.1 endpoint for the gateway-fallback case — no
network. Everything lives in this NEW file (red line 2).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qsa import daemon as dm                                     # noqa: E402
from qsa import store as S                                       # noqa: E402
from qsa import watchdog as W                                    # noqa: E402
from qsa.evoloop import ResultsLedger                            # noqa: E402


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> float:
        self.now += dt
        return self.now


class V2Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qsa-wdv2-"))
        self.addCleanup(self._cleanup)
        self.clock = FakeClock()
        self.store = S.Store(self.tmp / "qsa.db", clock=self.clock)
        self.addCleanup(self.store.close)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _incidents(self) -> list[dict]:
        p = self.tmp / "watchdog" / "incidents.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in
                p.read_text("utf-8").splitlines() if x.strip()]

    def _daemon_incidents(self) -> list[dict]:
        p = self.tmp / "daemon" / "incidents.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in
                p.read_text("utf-8").splitlines() if x.strip()]

    def _write_fib_metrics(self, silent: int = 0, blocked: int = 0):
        d = self.tmp / "work" / "fib"
        d.mkdir(parents=True, exist_ok=True)
        (d / "metrics.json").write_text(json.dumps({
            "gate": {"injections_silent_passed": silent,
                     "honest_blocked": blocked}}), encoding="utf-8")

    def _book(self, *events: dict):
        with (self.tmp / "orders.jsonl").open("w", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")

    def _running_order_with_budget(self, oid: str, budget: dict):
        self.store.create_order(oid, status="running")
        self.store.acquire_lease(oid, "w1", ttl_s=300)
        self.store.set_order_summary(oid, {"round": 1, "budget": budget},
                                     worker_id="w1", fencing_token=1)


def _score_rows(n: int, base: float = 0.5, delta: float = 1e-6,
                family: str = "momentum", frozen: bool = False):
    """A microtune shape: n score rows, adjacent |Δscore| < 1e-4, the
    code hash changing each round (unless frozen) inside one family."""
    rows = []
    for i in range(n):
        rows.append({"round": i + 1, "slot": 0, "event": "score",
                     "code_hash": ("aaaa" if frozen else f"h{i:04d}"),
                     "score": base + delta * i,
                     "note": f"family={family};lineage=0"})
    return rows


class TestW1FibTamper(V2Case):
    def test_silent_pass_or_blocked_honest_fires(self):
        self._write_fib_metrics(silent=1)
        rows = W.layer1_tick(self.tmp, store=self.store, clock=self.clock)
        self.assertEqual([r["attribution"] for r in rows], ["fib_tamper"])
        inc = self._incidents()[0]
        self.assertEqual(inc["judge"], "gate")
        self.assertEqual(inc["injections_silent_passed"], 1)

    def test_clean_surface_and_missing_file_stay_silent(self):
        self._write_fib_metrics(silent=0, blocked=0)
        self.assertEqual(W.layer1_tick(self.tmp, store=self.store,
                                       clock=self.clock), [])
        self.assertEqual(W.layer1_tick(self.tmp, store=None), [])
        self.assertEqual(self._incidents(), [])


class TestW2IllegalState(V2Case):
    def test_illegal_edge_in_the_book_is_attributed(self):
        self._book({"type": "create", "order_id": "o1"},
                   {"type": "transition", "order_id": "o1", "to": "queued"})
        rows = W.layer1_tick(self.tmp, store=None)
        self.assertEqual([r["attribution"] for r in rows],
                         ["illegal_transition"])
        self.assertEqual((rows[0]["from"], rows[0]["to"]),
                         ("drafted", "queued"))

    def test_legal_replay_is_silent(self):
        self._book({"type": "create", "order_id": "o1"},
                   {"type": "transition", "order_id": "o1", "to": "admitted"},
                   {"type": "transition", "order_id": "o1", "to": "running"})
        self.assertEqual(W.layer1_tick(self.tmp, store=None), [])
        self.assertEqual(self._incidents(), [])

    def test_store_and_book_disagreement_is_structured(self):
        self._book({"type": "create", "order_id": "o1"},
                   {"type": "transition", "order_id": "o1", "to": "admitted"},
                   {"type": "transition", "order_id": "o1", "to": "running"})
        self.store.create_order("o1", status="settled")
        rows = W.layer1_tick(self.tmp, store=self.store, clock=self.clock)
        mis = [r for r in rows if r["attribution"] == "illegal_transition"
               and r.get("from") == "running"]
        self.assertEqual(len(mis), 1)
        self.assertEqual(mis[0]["to"], "settled")


class TestW3Budget(V2Case):
    def test_worker_reported_budget_exhaustion_suggests_settle(self):
        self._running_order_with_budget(
            "o1", {"max_rounds": 5, "rounds_used": 5, "llm_calls": 3,
                   "max_llm_calls": 10, "wall_clock_s": None,
                   "elapsed_s": 1.0})
        rows = W.layer1_tick(self.tmp, store=self.store, clock=self.clock)
        self.assertEqual([r["attribution"] for r in rows],
                         ["budget_exceeded"])
        self.assertEqual(rows[0]["which"], "rounds")
        self.assertEqual(rows[0]["suggest"], "settle_early")

    def test_under_budget_stays_silent(self):
        self._running_order_with_budget(
            "o1", {"max_rounds": 5, "rounds_used": 2, "llm_calls": 1,
                   "max_llm_calls": 10, "wall_clock_s": None,
                   "elapsed_s": 1.0})
        self.assertEqual(W.layer1_tick(self.tmp, store=self.store,
                                       clock=self.clock), [])
        self.assertEqual(self._incidents(), [])

    def test_wall_ceiling_without_worker_block(self):
        self.store.create_order("o1", status="running")
        self.clock.advance(10_000)
        rows = W.layer1_tick(self.tmp, store=self.store, clock=self.clock,
                             wall_budget_s=60.0)
        self.assertEqual(rows[0]["which"], "wall")
        self.assertEqual(rows[0]["suggest"], "settle_early")


class TestW4LeaseLost(V2Case):
    def test_double_condition_expiry_is_reported(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)                    # hb AND expiry both past
        rows = W.layer1_tick(self.tmp, store=self.store, clock=self.clock)
        lost = [r for r in rows if r["attribution"] == "lease_lost"]
        self.assertEqual(len(lost), 1)
        self.assertEqual(lost[0]["worker"], "wA")
        self.assertEqual(lost[0]["token"], 1)

    def test_slow_heartbeat_with_future_expiry_is_NOT_expired(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.acquire_lease("o1", "wA", ttl_s=300)
        self.clock.advance(60)                    # heartbeat stale, expiry not
        rows = W.layer1_tick(self.tmp, store=self.store, clock=self.clock)
        self.assertEqual([r for r in rows
                          if r["attribution"] == "lease_lost"], [])

    def test_live_lease_never_reported(self):
        self.store.create_order("o1", thread_id="t1")
        self.store.acquire_lease("o1", "wA", ttl_s=300)
        self.assertEqual(W.layer1_tick(self.tmp, store=self.store,
                                       clock=self.clock), [])
        self.assertEqual(self._incidents(), [])


class TestLayer1TickBudget(V2Case):
    def test_full_pass_under_300ms_on_fixture_state(self):
        self._write_fib_metrics(silent=0)
        self._book({"type": "create", "order_id": "o1"})
        for i in range(20):
            oid = f"o{i:02d}"
            self.store.create_order(oid, status="running")
            self.store.acquire_lease(oid, f"w{i}", ttl_s=3_000)
        start = time.perf_counter()
        W.layer1_tick(self.tmp, store=self.store, clock=self.clock,
                      wall_budget_s=10_000.0)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.3)
        self.assertEqual(self._incidents(), [])   # healthy fixture: silent


class TestSpinCheck(unittest.TestCase):
    def test_six_flat_scores_with_moving_hash_fire_fork(self):
        verdict = W.spin_check(_score_rows(6))
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["suggest"], "fork")
        self.assertEqual(verdict["rounds"], 6)
        self.assertEqual([e["tsv_line"] for e in verdict["evidence"]],
                         [1, 2, 3, 4, 5, 6])

    def test_five_flat_scores_do_not_fire(self):
        self.assertIsNone(W.spin_check(_score_rows(5)))

    def test_a_real_score_jump_breaks_the_flat_run(self):
        rows = _score_rows(6)
        rows[3]["score"] += 0.05                  # real progress mid-window
        self.assertIsNone(W.spin_check(rows))

    def test_mixed_families_do_not_fire(self):
        rows = _score_rows(6)
        rows[4]["note"] = "family=reversal;lineage=0"
        self.assertIsNone(W.spin_check(rows))

    def test_frozen_hash_is_not_the_spin_shape(self):
        # condition 2 requires the code hash to CHANGE — a frozen hash
        # with flat scores is a different (loop-internal) anomaly.
        self.assertIsNone(W.spin_check(_score_rows(6, frozen=True)))

    def test_progress_beyond_eps_in_either_direction(self):
        rows = _score_rows(6)
        rows[5]["score"] -= 0.01                  # a real regression
        self.assertIsNone(W.spin_check(rows))

    def test_round_trips_through_the_real_ledger_parser(self):
        # the input contract: rows from ResultsLedger.raw_rows() — and
        # plain dicts work identically, proving no file/magic-string
        # dependency inside the pure function (matrix #15).
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            led = ResultsLedger(Path(td) / "results.tsv")
            for i, r in enumerate(_score_rows(6)):
                led.append(r["round"], r["slot"], r["event"],
                           code_hash=r["code_hash"], score=r["score"],
                           note=r["note"])
            verdict = W.spin_check(led.raw_rows())
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["suggest"], "fork")


class TestLayer2Tick(V2Case):
    def _worktree_with(self, oid: str, rows):
        wt = self.tmp / "wt" / oid
        wt.mkdir(parents=True, exist_ok=True)
        led = ResultsLedger(wt / "results.tsv")
        for r in rows:
            led.append(r["round"], r["slot"], r["event"],
                       code_hash=r["code_hash"], score=r["score"],
                       note=r["note"])
        return wt

    def test_spin_shape_becomes_a_spin_suspected_incident(self):
        self.store.create_order("o1")
        self.store.acquire_lease("o1", "w1", ttl_s=300,
                                 worktree_path=str(
                                     self._worktree_with("o1",
                                                         _score_rows(6))))
        rows = W.layer2_tick(self.tmp, store=self.store)
        self.assertEqual([r["attribution"] for r in rows],
                         ["spin_suspected"])
        self.assertEqual(rows[0]["suggest"], "fork")
        self.assertEqual(rows[0]["rounds"], 6)
        self.assertTrue(rows[0]["evidence"])

    def test_healthy_ledger_stays_silent(self):
        self.store.create_order("o1")
        self.store.acquire_lease("o1", "w1", ttl_s=300,
                                 worktree_path=str(self._worktree_with(
                                     "o1", _score_rows(3))))
        self.assertEqual(W.layer2_tick(self.tmp, store=self.store), [])
        self.assertEqual(self._incidents(), [])

    def test_missing_ledger_is_skipped_and_NOT_created(self):
        wt = self.tmp / "wt" / "o9"
        wt.mkdir(parents=True)
        self.store.create_order("o9")
        self.store.acquire_lease("o9", "w9", ttl_s=300,
                                 worktree_path=str(wt))
        self.assertEqual(W.layer2_tick(self.tmp, store=self.store), [])
        self.assertFalse((wt / "results.tsv").exists())  # read-only plane


class TestDaemonSpinWatch(V2Case):
    def _spin_wt(self):
        import tempfile
        wt = self.tmp / "wt" / "o1"
        wt.mkdir(parents=True, exist_ok=True)
        led = ResultsLedger(wt / "results.tsv")
        for r in _score_rows(6):
            led.append(r["round"], r["slot"], r["event"],
                       code_hash=r["code_hash"], score=r["score"],
                       note=r["note"])
        return wt

    def test_opt_in_config_sweeps_each_tick(self):
        self.store.create_order("o1")
        self.store.acquire_lease("o1", "w1", ttl_s=300,
                                 worktree_path=str(self._spin_wt()))
        cfg = {"services": [], "lease_store": str(self.tmp / "qsa.db"),
               "spin_watch": True}
        d = dm.Daemon(self.tmp, cfg, tick_s=0.01, clock=self.clock)
        d.run(max_ticks=1)
        self.assertEqual([i["attribution"] for i in self._incidents()
                          if i.get("attribution") == "spin_suspected"],
                         ["spin_suspected"])
        d.close_lease_store()

    def test_no_config_is_a_noop(self):
        self.store.create_order("o1")
        self.store.acquire_lease("o1", "w1", ttl_s=300,
                                 worktree_path=str(self._spin_wt()))
        cfg = {"services": [], "lease_store": str(self.tmp / "qsa.db")}
        d = dm.Daemon(self.tmp, cfg, tick_s=0.01, clock=self.clock)
        d.run(max_ticks=1)
        self.assertEqual([i for i in self._incidents()
                          if i.get("attribution") == "spin_suspected"], [])
        d.close_lease_store()


class TestF4StructuredTakeover(V2Case):
    def _takeover(self, with_checkpoint: bool):
        self.store.create_order("o1", thread_id="t1")
        if with_checkpoint:
            self.store.save_checkpoint("o1", 2, "mine", {"round": 2})
        self.store.acquire_lease("o1", "wA", ttl_s=30)
        self.clock.advance(31)
        d = dm.Daemon(self.tmp, {"services": [],
                                 "lease_store": str(self.tmp / "qsa.db")},
                      tick_s=0.01, clock=self.clock)
        taken = d._lease_patrol_tick()
        d.close_lease_store()
        self.assertEqual(len(taken), 1)

    def test_checkpoint_resume_point_is_structured_and_textual(self):
        self._takeover(with_checkpoint=True)
        inc = [i for i in self._daemon_incidents()
               if i["kind"] == "lease-takeover"][0]
        self.assertEqual(inc["seq"], 2)           # F-4: structured keys
        self.assertEqual(inc["stage"], "mine")
        self.assertIn("seq=2", inc["detail"])     # AND byte-compat detail
        self.assertIn("stage=mine", inc["detail"])

    def test_no_checkpoint_reports_null_never_invented(self):
        self._takeover(with_checkpoint=False)
        inc = [i for i in self._daemon_incidents()
               if i["kind"] == "lease-takeover"][0]
        self.assertIsNone(inc["seq"])
        self.assertIsNone(inc["stage"])
        self.assertIn("no checkpoint", inc["detail"])


class TestExplain(V2Case):
    def _fixture(self) -> str:
        oid = "ORD-fix1"
        self.store.create_order(oid, status="running")
        wt = self.tmp / "wt" / oid
        wt.mkdir(parents=True, exist_ok=True)
        led = ResultsLedger(wt / "results.tsv")
        for r in _score_rows(7):
            led.append(r["round"], r["slot"], r["event"],
                       code_hash=r["code_hash"], score=r["score"],
                       note=r["note"])
        self.store.acquire_lease(oid, "w1", ttl_s=300,
                                 worktree_path=str(wt))
        self.store.set_order_summary(oid, {
            "round": 7, "worktree": str(wt),
            "slots": [{"slot_id": 0, "status": "alive"}]},  # type: ignore
            worker_id="w1", fencing_token=1)
        return oid

    def test_rule_template_verdict_fields(self):
        oid = self._fixture()
        result = W.explain(oid, self.tmp, store=self.store, clock=self.clock)
        for key in ("order_id", "status", "last_round", "slots", "spin",
                    "evidence", "suggestion"):
            self.assertIn(key, result)
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["last_round"], 7)
        self.assertTrue(result["spin"])
        self.assertEqual(result["suggestion"], "fork")
        self.assertEqual(result["by"], "rule")
        sentences = [s for s in result["text"].split("。") if s.strip()]
        self.assertTrue(3 <= len(sentences) <= 5)
        self.assertIn("results.tsv", result["text"])
        self.assertIn("score", result["text"])

    def test_plain_order_without_ledger_is_honest(self):
        self.store.create_order("ORD-empty", status="drafted")
        result = W.explain("ORD-empty", self.tmp, store=self.store,
                           clock=self.clock)
        self.assertFalse(result["spin"])
        self.assertIsNone(result["suggestion"])
        self.assertIn("drafted", result["text"])

    def test_cli_json_face(self):
        oid = self._fixture()
        r = subprocess.run(
            [sys.executable, "-m", "qsa.watchdog", "explain", oid,
             "--root", str(self.tmp), "--db", str(self.tmp / "qsa.db"),
             "--json"],
            capture_output=True, text=True, timeout=60,
            cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(r.returncode, 0, r.stderr)
        face = json.loads(r.stdout)
        for key in ("order_id", "status", "last_round", "slots", "spin",
                    "evidence", "suggestion"):
            self.assertIn(key, face)
        self.assertEqual(face["suggestion"], "fork")

    def test_cli_unknown_order_exits_one(self):
        r = subprocess.run(
            [sys.executable, "-m", "qsa.watchdog", "explain", "ORD-ghost",
             "--root", str(self.tmp)],
            capture_output=True, text=True, timeout=60,
            cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("no data", r.stderr)

    def test_gateway_failure_falls_back_to_template(self):
        oid = self._fixture()
        env = dict(os.environ)
        os.environ["QSA_PROVIDER"] = "gateway"
        os.environ["QSA_GATEWAY_URL"] = "http://127.0.0.1:9/v1"
        try:
            result = W.explain(oid, self.tmp, store=self.store,
                               clock=self.clock)
        finally:
            os.environ.clear()
            os.environ.update(env)
        self.assertEqual(result["by"], "fallback")
        self.assertIn("状态 running", result["text"])  # template text stands

    def test_legacy_argv_semantics_unchanged(self):
        # matrix #17: the --once main mode keeps its exit code and output
        r = subprocess.run(
            [sys.executable, "-m", "qsa.watchdog", "--once",
             "--root", str(self.tmp)],
            capture_output=True, text=True, timeout=60,
            cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tick done", r.stdout)


if __name__ == "__main__":
    unittest.main()
