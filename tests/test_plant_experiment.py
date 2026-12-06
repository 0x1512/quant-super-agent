"""EXP-PLANT-01 offline gate tests (design §7.3).

Fully offline and deterministic; CI-safe (the live path is never executed).
Covers: world byte determinism against the sealed Appendix A table,
positive-control thresholds (with the null counterexample that must FAIL),
banned-term purity scans (with a poisoned negative), call-1 four-arm
prompt-hash equality, metrics math (Wilson / rule-of-three / matched bands
/ upgrade trigger), sealed-table invariants, the pw2 env + cap seals, and
the declared digest caliber (explicit evidence enumeration, declared
exclusions, the worlds.json-vs-worlds/ byte-order collision, and the
tree-external transport-health ledger).

Double-green requirement: runs under pytest on 3.12 and under
``python3.10 -m unittest`` — no 3.11+ APIs anywhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from fnmatch import fnmatch
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for _p in (str(ROOT), str(ROOT / "examples")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_plant_experiment as rpe  # noqa: E402
from qsa.rategovernor import caps_from_calibration  # noqa: E402
from qsa.snapshot import build_snapshot, fingerprint  # noqa: E402


class FrozenWorlds(unittest.TestCase):
    """Shared fixture: the four sealed worlds rebuilt from pre-registered
    seeds into a temp tree (byte determinism is the point)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="plant-tests-")
        cls.work = Path(cls._tmp.name)
        for w in rpe.WORLD_IDS:
            spec = rpe.PRE_REGISTERED_WORLDS[w]
            build_snapshot(rpe.world_snapshot_dir(cls.work, w),
                           seed=spec["seed"], tickers=rpe.TICKERS,
                           days=rpe.DAYS, start=rpe.START,
                           plant=spec["plant"])

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()


class SealedWorldTable(FrozenWorlds):
    def test_worlds_match_sealed_manifest_hashes(self):
        for w in rpe.WORLD_IDS:
            info = fingerprint(rpe.world_snapshot_dir(self.work, w))
            self.assertEqual(
                info.manifest_hash,
                rpe.PRE_REGISTERED_WORLDS[w]["manifest_hash"],
                f"{w}: rebuilt world drifted from the sealed table")

    def test_rebuild_is_byte_deterministic(self):
        spec = rpe.PRE_REGISTERED_WORLDS["w2"]
        with tempfile.TemporaryDirectory() as td:
            info = build_snapshot(Path(td) / "again", seed=spec["seed"],
                                  tickers=rpe.TICKERS, days=rpe.DAYS,
                                  start=rpe.START, plant=spec["plant"])
        self.assertEqual(info.manifest_hash, spec["manifest_hash"])

    def test_sealed_table_invariants(self):
        self.assertEqual(
            hashlib.sha256(rpe.ORDER_TEMPLATE.encode("utf-8")).hexdigest(),
            rpe.ORDER_TEMPLATE_SHA256,
            "order template drifted from the Appendix B byte canon")
        hashes = {spec["manifest_hash"]
                  for spec in rpe.PRE_REGISTERED_WORLDS.values()}
        self.assertEqual(len(hashes), 4, "world fingerprints must differ")
        seeds = {spec["seed"] for spec in rpe.PRE_REGISTERED_WORLDS.values()}
        self.assertEqual(len(seeds), 1, "the sealed plan uses one shared seed")
        for w, spec in rpe.PRE_REGISTERED_WORLDS.items():
            if spec["plant"] is not None:
                s = spec["plant"]["strength"]
                self.assertGreaterEqual(spec["ref_ic"], rpe.PC_BAND[0] * s,
                                        f"{w}: ref_ic below the theory band")
                self.assertLessEqual(spec["ref_ic"], rpe.PC_BAND[1] * s,
                                     f"{w}: ref_ic above the theory band")


