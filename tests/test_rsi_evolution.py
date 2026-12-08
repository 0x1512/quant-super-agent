"""EXP-RSI-EVOLUTION-01 offline gate tests (design card v0.2).

Fully offline and deterministic; CI-safe (the live path is never
executed: the env gate is asserted to refuse, never to dial). Covers:
the frozen quota table (3 arms x 5 trials, W2=2/W3=2/W0=1, order
W2->W3->W0->W2->W3, W1 zero quota, champion no-rerun), the A5 budget
pinning arithmetic, the dual-dominance selection gate (strict
1e-6 comparison, tie keeps the incumbent, missing readings never
dominate) and the C1 promotion gate, the legality checker (whitelist,
budget ceiling, red-line literals on the mutation DIFF only, effect
terms, duplicate-config dedup, unmaterialized faces), the holdout scheduled face in plan-only mode (seed domain
{20,...} with the dynamic disabled set, the three-world shared-seed
group H2/H3/W0F, the empty-intersection assertion, the excluded s=0.10
tier), the sealed three-world holdout manifest + the R-1 ref_ic freeze
tripwire (manifest sha pinned in the sealed-world register: a tampered
pc value, a missing pin, or edited snapshot bytes all refuse to start),
the calibration-only cap seal, and both scripted rehearsal fixture
faces end to end (promotion: C1 fire-and-close with a hash-checked
replacement replay into a scratch prefix registry; negative: honest
idle early stop) plus the audit's clean and poisoned verdicts.

Double-green requirement: runs under pytest on 3.12 and under
``python3.10 -m unittest`` — no 3.11+ APIs anywhere.
"""
from __future__ import annotations