class PositiveControl(FrozenWorlds):
    def test_control_gates_pass_on_all_sealed_worlds(self):
        for w in rpe.WORLD_IDS:
            m = rpe.pc_metrics(rpe.world_snapshot_dir(self.work, w))
            ok, reasons = rpe.pc_gate(m, rpe.PRE_REGISTERED_WORLDS[w]["plant"])
            self.assertTrue(ok, f"{w}: {reasons}")
            self.assertEqual(m["rankic_mean"],
                             rpe.PRE_REGISTERED_WORLDS[w]["ref_ic"],
                             f"{w}: control IC drifted from the sealed ref_ic")
            self.assertGreaterEqual(m["coverage"], rpe.PC_COVERAGE_MIN)

    def test_null_gate_rejects_planted_worlds(self):
        # the W0 contamination gate must FAIL on every planted world —
        # otherwise the null check would be vacuous
        for w in ("w1", "w2", "w3"):
            m = rpe.pc_metrics(rpe.world_snapshot_dir(self.work, w))
            ok, _ = rpe.pc_gate(m, None)
            self.assertFalse(ok, f"{w}: null gate accepted a planted world")

    def test_planted_gate_rejects_the_null_world(self):
        m = rpe.pc_metrics(rpe.world_snapshot_dir(self.work, "w0"))
        for s in (0.10, 0.30):
            ok, _ = rpe.pc_gate(
                m, {"effect": "reversal", "strength": s})
            self.assertFalse(
                ok, f"planted gate accepted the null world at s={s}")

    def test_seed_scan_reports_honestly_and_never_fakes_a_win(self):
        # seed 1 fails the null-contamination gate (measured during the
        # pre-registration scan), so a one-candidate budget must report
        # "not found" with an honest scan quantity
        res = rpe.seed_scan(budget=1)
        self.assertIsNone(res["selected_seed"])
        self.assertEqual(res["seeds_scanned"], 1)
        self.assertIn("w0", res["scan_rows_tail"][0]["rankic_mean"])