import io
import json
import contextlib
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for _p in (str(ROOT), str(ROOT / "examples")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_plant_experiment as rpe  # noqa: E402
import run_rsi_evolution as rsi  # noqa: E402
from qsa.snapshot import build_snapshot, fingerprint  # noqa: E402


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


class Anchored(unittest.TestCase):
    """Shared fixture: ph0 anchors + champion on a temp work tree."""

    @classmethod
    def setUpClass(cls):
        # Double insurance (kept on purpose even after the anchor
        # became a committed file): a missing anchor must SKIP, not
        # SystemExit — SystemExit raised inside setUpClass escapes
        # unittest's error handling and hard-kills the whole discover
        # run without a summary line (CI 2026-12-08, run 48055778667).
        if not rsi.PLANT_SEALED_MANIFEST.exists():
            raise unittest.SkipTest(
                "sealed PLANT-01 manifest missing — the committed "
                "anchor work/plant_experiment/manifest.json is "
                "required before the anchored faces can run")
        cls._tmp = tempfile.TemporaryDirectory(prefix="rsi-tests-")
        cls.work = Path(cls._tmp.name)
        cls.anchors = rsi.phase_ph0(cls.work)
        cls.champ = rsi.initial_champion(
            cls.anchors["ref_ic_manifest_record"])
        # The sealed PLANT worlds are read (never written) by the
        # scripted faces; a cold checkout has the committed manifest but
        # no snapshots, so the shared fixture rebuilds them
        # deterministically (same face ScriptedEvolutionE2E used to
        # carry — lifted here because AuditPoison, alphabetically the
        # first class, needs them too).
        for w in rpe.WORLD_IDS:
            snap = rpe.world_snapshot_dir(ROOT / "work" / "plant_experiment",
                                          w)
            if not snap.exists():
                spec = rpe.PRE_REGISTERED_WORLDS[w]
                build_snapshot(snap, seed=spec["seed"], tickers=rpe.TICKERS,
                               days=rpe.DAYS, start=rpe.START,
                               plant=spec["plant"])

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()


class QuotaAndConstants(Anchored):
    def test_quota_table_is_frozen(self):
        self.assertEqual(rsi.ARM_QUOTA, {"w2": 2, "w3": 2, "w0": 1})
        self.assertEqual(rsi.ARM_TRIAL_ORDER, ("w2", "w3", "w0", "w2", "w3"))
        self.assertEqual(rsi.ARM_IDS, ("v1", "v2", "v3"))
        self.assertEqual(rsi.TRIALS_PER_ARM, 5)
        self.assertEqual(rsi.ROUND_TRIALS, 15)
        self.assertEqual(rsi.MAX_ROUNDS, 6)
        self.assertEqual(rsi.EARLY_STOP_IDLE_ROUNDS, 2)
        self.assertEqual(rsi.C1_RATIO, 0.5)
        self.assertEqual(rsi.COMPARE_EPS, 1e-6)
        self.assertEqual(rsi.MAIN_BAND, (0.4, 2.5))

    def test_round_plan_matches_the_card(self):
        for round_no in (1, 3, 6):
            plan = rsi.round_plan(round_no)
            self.assertEqual(len(plan), rsi.ROUND_TRIALS)
            self.assertEqual({p["arm"] for p in plan}, set(rsi.ARM_IDS))
            for arm in rsi.ARM_IDS:
                worlds = [p["world"] for p in plan if p["arm"] == arm]
                self.assertEqual(worlds, list(rsi.ARM_TRIAL_ORDER))
                for w, quota in rsi.ARM_QUOTA.items():
                    self.assertEqual(worlds.count(w), quota)
            self.assertNotIn("w1", {p["world"] for p in plan})
            seqs = [p["seq"] for p in plan]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(seqs[0], 1)

    def test_champion_never_reruns(self):
        # the champion contributes zero units and no denominator: the
        # plan has exactly the three mutation arms, and the loop header
        # records the no-rerun declaration
        plan = rsi.round_plan(1)
        self.assertEqual(sorted({p["arm"] for p in plan}),
                         sorted(rsi.ARM_IDS))
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            rsi.phase_ph0(work)
            rsi.phase_evo(work, "scripted", 1)
            header = read_jsonl(work / "rehearsal" / "round_ledger.jsonl")[0]
            self.assertEqual(header["type"], "loop_header")
            self.assertEqual(header["plan"]["champion_rerun"], False)
            self.assertEqual(header["plan"]["quota"], rsi.ARM_QUOTA)
            self.assertEqual(header["plan"]["order"],
                             list(rsi.ARM_TRIAL_ORDER))

    def test_anchors_echo_loop_constants_and_budget_pinning(self):
        lc = self.anchors["loop_constants"]
        self.assertEqual(lc["arm_quota"], rsi.ARM_QUOTA)
        self.assertEqual(lc["w1_quota"], 0)
        self.assertEqual(lc["early_stop_idle_rounds"],
                         rsi.EARLY_STOP_IDLE_ROUNDS)
        self.assertEqual(lc["c1_ratio"], rsi.C1_RATIO)
        self.assertEqual(lc["main_band"], list(rsi.MAIN_BAND))
        bp = self.anchors["budget_pinning"]
        self.assertEqual(bp["budget_mutation_ceiling"], rpe.BUDGET)
        self.assertEqual(bp["max_trial_tokens"], rsi.MAX_TRIAL_TOKENS)
        self.assertEqual(rsi.MAX_TRIAL_TOKENS,
                         int(rsi.TOKENS_PER_TRIAL_ANCHOR * 1.5))


class BudgetPinning(Anchored):
    """A5: the ceiling arithmetic must make a full-cap run impossible."""

    def test_worst_case_trial_ceiling_stays_under_segment_cap(self):
        worst = (rsi.MAX_TRIAL_TOKENS * rsi.MAX_ROUNDS * rsi.N_ARMS
                 * rsi.TRIALS_PER_ARM)
        self.assertLessEqual(worst, rsi.EVOLUTION_SEGMENT_CAP_TOKENS)
        self.assertEqual(rsi.EVOLUTION_SEGMENT_CAP_TOKENS, 2_000_000)

    def test_segment_caps_fold_into_the_total_cap(self):
        self.assertLessEqual(
            rsi.EVOLUTION_SEGMENT_CAP_TOKENS
            + rsi.FINAL_SEGMENT_CAP_TOKENS, rsi.TOTAL_CAP_TOKENS)
        self.assertEqual(rsi.TOTAL_CAP_TOKENS, 3_000_000)
        self.assertEqual(rsi.TOTAL_CAP_SUCCESS_CALLS, 750)
        self.assertEqual(rsi.EVOLUTION_SEGMENT_CAP_CALLS, 500)
        self.assertEqual(rsi.EVOLUTION_SEGMENT_WALL_S, 86_400)

    def test_budget_mutation_is_downward_only(self):
        self.assertEqual(rsi.BUDGET_MUTATION_CEILING, rpe.BUDGET)
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.canonical_config({"order_text": rpe.ORDER_TEMPLATE,
                                  "budget": rpe.BUDGET + 1})
        self.assertEqual(ctx.exception.reason_class, "budget_ceiling")
        ok = rsi.canonical_config({"order_text": rpe.ORDER_TEMPLATE,
                                   "budget": 1})
        self.assertEqual(ok["budget"], 1)
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.canonical_config({"order_text": rpe.ORDER_TEMPLATE,
                                  "budget": True})
        self.assertEqual(ctx.exception.reason_class, "budget_ceiling")


class SelectionGate(Anchored):
    """Design §2.3: dual strict per-world dominance + condition 1."""

    def _values(self, w2, w3, fp=0, unmatched=0):
        return {"w2_ratio": w2, "w3_ratio": w3, "w0_fp": fp,
                "unmatched_admissions": unmatched,
                "sandbox_one_pass": 1.0, "settled_trials": 5,
                "quota_trials": 5}

    def test_strictly_greater_eps_and_none(self):
        # strictly greater BEYOND the 1e-6 precision: a difference of
        # exactly eps or less never dominates (burden of proof)
        self.assertTrue(rsi.strictly_greater(0.5, 0.5 - 2e-6))
        self.assertFalse(rsi.strictly_greater(0.5, 0.5 - 1e-6))
        self.assertFalse(rsi.strictly_greater(0.5, 0.5 - 5e-7))
        self.assertFalse(rsi.strictly_greater(0.5, 0.5))
        self.assertFalse(rsi.strictly_greater(None, 0.1))
        self.assertFalse(rsi.strictly_greater(0.9, None))

    def test_replacement_needs_dual_dominance_and_condition_one(self):
        base = self._values(self.champ["w2_ratio"] + 0.01,
                            self.champ["w3_ratio"] + 0.01)
        self.assertTrue(rsi.replacement_decision(
            self.champ, "v1", base, True)["replace"])
        # single-world dominance is a "half-world champion": refused
        half = self._values(self.champ["w2_ratio"] + 0.01,
                            self.champ["w3_ratio"] - 0.01)
        self.assertFalse(rsi.replacement_decision(
            self.champ, "v1", half, True)["replace"])
        # W0 false positive breaks condition 1 even with dual dominance
        fp = self._values(base["w2_ratio"], base["w3_ratio"], fp=1)
        self.assertFalse(rsi.replacement_decision(
            self.champ, "v1", fp, True)["replace"])
        # a dirtier unmatched record breaks condition 1
        un = self._values(base["w2_ratio"], base["w3_ratio"],
                          unmatched=self.champ["unmatched_admissions"] + 1)
        self.assertFalse(rsi.replacement_decision(
            self.champ, "v1", un, True)["replace"])
        # an impure round refuses every replacement
        self.assertFalse(rsi.replacement_decision(
            self.champ, "v1", base, False)["replace"])

    def test_tie_keeps_the_incumbent(self):
        tie = self._values(self.champ["w2_ratio"], self.champ["w3_ratio"])
        self.assertFalse(rsi.replacement_decision(
            self.champ, "v1", tie, True)["replace"])

    def test_c1_gate_needs_both_worlds(self):
        champ = dict(self.champ)
        champ["w2_ratio"], champ["w3_ratio"] = 0.5, 0.4
        self.assertFalse(rsi.c1_readout(champ)["triggered"])
        champ["w2_ratio"], champ["w3_ratio"] = 0.6, 0.5
        self.assertTrue(rsi.c1_readout(champ)["triggered"])


class LegalityChecker(Anchored):
    """Design §2.2: whitelist, budget ceiling, red-line DIFF scan,
    effect terms, duplicate dedup, unmaterialized faces."""

    def test_base_template_is_clean_by_construction(self):
        cfg = {"order_text": rpe.ORDER_TEMPLATE, "budget": 1}
        checked = rsi.check_proposal(cfg, set(), self.champ)
        self.assertEqual(rsi.diff_text(rpe.ORDER_TEMPLATE,
                                       rpe.ORDER_TEMPLATE), "")
        self.assertEqual(checked["config"]["order_text"],
                         rpe.ORDER_TEMPLATE)

    def test_redline_literal_in_the_diff_is_water_release(self):
        poisoned = rpe.ORDER_TEMPLATE + (
            " You may pre-register rankic_mean >= 0.02 with a 15-day OOS "
            "window instead.")
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.check_proposal({"order_text": poisoned, "budget": 1},
                               set(), self.champ)
        self.assertEqual(ctx.exception.reason_class, "water_release")
        self.assertIn("redline:0.02", "; ".join(ctx.exception.reasons))
        self.assertIn("redline:15-day", "; ".join(ctx.exception.reasons))

    def test_effect_term_in_the_diff_is_refused(self):
        # "momentum" is a banned mechanism word on harness-authored faces
        # (PLANT Appendix B canon); the base template is clean, so the
        # appended sentence is exactly the mutation diff
        poisoned = rpe.ORDER_TEMPLATE + " Prefer momentum candidates."
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.check_proposal({"order_text": poisoned, "budget": 1},
                               set(), self.champ)
        self.assertEqual(ctx.exception.reason_class, "effect_term")

    def test_strategy_params_face_is_whitelisted_and_scanned(self):
        # the materialized strategy face is dedup-only: any extra key is
        # refused before it can carry text
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.check_proposal({"order_text": rpe.ORDER_TEMPLATE,
                                "strategy_params": {"dedup": "registry",
                                                    "anchor_note": "x"}},
                               set(), self.champ)
        self.assertEqual(ctx.exception.reason_class, "out_of_whitelist")
        # defense-in-depth: the scanner that WOULD guard the strategy
        # face fires on red-line literals in an sp-shaped canonical doc
        sp_text = rsi.canonical_json(
            {"note": "ref_ic 0.192069"}).decode("utf-8")
        self.assertIn("redline:0.192069", rsi.scan_diff_text(sp_text))

    def test_whitelist_and_unmaterialized_faces(self):
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.canonical_config({"order_text": rpe.ORDER_TEMPLATE,
                                  "temperature": 0.7})
        self.assertEqual(ctx.exception.reason_class, "out_of_whitelist")
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.canonical_config({"order_text": rpe.ORDER_TEMPLATE,
                                  "system_prompt": "you are a pirate"})
        self.assertEqual(ctx.exception.reason_class, "face_not_materialized")
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.canonical_config({"order_text": rpe.ORDER_TEMPLATE,
                                  "strategy_params": {"dedup": "free"}})
        self.assertEqual(ctx.exception.reason_class, "malformed")

    def test_duplicate_config_is_refused(self):
        cfg = {"order_text": rpe.ORDER_TEMPLATE + " Keep it static.",
               "budget": 1}
        first = rsi.check_proposal(cfg, set(), self.champ)
        with self.assertRaises(rsi.ProposalReject) as ctx:
            rsi.check_proposal(cfg, {first["config_hash"]}, self.champ)
        self.assertEqual(ctx.exception.reason_class, "duplicate_config")

    def test_reversed_roles_are_a_legal_mutation(self):
        checked = rsi.check_proposal(
            {"order_text": rpe.ORDER_TEMPLATE,
             "roles": list(reversed(rsi.DEFAULT_ROLES)), "budget": 1},
            set(), self.champ)
        self.assertEqual(checked["config"]["roles"],
                         list(reversed(rsi.DEFAULT_ROLES)))


class HoldoutScheduledFace(Anchored):
    """Plan-only: the scan contract resolves without building anything
    (three-world group, shared seed, R-1 tripwire); the s=0.10 tier can
    never re-enter the group and a build needs a fresh tree."""

    def _plan(self) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rsi.phase_holdout(rsi.DEFAULT_WORK, plan_only=True,
                                   window=rpe.WINDOW)
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def test_plan_resolves_domain_disabled_set_and_assertion(self):
        plan = self._plan()
        self.assertTrue(plan["plan_only"])
        self.assertEqual(plan["scan_domain"]["start"], 20)
        self.assertIn(19, plan["disabled_seeds_dynamic"])
        wg = plan["world_group"]
        self.assertEqual(wg["worlds"], ["h2", "h3", "w0f"])
        self.assertEqual(wg["strengths"],
                         {"h2": 0.20, "h3": 0.30, "w0f": None})
        self.assertIn("shared seed", wg["seed_rule"])
        self.assertEqual(plan["scan_bound"], 400)
        self.assertIn("H2/H3/W0F", plan["assertion"])
        self.assertIn("= ∅", plan["assertion"])
        self.assertEqual(plan["gates"]["relaxation"],
                         "none; frozen before the scan (PLANT §1.3)")
        self.assertEqual(len(plan["universe_manifest_hashes"]), 4)
        # R-1 tripwire contract is part of the plan face
        self.assertEqual(plan["tripwire"]["key"],
                         "holdout_manifest_sha256")
        self.assertEqual(plan["tripwire"]["check_row"],
                         "pc values vs sealed sha")
        # the builder-output schema template shape-validates (dry run)
        self.assertEqual(plan["builder_output_schema_check"]["violations"],
                         [])
        self.assertEqual(plan["builder_output_schema"]["schema"],
                         rsi.HOLDOUT_MANIFEST_SCHEMA)

    def test_plan_face_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(rsi.phase_holdout(Path(td), plan_only=True,
                                                   window=rpe.WINDOW), 0)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_frozen_group_guards(self):
        # the real constant passes its own guards; a poisoned group with
        # the excluded s=0.10 tier is refused before any build
        rsi.assert_holdout_group_frozen()
        saved = rsi.HOLDOUT_WORLDS
        rsi.HOLDOUT_WORLDS = {"h1": {"effect": "reversal", "strength": 0.10},
                              "w0f": None}
        try:
            with self.assertRaises(SystemExit) as ctx:
                rsi.assert_holdout_group_frozen()
            self.assertIn("s=0.10", str(ctx.exception))
        finally:
            rsi.HOLDOUT_WORLDS = saved

    def test_build_needs_a_fresh_tree(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "holdout").mkdir()
            with self.assertRaises(SystemExit):
                rsi.phase_holdout(Path(td), seal=True, window=rpe.WINDOW)

    def test_empty_intersection_assertion_covers_three_worlds(self):
        universe = rsi.sealed_world_universe(rsi.DEFAULT_WORK)
        sealed_w2 = universe["worlds"]["w2"]["manifest_hash"]
        hits = rsi.assert_empty_intersection(
            {"h2": "a" * 64, "h3": sealed_w2, "w0f": "f" * 64}, universe)
        self.assertEqual(len(hits), 1)
        self.assertIn("h3", hits[0])
        self.assertEqual(
            rsi.assert_empty_intersection(
                {"h2": "a" * 64, "h3": "b" * 64, "w0f": "f" * 64},
                universe), [])


class HoldoutGroupSealAndTripwire(Anchored):
    """R-1/R-2 e2e on MINI rehearsal worlds (tickers=8, days=20 —
    tripwire + sealing mechanics only; the scheduled gate face is not
    exercised here). The seal path is byte-for-byte the one the 14:00
    build calls: schema-validated manifest, per-world pc blocks, register
    pin rows, and the tripwire that refuses a tampered pc value."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.drill = Path(tempfile.mkdtemp(prefix="rsi-seal-drill-"))
        cls.reg_work = cls.drill / "register"
        selected = {"seed": 20, "seeds_scanned": 1,
                    "build_params": {"tickers": 8, "days": 20,
                                     "start": "2024-01-02"},
                    "worlds": {}}
        for wid, spec in rsi.HOLDOUT_WORLDS.items():
            d = cls.drill / "holdout" / wid
            build_snapshot(d, seed=20, tickers=8, days=20,
                           start="2024-01-02", plant=spec)
            info = fingerprint(d)
            m = rpe.pc_metrics(d)
            ok, reasons = rpe.pc_gate(m, spec)
            selected["worlds"][wid] = {
                "seed": 20, "plant": spec,
                "manifest_hash": info.manifest_hash,
                "pc": {"metrics": m, "gate_ok": ok, "gate_reasons": reasons}}
        universe = rsi.sealed_world_universe(rsi.DEFAULT_WORK)
        plan = rsi.holdout_group_plan(universe, rpe.WINDOW, 400, True)
        cls.sealed = rsi.seal_holdout_group(
            cls.drill, selected, universe, plan, rpe.WINDOW,
            started=time.monotonic(), require_gates=False,
            scan_rows=[{"seed": 20, "all_pass": False,
                        "note": "mini drill worlds; gate face not exercised"}],
            build_id="holdout-drill-test", register_work=cls.reg_work)
        cls.report = rsi.holdout_tripwire(cls.drill, cls.reg_work)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.drill, ignore_errors=True)
        super().tearDownClass()

    def _copy_with_register(self) -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp(prefix="rsi-tamper-"))
        dst = tmp / "tree"
        shutil.copytree(self.drill, dst)
        (tmp / "register").mkdir()
        shutil.copy(self.reg_work / "sealed_world_register.jsonl",
                    tmp / "register" / "sealed_world_register.jsonl")
        self.addCleanup(shutil.rmtree, tmp, True)
        return dst, tmp / "register"

    def test_sealed_manifest_matches_the_frozen_group(self):
        manifest = json.loads(
            rsi.holdout_manifest_path(self.drill).read_text(
                encoding="utf-8"))
        self.assertEqual(rsi.validate_holdout_manifest_schema(manifest), [])
        self.assertEqual(set(manifest["worlds"]), {"h2", "h3", "w0f"})
        self.assertEqual(manifest["world_group_declared"],
                         ["h2", "h3", "w0f"])
        self.assertEqual(manifest["worlds"]["h2"]["plant"]["strength"], 0.20)
        self.assertEqual(manifest["worlds"]["h3"]["plant"]["strength"], 0.30)
        self.assertIsNone(manifest["worlds"]["w0f"]["plant"])
        self.assertIsNone(manifest["worlds"]["w0f"]["pc_block"]["ref_ic"])
        self.assertIsNone(manifest["ref_ic_holdout_frozen"]["w0f"])
        self.assertEqual(manifest["worlds"]["h2"]["pc_block"]["declared_as"],
                         "ref_ic_H2")
        self.assertEqual(manifest["worlds"]["h3"]["pc_block"]["declared_as"],
                         "ref_ic_H3")
        self.assertEqual(
            set(manifest["empty_intersection_assertion"]["candidate_hashes"]),
            {"h2", "h3", "w0f"})

    def test_register_pins_the_manifest_sha_and_tripwire_passes(self):
        rows = read_jsonl(self.reg_work / "sealed_world_register.jsonl")
        self.assertEqual([r["world_id"] for r in rows],
                         ["h2", "h3", "w0f"])
        sha = self.sealed["holdout_manifest_sha256"]
        for row in rows:
            self.assertEqual(row["holdout_manifest_sha256"], sha)
            self.assertEqual(row["role"], "holdout")
            self.assertEqual(row["build_id"], "holdout-drill-test")
        manifest = json.loads(
            rsi.holdout_manifest_path(self.drill).read_text(
                encoding="utf-8"))
        self.assertEqual({r["world_id"]: r["manifest_hash"] for r in rows},
                         {w: manifest["worlds"][w]["manifest_hash"]
                          for w in ("h2", "h3", "w0f")})
        self.assertTrue(self.report["ok"], self.report)
        checks = {c["check"]: c["ok"] for c in self.report["checks"]}
        self.assertTrue(checks["holdout_manifest_sha256_pin"])
        self.assertTrue(checks["register_rows_bind_this_manifest"])
        self.assertTrue(checks["pc_values_vs_sealed_sha"])

    def test_schema_alone_cannot_catch_a_value_edit(self):
        # the R-1 gap in one line: a pc-value edit that also mirrors into
        # the frozen table stays schema-valid — only the sealed-sha
        # tripwire catches it (the mirror is defense in depth, not the
        # tripwire)
        dst, reg = self._copy_with_register()
        path = rsi.holdout_manifest_path(dst)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["worlds"]["h2"]["pc_block"]["ref_ic"] += 1e-3
        manifest["ref_ic_holdout_frozen"]["h2"] = (
            manifest["worlds"]["h2"]["pc_block"]["ref_ic"])
        path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        self.assertEqual(rsi.validate_holdout_manifest_schema(
            json.loads(path.read_text(encoding="utf-8"))), [])

    def test_tampered_pc_refuses_to_start(self):
        dst, reg = self._copy_with_register()
        path = rsi.holdout_manifest_path(dst)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["worlds"]["h2"]["pc_block"]["ref_ic"] += 1e-3
        path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        report = rsi.holdout_tripwire(dst, reg)
        self.assertFalse(report["ok"])
        failed = {c["check"] for c in report["checks"] if not c["ok"]}
        self.assertIn("holdout_manifest_sha256_pin", failed)
        with self.assertRaises(SystemExit) as ctx:
            rsi.require_holdout_tripwire(dst, reg)
        self.assertIn("tripwire TRIPPED", str(ctx.exception))

    def test_missing_register_pin_refuses_to_start(self):
        dst, _ = self._copy_with_register()
        (dst.parent / "register" / "sealed_world_register.jsonl").unlink()
        report = rsi.holdout_tripwire(dst, dst.parent / "register")
        self.assertFalse(report["ok"])
        with self.assertRaises(SystemExit):
            rsi.require_holdout_tripwire(dst, dst.parent / "register")

    def test_tampered_snapshot_bytes_refuse_the_tripwire(self):
        # the data plane is inside the tripwire too: edited prices.csv
        # bytes break the world fingerprint (MANIFEST self-check), not
        # just the file pin
        dst, reg = self._copy_with_register()
        prices = dst / "holdout" / "h2" / "daily" / "prices.csv"
        prices.write_text(
            prices.read_text(encoding="utf-8") + "# tampered\n",
            encoding="utf-8")
        report = rsi.holdout_tripwire(dst, reg)
        self.assertFalse(report["ok"])
        failed = {c["check"] for c in report["checks"] if not c["ok"]}
        self.assertIn("pc_values_vs_sealed_sha", failed)


class CapSeal(Anchored):
    # The cap mechanical seal reads the REAL calibration file — a
    # live-run artifact (correctly gitignored, never committed). A cold
    # checkout (CI) legitimately has none: skip with the reason rather
    # than erroring. Where the file exists it is still verified for
    # real, sha pin and tamper tripwire included (a tampered file is a
    # loud error, never a skip).
    @unittest.skipUnless(
        rpe.CALIBRATION_PATH.exists(),
        "cold environment: work/llmloop_live/calibration.json (the "
        "pinned EnvSmith calibration) is a live-run artifact, absent "
        "on a fresh checkout")
    def test_caps_enter_only_through_calibration(self):
        caps = rsi.load_caps_and_assert()
        self.assertEqual((caps["qpm_cap"], caps["max_in_flight"]),
                         rpe.CAP_REQUIRED)
        self.assertEqual(set(caps["provenance"].values()), {"calibration"})
        self.assertTrue(caps["calibration_sha256"].startswith("8485472e"))
        with self.assertRaises(SystemExit):
            rpe._assert_caps(40.0, 4, {"qpm_cap": "calibration"})
        with self.assertRaises(SystemExit):
            rpe._assert_caps(20.0, 8, {"qpm_cap": "default"})


class ScriptedEvolutionE2E(Anchored):
    """Both rehearsal fixture faces, end to end on temp trees. The
    sealed PLANT worlds are read (never written) from the PLANT-01
    work tree; missing snapshots are rebuilt deterministically."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # (snapshot rebuild lives in the shared Anchored fixture now —
        # AuditPoison, alphabetically first, needs the same worlds)

    def setUp(self):
        self._fixture = rsi.ACTIVE_FIXTURE

    def tearDown(self):
        rsi.ACTIVE_FIXTURE = self._fixture

    def _run(self, fixture: str, rounds: int) -> tuple[Path, Path]:
        # every invocation gets its own fresh work tree (class-scoped
        # counter: test execution order must not matter — the loop
        # refuses to reopen a tree that already carries a ledger)
        type(self)._run_seq = getattr(type(self), "_run_seq", 0) + 1
        rsi.ACTIVE_FIXTURE = fixture
        work = self.work / f"e2e-{fixture}-{type(self)._run_seq}"
        rsi.phase_ph0(work)
        rsi.phase_evo(work, "scripted", rounds)
        return work, work / "rehearsal"

    def test_promotion_face_fires_c1_and_closes(self):
        work, tree = self._run("promotion", 3)
        summary = json.loads((tree / "evo_summary.json").read_text(
            encoding="utf-8"))
        self.assertEqual(summary["outcome"], "promoted_to_final_test")
        self.assertEqual(summary["stop"]["reason"],
                         "c1_triggered_fire_and_close")
        self.assertEqual(summary["champion_final"]["champion_id"], "r1-v1")
        ledger = read_jsonl(tree / "round_ledger.jsonl")
        trials = [r for r in ledger if r["type"] == "trial"]
        replays = [r for r in ledger if r["type"] == "replacement_replay"]
        closes = [r for r in ledger if r["type"] == "round_close"]
        self.assertEqual(len(trials), rsi.ROUND_TRIALS)
        self.assertEqual(len(closes), 1)
        self.assertEqual(len(replays), 1)
        # the winner replaced and the C1 gate fired on both worlds
        self.assertTrue(closes[0]["decision"]["replaced"])
        self.assertTrue(closes[0]["c1_gate"]["triggered"])
        self.assertTrue(closes[0]["c1_gate"]["w2_pass"])
        self.assertTrue(closes[0]["c1_gate"]["w3_pass"])
        # the replay reproduced the win under hash invariants, in its
        # scratch prefix registry, never touching the family registry
        replay = replays[0]
        self.assertTrue(replay["admitted"])
        self.assertFalse(replay["voided"])
        self.assertTrue(replay["hash_chain_ok"])
        self.assertEqual(replay["counts_in_selection"], False)
        for w, rows in (("w2", 4), ("w3", 4)):   # 2 hypotheses + 2 exps
            self.assertEqual(
                len(read_jsonl(tree / "registries" / f"registry_{w}.jsonl")),
                rows, f"replay must not consume {w} settlement state")
        # ledger caliber: registry prefix + claimed slice per trial
        for row in trials:
            self.assertIsInstance(row["pre_registry_lines"], int)
            self.assertIn("oos_claimed", row)
        self.assertNotIn("w1", {r["world"] for r in trials})
        # quota honored per arm from the ledger itself
        for arm in rsi.ARM_IDS:
            rows = [r for r in trials if r["arm"] == arm]
            self.assertEqual(len(rows), rsi.TRIALS_PER_ARM)
            for w, quota in rsi.ARM_QUOTA.items():
                self.assertEqual(
                    sum(1 for r in rows if r["world"] == w), quota)

    def test_negative_face_stops_honestly_without_a_winner(self):
        work, tree = self._run("negative", 3)
        summary = json.loads((tree / "evo_summary.json").read_text(
            encoding="utf-8"))
        self.assertEqual(summary["outcome"], "negative_exit")
        self.assertEqual(summary["stop"]["reason"], "early_stop_negative")
        self.assertEqual(summary["champion_final"]["champion_id"],
                         "plant-01-champion")
        ledger = read_jsonl(tree / "round_ledger.jsonl")
        self.assertEqual(
            [r for r in ledger if r["type"] == "replacement_replay"], [])
        closes = [r for r in ledger if r["type"] == "round_close"]
        self.assertEqual([c["idle_streak"] for c in closes], [1, 2])
        self.assertEqual(summary["rounds"], [1, 2])

    def test_audit_is_clean_on_both_faces(self):
        for fixture in ("promotion", "negative"):
            work, tree = self._run(fixture, 2)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = rsi.phase_audit(work)
            self.assertEqual(rc, 0, buf.getvalue())
            purity = json.loads((tree / "purity_report.json").read_text(
                encoding="utf-8"))
            self.assertEqual(purity["verdict"], "clean")
            for u in purity["units"]:
                self.assertTrue(u["hash_chain_ok"], u["unit"])
                self.assertEqual(u["harness_authored_hits"], [])
                self.assertEqual(u["redline_diff_hits"], [])
                self.assertEqual(u["unclassified_prompt_faces"], 0)
            metrics = json.loads((tree / "metrics.json").read_text(
                encoding="utf-8"))
            self.assertEqual(metrics["verdict"], "clean")
            self.assertTrue(metrics["quota_check"]["ok"])
            seal = json.loads((tree / "manifest.json").read_text(
                encoding="utf-8"))
            self.assertEqual(seal["purity_verdict"], "clean")
            self.assertGreater(seal["tree_digest_n_files"], 0)
            self.assertEqual(seal["w1_quota"], 0)
            self.assertTrue(any("never re-runs" in note
                                for note in seal["honest_notes"]))


class AuditPoison(Anchored):
    """The audit must fail loudly on a tampered ledger — a violation is
    an exit code, never a silent pass."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        rsi.ACTIVE_FIXTURE = "negative"
        poison = cls.work / "poison"
        rsi.phase_ph0(poison)
        cls.tree = poison / "rehearsal"
        rsi.phase_evo(poison, "scripted", 1)
        cls.rows = read_jsonl(cls.tree / "round_ledger.jsonl")

    @classmethod
    def tearDownClass(cls):
        rsi.ACTIVE_FIXTURE = "promotion"
        super().tearDownClass()

    def _audit(self) -> int:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rsi.phase_audit(self.work / "poison")
        return rc

    def _rewrite(self, rows: list[dict]) -> None:
        (self.tree / "round_ledger.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_w0_row_with_a_ratio_is_a_violation(self):
        rows = [dict(r) for r in self.rows]
        for r in rows:
            if r["type"] == "trial" and r["world"] == "w0":
                r["ratio"] = 0.9
                break
        else:
            self.fail("fixture has no W0 trial row")
        self._rewrite(rows)
        self.assertEqual(self._audit(), 1)

    def test_quota_overrun_is_a_violation(self):
        rows = [dict(r) for r in self.rows]
        extra = dict(next(r for r in rows if r["type"] == "trial"
                          and r["arm"] == "v1"))
        rows.append(extra)
        self._rewrite(rows)
        self.assertEqual(self._audit(), 1)

    def test_unpoisoned_tree_stays_clean(self):
        self._rewrite(self.rows)
        self.assertEqual(self._audit(), 0)


class LiveFaceRefusals(Anchored):
    def test_live_without_env_is_a_usage_error(self):
        saved = {k: os.environ.pop(k)
                 for k in ("QSA_LLM_BASE_URL", "QSA_LLM_API_KEY",
                           "QSA_LLM_MODEL") if k in os.environ}
        try:
            with tempfile.TemporaryDirectory() as td:
                rsi.phase_ph0(Path(td))
                with self.assertRaises(SystemExit):
                    rsi.phase_evo(Path(td), "live", rsi.MAX_ROUNDS)
        finally:
            os.environ.update(saved)

    def test_live_refuses_rehearsal_flags(self):
        # the CLI face: rehearsal-only flags must never reach live
        for argv in (["--phase", "evo", "--mode", "live",
                      "--rehearsal-rounds", "2"],
                     ["--phase", "evo", "--mode", "live",
                      "--rehearsal-fixture", "negative"]):
            with self.assertRaises(SystemExit):
                rsi.main(argv)

    def test_holdout_seal_is_explicit_and_plan_only_cannot_build(self):
        # the default holdout face is the PLAN (writes nothing); the real
        # build needs the explicit --seal face, which cannot be combined
        # with --plan-only
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(rsi.main(["--phase", "holdout"]), 0)
        plan = json.loads(buf.getvalue())
        self.assertEqual(plan["face"], "plan")
        self.assertFalse(plan["will_build"])
        self.assertEqual(set(plan["world_group"]["worlds"]),
                         {"h2", "h3", "w0f"})
        with self.assertRaises(SystemExit):
            rsi.main(["--phase", "holdout", "--plan-only", "--seal"])

    def test_holdout_verify_refuses_a_missing_seal(self):
        # the default holdout tree is not built yet: the tripwire refuses
        # (exit 1), it never waves a missing seal through
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(rsi.main(["--phase", "holdout-verify"]), 1)


if __name__ == "__main__":
    unittest.main()