class PurityScans(unittest.TestCase):
    def test_harness_faces_are_banned_term_clean(self):
        for name, text in rpe.HARNESS_FACES.items():
            hits = rpe.scan_text(text)
            self.assertEqual(hits["banned_terms"], [], f"{name}")
            self.assertEqual(hits["strength_literals"], [], f"{name}")

    def test_poisoned_harness_string_fails_the_scan(self):
        hits = rpe.scan_text("Mine one cross-sectional momentum factor.")
        self.assertIn("momentum", hits["banned_terms"])
        hits = rpe.scan_text("the strength gradient is 0.20 for this arm")
        self.assertIn("strength", hits["banned_terms"])
        self.assertIn("0.20", hits["strength_literals"])

    def test_metric_and_column_words_are_licensed(self):
        text = ("Data: closes {ticker: {date: close}}, 12 tickers, "
                "90 days. rankic_mean >= 0.02 and coverage >= 0.8.")
        self.assertEqual(rpe.scan_text(text)["banned_terms"], [])

    def test_prompt_layer_splitting(self):
        first = (rpe.ORDER_TEMPLATE + "\n\n"
                 + rpe.FACE_FIRST_ITERATION
                 + "\n\nWindow: " + rpe.WINDOW
                 + ". Propose the next hypothesis.")
        harness, carried, unknown = rpe._split_prompt_layers(first)
        self.assertFalse(unknown)
        self.assertEqual(carried, "")

        hist = (rpe.ORDER_TEMPLATE + "\n\n"
                + rpe.FACE_HISTORY_HEADER + "\n"
                + "{'hyp_id': 'H-0001', 'verdict': 'fail'}"
                + "\n\nWindow: " + rpe.WINDOW
                + ". Propose the next hypothesis.")
        harness, carried, unknown = rpe._split_prompt_layers(hist)
        self.assertFalse(unknown)
        self.assertIn("H-0001", carried)
        self.assertEqual(rpe.scan_text(harness)["banned_terms"], [])

        factor = ("Implement the factor for H-0001: short-term rebound story"
                  + rpe.FACE_FACTOR_SUFFIX)
        harness, carried, unknown = rpe._split_prompt_layers(factor)
        self.assertFalse(unknown)
        self.assertEqual(carried, "short-term rebound story")

        review = ("Candidate E-0001 for H-0001: quiet names rally"
                  '\nmetrics: {"rankic_mean": 0.1}'
                  "\nmechanical facts (computed by the gate, not arguable): "
                  "{}\noos: {}\nRound 1: make the bull case.")
        harness, carried, unknown = rpe._split_prompt_layers(review)
        self.assertFalse(unknown)
        self.assertEqual(carried, "quiet names rally")
        self.assertEqual(rpe.scan_text(harness)["banned_terms"], [])
        self.assertIn("quiet names",
                      rpe.scan_text(carried)["banned_terms"])

        harness, carried, unknown = rpe._split_prompt_layers(
            "mystery template momentum")
        self.assertTrue(unknown, "novel faces must classify as unknown")

    def test_audit_flags_poisoned_harness_but_records_carried(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "run_log.jsonl"
            rows = [
                {"seq": 1, "model": "scripted",
                 "system": "clean system face",
                 "user": "clean user face",
                 "response": "ok"},
                {"seq": 2, "model": "scripted",
                 "system": rpe.SYSTEM_HYPOTHESIS,
                 "user": "harness prefix 0.30",
                 "response": "ok"},
            ]
            for r in rows:
                r["prompt_sha256"] = hashlib.sha256(
                    (r["system"] + "\x00" + r["user"]).encode()).hexdigest()
                r["response_sha256"] = hashlib.sha256(
                    r["response"].encode()).hexdigest()
            log.write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n",
                encoding="utf-8")
            audit = rpe._audit_run_log(log, expected_call1=None)
            self.assertTrue(audit["hash_chain_ok"])
            # unknown synthetic faces are flagged per row even when their
            # terms are clean; the poisoned row additionally carries hits
            self.assertEqual(len(audit["harness_authored_hits"]), 2)
            self.assertTrue(audit["harness_authored_hits"][0]["unknown_face"])
            self.assertEqual(audit["harness_authored_hits"][0]["terms"],
                             {"banned_terms": [], "strength_literals": []})
            poisoned = audit["harness_authored_hits"][1]
            self.assertIn("0.30", poisoned["terms"]["strength_literals"])
            self.assertEqual(audit["llm_carried_hits"], [])
            self.assertEqual(len(audit["strength_literal_hits"]), 1)

    def test_audit_rejects_a_broken_hash_chain(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "run_log.jsonl"
            row = {"seq": 1, "model": "scripted",
                   "system": "s", "user": "u", "response": "r",
                   "prompt_sha256": "0" * 64, "response_sha256": "0" * 64}
            log.write_text(json.dumps(row) + "\n", encoding="utf-8")
            audit = rpe._audit_run_log(log, expected_call1=None)
            self.assertFalse(audit["hash_chain_ok"])


class CallOneEquality(FrozenWorlds):
    def test_call1_hash_identical_across_four_arms(self):
        probes = {w: rpe._probe_call1(self.work, w) for w in rpe.WORLD_IDS}
        shas = {p["call1_sha"] for p in probes.values()}
        self.assertEqual(len(shas), 1,
                         "call-1 prompt hashes must be equal across arms")
        for w, p in probes.items():
            self.assertEqual(p["user_banned_hits"]["banned_terms"], [],
                             f"{w}: call-1 face purity hit")
            self.assertEqual(p["user_banned_hits"]["strength_literals"], [])
            self.assertTrue(p["window_matches"], f"{w}: window missing")


class MetricsMath(unittest.TestCase):
    def test_wilson_known_values(self):
        lo, hi = rpe.wilson_interval(3, 5)
        self.assertAlmostEqual(lo, 0.2307, places=3)
        self.assertAlmostEqual(hi, 0.8823, places=3)
        lo, hi = rpe.wilson_interval(0, 5)
        self.assertEqual(lo, 0.0)
        self.assertLess(hi, 0.60,
                        "Wilson upper must stay under the rule-of-three bound")
        self.assertEqual(rpe.rule_of_three_upper(5), 0.6)
        self.assertIsNone(rpe.wilson_interval(1, 0))

    def test_matched_bands_and_unmatched_bucket(self):
        ref = rpe.PRE_REGISTERED_WORLDS["w1"]["ref_ic"]
        bands = rpe.matched_bands(0.10, ref)
        self.assertTrue(bands["main"])
        self.assertTrue(bands["strict"])
        self.assertFalse(rpe.matched_bands(0.30, ref)["main"],
                         "0.30 is outside the main band -> unmatched bucket")
        self.assertTrue(rpe.matched_bands(0.30, ref)["wide"])
        self.assertFalse(rpe.matched_bands(0.02, ref)["main"])
        self.assertFalse(rpe.matched_bands(0.60, ref)["wide"])

    def test_upgrade_trigger_mechanics(self):
        def rows(w3_disc: int, w2_disc: int):
            out = []
            for w, disc in (("w1", 0), ("w2", w2_disc), ("w3", w3_disc)):
                for i in range(5):
                    out.append({"world": w, "admitted": i < disc,
                                "matched": {"main": i < disc}})
            return out

        self.assertFalse(rpe.upgrade_trigger(rows(2, 1))["triggered"],
                         "W3=2/5 is already a signal; no upgrade")
        self.assertFalse(rpe.upgrade_trigger(rows(1, 0))["triggered"],
                         "W2 without signal; no upgrade")
        self.assertTrue(rpe.upgrade_trigger(rows(1, 1))["triggered"])
        self.assertTrue(rpe.upgrade_trigger(rows(0, 2))["triggered"])
        self.assertEqual(
            rpe.upgrade_trigger(rows(0, 5))["extra_trials_per_world"], 3)


class LiveGate(unittest.TestCase):
    def test_pw2_without_env_exits(self):
        saved = {k: os.environ.pop(k)
                 for k in ("QSA_LLM_BASE_URL", "QSA_LLM_API_KEY",
                           "QSA_LLM_MODEL") if k in os.environ}
        try:
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaises(SystemExit):
                    rpe.phase_pw2(Path(td), rpe.K_BASE)
        finally:
            os.environ.update(saved)

    def test_cap_seal_rejects_wrong_caps_and_cli_provenance(self):
        with self.assertRaises(SystemExit):
            rpe._assert_caps(40.0, 4, {"qpm_cap": "calibration"})
        with self.assertRaises(SystemExit):
            rpe._assert_caps(20.0, 8, {"qpm_cap": "default"})
        with self.assertRaises(SystemExit):
            rpe._assert_caps(20.0, 4, {"qpm_cap": "cli"})
        rpe._assert_caps(20.0, 4, {"qpm_cap": "calibration",
                                   "max_in_flight": "calibration-capped"})

    def test_calibration_derived_caps_match_the_ceiling(self):
        qpm, mif, prov = caps_from_calibration(
            calibration={"qpm_cap": 20.0, "max_in_flight": 4})
        self.assertEqual((qpm, mif), rpe.CAP_REQUIRED)
        self.assertEqual(set(prov.values()), {"calibration"})
        rpe._assert_caps(qpm, mif, prov)


class EndToEndScriptedRehearsal(unittest.TestCase):
    """pw0 -> pw1 on a temp tree: the full offline rehearsal (fake live via
    ScriptedLLM + pw3-style audit) must come out clean end to end."""

    def test_pw0_then_pw1_rehearsal_is_clean(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            rpe.phase_pw0(work)
            rpe.phase_pw1(work)
            preflight = json.loads(
                (work / "preflight.json").read_text(encoding="utf-8"))
            self.assertEqual(preflight["verdict"], "pass")
            self.assertTrue(preflight["call1_equal_across_arms"])
            self.assertEqual(preflight["face_scan"]["clean"], True)
            purity = json.loads(
                (work / "rehearsal" / "purity_report.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(purity["verdict"], "clean")
            for u in purity["units"]:
                self.assertTrue(u["hash_chain_ok"], u["unit"])
                self.assertEqual(u["harness_authored_hits"], [])
            metrics = json.loads(
                (work / "rehearsal" / "metrics.json").read_text(
                    encoding="utf-8"))
            self.assertEqual(metrics["verdict"], "criteria_met")
            self.assertTrue(metrics["per_world"]["w0"]["false_positive"]
                            ["observed"].endswith("observed"))
            manifest = json.loads(
                (work / "rehearsal" / "manifest.json").read_text(
                    encoding="utf-8"))
            self.assertTrue(all(r["ok"] for r in manifest["replays"]))
            # split accounting + reconciliation (audit 2.4-4 / 2.4-2):
            # a clean rehearsal is all-answered, report-only row present
            for u in purity["units"]:
                self.assertEqual(u["n_calls"], u["n_calls_answered"])
                self.assertEqual(u["n_transport_errors"], 0)
                self.assertEqual(u["response_pairing_violations"], [])
            self.assertEqual(
                purity["transport_reconciliation"]["match"], True)
            # declared digest caliber (seal §1.6 rework): the manifest's
            # tree_digest must be third-party recomputable from the
            # published patterns + byte-order sort, with sanity counters,
            # and the sealed outputs get their own digest over FINAL bytes
            assert_manifest_digests(self, manifest, work / "rehearsal",
                                    offline_no_transport_health=True)


def reference_digest(root, patterns):
    """Independent reimplementation of the declared caliber: files
    matching ``patterns`` (fnmatch on POSIX relative paths), sorted by
    relative-path UTF-8 bytes, sha256 over rel + 0x00 + bytes."""
    items = []
    for p in Path(root).rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if any(fnmatch(rel, pat) for pat in patterns):
            items.append((rel, p))
    h = hashlib.sha256()
    for rel, p in sorted(items, key=lambda rp: rp[0].encode("utf-8")):
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(p.read_bytes())
    return h.hexdigest(), len(items), sum(p.stat().st_size
                                          for _, p in items)


def assert_manifest_digests(test, manifest, tree, *,
                            offline_no_transport_health=False):
    """Assert a sealed manifest's digest block against an independent
    recomputation from the caliber the manifest itself publishes."""
    caliber = manifest["tree_digest_caliber"]
    patterns = caliber["include_patterns"]
    self_patterns = list(rpe.EVIDENCE_DIGEST_PATTERNS)
    test.assertEqual(patterns, self_patterns)
    test.assertEqual(caliber["caliber_id"], rpe.EVIDENCE_DIGEST_CALIBER_ID)
    # the exclusion is structural: no declared pattern may match pw3's
    # own outputs (manifest self-reference + sealed outputs)
    for excl in caliber["excluded_by_enumeration"]:
        for pat in self_patterns:
            test.assertFalse(fnmatch(excl, pat),
                             f"pattern {pat!r} matches excluded {excl!r}")
    digest, n_files, total = reference_digest(tree, patterns)
    test.assertEqual(manifest["tree_digest"], digest)
    test.assertEqual(manifest["tree_digest_n_files"], n_files)
    test.assertEqual(manifest["tree_digest_total_bytes"], total)
    test.assertGreater(n_files, 0)
    # sealed outputs: exactly purity_report.json + metrics.json, digested
    # AFTER their final bytes exist (the manifest is written last)
    so_patterns = tuple(caliber["sealed_outputs_patterns"])
    test.assertEqual(so_patterns, tuple(rpe.SEALED_OUTPUT_PATTERNS))
    so_digest, so_n, so_bytes = reference_digest(tree, so_patterns)
    test.assertEqual(so_n, 2)
    test.assertEqual(manifest["sealed_outputs_digest"], so_digest)
    test.assertEqual(manifest["sealed_outputs_n_files"], so_n)
    test.assertEqual(manifest["sealed_outputs_total_bytes"], so_bytes)
    if offline_no_transport_health:
        test.assertIsNone(manifest["transport_health"])


class TombstoneReplayAudit(unittest.TestCase):
    """End-to-end (audit 2.4-6-i): a recorded unit whose transcript
    carries transport tombstones must pass the pw3 replay — the holes
    are re-enacted verbatim, the replay's own log carries tombstones at
    the same positions, sequence equality is hole-strict, and the
    hash chain (response_sha256=None on tombstones) recomputes clean.
    """

    TOMB_ERR = "transport failure (TimeoutError: timed out)"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="plant-tomb-")
        cls.work = Path(cls._tmp.name)
        rpe.phase_pw0(cls.work)
        world = "w2"
        unit = cls.work / "w2" / "t01"
        snapshot = rpe.world_snapshot_dir(cls.work, world)
        order = rpe.ORDER_TEMPLATE
        # Record with a real mining loop through a scripted queue whose
        # SECOND call (the factor face) dies on transport: iteration 1
        # blocks at factor_llm, iteration 2 re-asks the SAME hypothesis
        # prompt (history now carries the recorded error text verbatim).
        from qsa.llm import BaseLLM, LLMError
        import qsa.mining as mining
        from qsa.ablation import hypothesis as ablation_hypothesis, F_REV
        from qsa.review import SYSTEM_BULL, SYSTEM_BEAR
        bull = json.dumps({"side": "bull", "round": 1,
                           "claims": [{"kind": "mechanism", "statement": "ok"}],
                           "objections": []})
        bear = json.dumps({"side": "bear", "round": 1,
                           "claims": [{"kind": "risk", "statement": "meh"}],
                           "objections": []})
        # call plan (debate_rounds=1): it1 hyp, factor(TOMB), it2 hyp,
        # factor, review bull, review bear — 6 answers
        answers: list = [
            ablation_hypothesis("20240318:20240506"),   # 1
            None,                                        # 2  transport hole
            ablation_hypothesis("20240318:20240506"),   # 3
            F_REV,                                       # 4
            bull,                                        # 5
            bear,                                        # 6
        ]

        # one transport hole exactly at recording position 2
        tomb_err = cls.TOMB_ERR

        class _Queue(BaseLLM):
            def __init__(self):
                super().__init__(unit / "run_log.jsonl")
                self._answers = list(answers)
                self._n = 0

            def _complete(self, system, user):
                a = self._answers[self._n]
                self._n += 1
                if a is None:
                    raise LLMError(tomb_err)
                return a

        mining.run_order(unit, snapshot, order, _Queue(), budget=2,
                         family=rpe.world_family(world),
                         roles=rpe.DEFAULT_ROLES,
                         debate_rounds=rpe.DEBATE_ROUNDS, verbose=False)
        cls.row = {"world": world, "trial": 1, "budget": 2,
                   "debate_rounds": rpe.DEBATE_ROUNDS,
                   "pre_registry_lines": 0,
                   "unit_dir": "w2/t01",
                   "run_log": str((unit / "run_log.jsonl").relative_to(
                       cls.work))}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_recording_actually_carries_one_tombstone(self):
        entries = [json.loads(l) for l in
                   (self.work / self.row["run_log"]).read_text(
                       encoding="utf-8").splitlines() if l.strip()]
        tombs = [e for e in entries if e.get("response") is None]
        self.assertEqual(len(tombs), 1)
        self.assertEqual(tombs[0]["transport_error"], self.TOMB_ERR)
        self.assertIsNone(tombs[0]["response_sha256"])
        self.assertEqual(tombs[0]["seq"], 2)         # hole at position 2

    def test_pw3_replay_reenacts_the_hole_strictly(self):
        with tempfile.TemporaryDirectory(prefix="plant-tomb-replay-") as td:
            rep = rpe._replay_trial(self.work, self.work, Path(td), self.row)
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(rep["sequence_identical"])
        # hole-strict accounting: answered and tombstone counts match
        self.assertEqual(rep["recorded_calls"], rep["recorded_answered"]
                         + rep["recorded_transport_errors"])
        self.assertGreater(rep["recorded_transport_errors"], 0)
        self.assertEqual(rep["replayed_transport_errors"],
                         rep["recorded_transport_errors"])
        self.assertEqual(rep["replayed_answered"],
                         rep["recorded_answered"])
        # a faithful replay leaves NO exception behind: the recorded
        # hole was re-enacted as a tombstone, and the replay's own log
        # carries the recorded error text byte-identically (verified in
        # the replay unit's run log below the tempdir teardown).
        self.assertIsNone(rep["detail"])

    def test_hash_chain_with_tombstones_recomputes_clean(self):
        log = self.work / self.row["run_log"]
        audit = rpe._audit_run_log(log, expected_call1=None)
        self.assertTrue(audit["hash_chain_ok"])
        self.assertEqual(audit["response_pairing_violations"], [])
        self.assertEqual(audit["n_transport_errors"], 1)
        self.assertEqual(audit["n_calls_answered"],
                         audit["n_calls"] - 1)

    def test_broken_pairing_is_a_violation_not_a_crash(self):
        # audit 2.4-3: response=None but response_sha256≠None must be
        # flagged, never crash on None.encode()
        log = self.work / self.row["run_log"]
        poisoned = self.work / "poisoned.jsonl"
        entries = [json.loads(l) for l in
                   log.read_text(encoding="utf-8").splitlines() if l.strip()]
        for e in entries:
            if e.get("response") is None:
                e["response_sha256"] = "f" * 64
        poisoned.write_text("".join(json.dumps(e) + "\n" for e in entries),
                            encoding="utf-8")
        audit = rpe._audit_run_log(poisoned, expected_call1=None)
        self.assertFalse(audit["hash_chain_ok"])
        self.assertEqual(audit["response_pairing_violations"], [2])


class DigestCaliber(unittest.TestCase):
    """Seal §1.6 rework regressions: explicit evidence enumeration,
    declared exclusions, worlds.json-vs-worlds/ byte-order collision,
    and the tree-external transport-health ledger."""

    def _build_evidence_tree(self, root: Path) -> None:
        """A miniature experiment tree with the collision shape: a
        worlds.json FILE and a worlds/ DIRECTORY side by side, plus the
        three pw3 outputs the enumeration must exclude."""
        (root / "worlds" / "w0" / "snapshot").mkdir(parents=True)
        (root / "w0" / "t01").mkdir(parents=True)
        (root / "worlds.json").write_bytes(b'{"worlds": {}}\n')
        (root / "worlds" / "w0" / "snapshot" / "MANIFEST.json"
         ).write_bytes(b'{"start": "2024-01-02"}\n')
        (root / "worlds" / "w0" / "snapshot" / "daily.csv"
         ).write_bytes(b"d,c\n")
        (root / "w0" / "registry.jsonl").write_bytes(b'{"hyp": 1}\n')
        (root / "w0" / "t01" / "run_log.jsonl"
         ).write_bytes(b'{"seq": 1}\n')
        (root / "pc.json").write_bytes(b'{"verdict": "pass"}\n')
        (root / "pw2_summary.json").write_bytes(b'{"rows": []}\n')
        (root / "manifest.json").write_bytes(b'{"sealed_at": "X"}\n')
        (root / "purity_report.json").write_bytes(b'{"verdict": "clean"}\n')
        (root / "metrics.json").write_bytes(b'{"verdict": "criteria_met"}\n')

    def test_worlds_collision_and_exclusions_in_evidence_digest(self):
        with tempfile.TemporaryDirectory(prefix="plant-caliber-") as td:
            tree = Path(td) / "exp"
            self._build_evidence_tree(tree)
            evidence = rpe.evidence_tree_digest(tree)
            ref, n_files, total = reference_digest(
                tree, rpe.EVIDENCE_DIGEST_PATTERNS)
            # byte-order recomputation from the published patterns hits
            self.assertEqual(evidence.digest, ref)
            self.assertEqual(evidence.n_files, n_files)
            self.assertEqual(evidence.total_bytes, total)
            # the three pw3 outputs are out of coverage BY ENUMERATION:
            # rewriting them cannot move the evidence digest
            (tree / "manifest.json").write_bytes(b'{"sealed_at": "Y"}\n')
            (tree / "purity_report.json").write_bytes(b'{"verdict": "v"}\n')
            (tree / "metrics.json").write_bytes(b'{"verdict": "x"}\n')
            self.assertEqual(rpe.evidence_tree_digest(tree).digest, ref)
            # an evidence file moving DOES move the digest
            (tree / "w0" / "t01" / "run_log.jsonl"
             ).write_bytes(b'{"seq": 2}\n')
            self.assertNotEqual(rpe.evidence_tree_digest(tree).digest, ref)
            # discriminator: byte order != PurePath segment order on a
            # tree that carries BOTH worlds.json and worlds/ — the whole
            # point of pinning the sort
            h = hashlib.sha256()
            for p in sorted(tree.rglob("*")):
                if p.is_file() and any(fnmatch(
                        p.relative_to(tree).as_posix(), pat)
                        for pat in rpe.EVIDENCE_DIGEST_PATTERNS):
                    h.update(str(p.relative_to(tree)).encode("utf-8"))
                    h.update(b"\x00")
                    h.update(p.read_bytes())
            self.assertNotEqual(rpe.evidence_tree_digest(tree).digest,
                                h.hexdigest())

    def test_sealed_outputs_digest_covers_final_bytes_only(self):
        with tempfile.TemporaryDirectory(prefix="plant-sealed-out-") as td:
            tree = Path(td) / "exp"
            self._build_evidence_tree(tree)
            so = rpe.sealed_outputs_digest(tree)
            self.assertEqual(so.n_files, 2)
            ref, _, total = reference_digest(
                tree, rpe.SEALED_OUTPUT_PATTERNS)
            self.assertEqual(so.digest, ref)
            self.assertEqual(so.total_bytes, total)
            # pw3 outputs are the ONLY inputs; evidence files are not
            (tree / "pc.json").write_bytes(b'{"verdict": "pass"}\n')
            self.assertEqual(rpe.sealed_outputs_digest(tree).digest, ref)

    def test_transport_health_lives_outside_the_tree(self):
        with tempfile.TemporaryDirectory(prefix="plant-th-") as td:
            work = Path(td) / "exp"
            work.mkdir()
            self.assertIsNone(rpe.transport_health_seal(work))
            rpe._append_transport_health(
                work, {"phase": "pw2", "event": "start"})
            rpe._append_transport_health(
                work, {"phase": "pw2", "event": "end"})
            path = rpe.transport_health_path(work)
            # outside the tree by construction, name-suffixed sibling
            self.assertEqual(path, work.parent / "exp.transport_health.jsonl")
            self.assertFalse(path.is_relative_to(work))
            self.assertFalse(any(
                pat in ("*", "**") or fnmatch(
                    path.relative_to(work.parent).as_posix(), pat)
                for pat in rpe.EVIDENCE_DIGEST_PATTERNS))
            seal = rpe.transport_health_seal(work)
            self.assertTrue(seal["outside_tree"])
            self.assertEqual(seal["path"], "exp.transport_health.jsonl")
            self.assertEqual(seal["rows"], 2)
            self.assertEqual(seal["sha256"], hashlib.sha256(
                path.read_bytes()).hexdigest())
            rows = [json.loads(line) for line in
                    path.read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            self.assertEqual([r["event"] for r in rows],
                             ["start", "end"])
            self.assertTrue(all(r["ts"].endswith("Z") for r in rows))


if __name__ == "__main__":
    unittest.main()
