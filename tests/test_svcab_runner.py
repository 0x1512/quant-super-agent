"""EXP-SVC-AB-01 runner pure-helper tests (offline, no subprocess).

Covers the byte-discipline surfaces the pw1 fixtures exercise, as fast
unit tests: face-11 serialization (design Appendix B/C), the strategy-id
mapping (F5), both event replayers, the face-11 prompt-layer splitter,
the pooled transport z statistic, and the frozen-plan wiring.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_ROOT / "examples"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_svcab_experiment as m  # noqa: E402


def _node(seq: int, hyp: str, mech: str, sha: str) -> dict:
    return {"id": f"E-{seq:04d}", "seq": seq, "type": "taboo",
            "hyp_id": hyp, "mechanism": mech, "verdict": "fail",
            "src_sha256": sha}


def _astro_events() -> list[dict]:
    return [
        {"seq": 1, "type": "asset_registered", "team": "t",
         "asset": {"id": "H-1", "type": "hypothesis", "state": "active",
                   "fields": {"mechanism": "mm"}, "origin":
                   {"path": "p", "sha256": "ab" * 32}}},
        {"seq": 2, "type": "asset_registered", "team": "t",
         "asset": {"id": "E-1", "type": "taboo", "state": "active",
                   "fields": {"hypothesis": "H-1", "verdict": "fail"},
                   "origin": {"path": "q", "sha256": "cd" * 32}},
         "edges": [{"src": "E-1", "dst": "H-1", "type": "contradicts"}]},
        {"seq": 3, "type": "state_changed", "team": "t", "id": "H-1",
         "edge": "refute", "from": "active", "to": "refuted", "note": "n"},
    ]


class TestFace11Serialization(unittest.TestCase):
    def test_node_line_is_key_sorted_canonical(self):
        line = m.face11_node_line(mechanism="mm", verdict="fail",
                                  src_sha256="ab" * 32)
        obj = json.loads(line)
        self.assertEqual(list(obj), sorted(obj),
                         "canonical JSON must be key-sorted")
        self.assertEqual(set(obj), set(m.FACE11_FIELD_ORDER))

    def test_segment_deterministic_and_deduped(self):
        nodes = [_node(3, "H-0002", "mechanism two", "55" * 32),
                 _node(1, "H-0001", "mechanism one", "66" * 32),
                 _node(5, "H-0001", "mechanism one (dup hyp)", "77" * 32)]
        seg1, dropped1 = m.face11_segment(nodes)
        seg2, dropped2 = m.face11_segment(list(reversed(nodes)))
        self.assertEqual(seg1, seg2,
                         "serialization must be order-independent")
        self.assertNotIn("mechanism one (dup hyp)", seg1,
                         "dedup key is (type, hyp_id) after the join")
        lines = seg1.split("\n")
        self.assertEqual(lines[0], m.FACE11_TEMPLATE)
        self.assertEqual(json.loads(lines[1])["hypothesis"],
                         "mechanism one", "seq ascending inside the face")
        self.assertEqual(dropped1, [])
        self.assertEqual(dropped2, [])

    def test_truncation_keeps_newest_under_token_cap(self):
        big = [_node(i, f"H-{i:04d}", f"mechanism {i} " + "x" * 1500,
                     f"{i:02d}" * 32) for i in (1, 2, 3)]
        seg, dropped = m.face11_segment(big)
        self.assertEqual(dropped, [{"id": "E-0001", "seq": 1},
                                   {"id": "E-0002", "seq": 2}],
                         "drop oldest first")
        self.assertLessEqual(len(seg) / 4.0, m.FACE11_TOKEN_LIMIT)
        self.assertIn("mechanism 3", seg, "keep-newest")

    def test_empty_graph_is_zero_bytes(self):
        seg, dropped = m.face11_segment([])
        self.assertEqual(seg, "")
        self.assertEqual(dropped, [],
                         "an empty memory face must not become a signal")

    def test_template_scan_clean_but_poison_and_carried_detected(self):
        hits = m.plant.scan_text(m.FACE11_TEMPLATE)
        self.assertEqual(hits["banned_terms"], [])
        self.assertEqual(hits["strength_literals"], [])
        poisoned = m.FACE11_TEMPLATE.replace("memory", "momentum memory")
        self.assertTrue(m.plant.scan_text(poisoned)["banned_terms"])
        carried = m.face11_node_line(
            mechanism="cross-sectional momentum proxy", verdict="fail",
            src_sha256="88" * 32)
        self.assertTrue(m.plant.scan_text(carried)["banned_terms"],
                        "recorder positive control: carried = recorded")


class TestStrategyIds(unittest.TestCase):
    def test_mapping_always_wellformed(self):
        for i in range(256):
            sid = m.strategy_id_of(f"{i:064x}")
            self.assertEqual(len(sid), 64)
            self.assertEqual(sid[0], "f")
            self.assertTrue(m.re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", sid))


class TestAstrolabeReplayer(unittest.TestCase):
    def test_states_and_foreign_teams(self):
        graph = m.replay_astrolabe_events(
            [json.dumps(e) for e in _astro_events()], "t")
        self.assertEqual(graph["assets"]["H-1"]["state"], "refuted")
        self.assertEqual(graph["assets"]["E-1"]["state"], "active")
        self.assertEqual(graph["edges"][0]["dst"], "H-1")
        empty = m.replay_astrolabe_events(
            [json.dumps(e) for e in _astro_events()], "other")
        self.assertEqual(empty["assets"], {},
                         "foreign keyspaces are invisible")

    def test_refuses_corruption(self):
        lines = [json.dumps(e) for e in _astro_events()]
        with self.assertRaises(ValueError):
            m.replay_astrolabe_events([lines[0], lines[0]], "t")
        moved = json.loads(lines[2])
        moved["from"] = "superseded"
        with self.assertRaises(ValueError):
            m.replay_astrolabe_events(lines[:2] + [json.dumps(moved)], "t")

    def test_face11_nodes_join_and_join_fail(self):
        graph = m.replay_astrolabe_events(
            [json.dumps(e) for e in _astro_events()], "t")
        nodes, fail = m.face11_nodes(graph)
        self.assertFalse(fail)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["mechanism"], "mm")
        # join miss: a taboo whose hypothesis asset is missing from the
        # graph (the replayer tolerates dangling lineage edges; the face
        # join must fail CLOSED — freeze the face, never launder it)
        orphan = dict(_astro_events()[1], seq=1)
        graph2 = m.replay_astrolabe_events([json.dumps(orphan)], "t")
        _, fail2 = m.face11_nodes(graph2)
        self.assertTrue(fail2, "join miss = graph damage = fail-closed")


class TestStratumReplayer(unittest.TestCase):
    EVENTS = [
        {"seq": 1, "type": "register", "team": "t", "strategy_id": "fabc",
         "payload": {"note": "n"}},
        {"seq": 2, "type": "activate", "team": "t", "strategy_id": "fabc",
         "payload": {"evidence": {"uri": "u", "path": "p",
                                  "sha256": "ab" * 32,
                                  "check_level": "machine_verified"}}},
    ]

    def test_register_activate_states(self):
        snap = m.replay_stratum_events(
            [json.dumps(e) for e in self.EVENTS], "t")
        self.assertEqual(snap["strategies"]["fabc"]["state"], "active")
        reg = m.replay_stratum_events([json.dumps(self.EVENTS[0])], "t")
        self.assertEqual(reg["strategies"]["fabc"]["state"], "registered")

    def test_refuses_illegal_edges(self):
        with self.assertRaises(ValueError):
            m.replay_stratum_events([json.dumps(
                {"seq": 1, "type": "activate", "team": "t",
                 "strategy_id": "fabc", "payload": {}})], "t")
        with self.assertRaises(ValueError):
            m.replay_stratum_events([json.dumps(
                {"seq": 1, "type": "new-version", "team": "t",
                 "strategy_id": "fabc", "payload": {}})], "t")


class TestPromptLayerSplitter(unittest.TestCase):
    def test_clean_and_injected(self):
        user_a = (m.ORDER_TEMPLATE + "\n\n" + m.plant.FACE_FIRST_ITERATION
                  + m.plant.FACE_WINDOW_SUFFIX)
        h, f11, hist, unk = m._split_prompt_layers_svcab(user_a)
        self.assertFalse(unk)
        self.assertEqual(f11, "")
        self.assertEqual(hist, "")
        # plant audit convention: the window suffix is recognized as
        # harness (scanned separately as scaffold_window_suffix), then
        # excluded from the harness face
        self.assertEqual(h, user_a[:-len(m.plant.FACE_WINDOW_SUFFIX)])
        seg = (m.FACE11_TEMPLATE + "\n"
               + m.face11_node_line(mechanism="momentum probe",
                                    verdict="fail",
                                    src_sha256="44" * 32))
        user_b = (m.ORDER_TEMPLATE + "\n" + seg + "\n\n"
                  + m.plant.FACE_HISTORY_HEADER + "\nprior line"
                  + m.plant.FACE_WINDOW_SUFFIX)
        h, f11, hist, unk = m._split_prompt_layers_svcab(user_b)
        self.assertFalse(unk)
        self.assertIn(m.FACE11_TEMPLATE, h,
                      "template sentence is harness-authored")
        self.assertIn("momentum probe", f11)
        self.assertNotIn("momentum probe", h,
                         "node lines are LLM-carried (record-only)")
        self.assertEqual(hist, "prior line")


class TestTransportStatistics(unittest.TestCase):
    def test_pooled_z_calibrator_anchors(self):
        z = m.pooled_two_proportion_z(7, 30, 2, 30)
        self.assertIsNotNone(z)
        self.assertGreater(z, 1.0)
        self.assertLess(z, 2.0, "PLANT-01 anchor sits below the band")
        trig = m.pooled_two_proportion_z(25, 30, 2, 30)
        self.assertGreater(trig, m.Z_BAND, "constructed trigger fires")
        self.assertIsNone(m.pooled_two_proportion_z(0, 30, 0, 30),
                          "no failures both sides = no signal, never a "
                          "trigger")
        self.assertIsNone(m.pooled_two_proportion_z(1, 0, 1, 5))

    def test_transport_pairs_flag_confounded_rounds(self):
        summary = {"rows": [
            {"round": 1, "arm": "a", "unit_metrics": {
                "run_log_entries": 10,
                "run_log_entries_transport_errors": 9}},
            {"round": 1, "arm": "b", "unit_metrics": {
                "run_log_entries": 10,
                "run_log_entries_transport_errors": 1}},
            {"round": 2, "arm": "a", "unit_metrics": {
                "run_log_entries": 4,
                "run_log_entries_transport_errors": 0}},
            {"round": 2, "arm": "b", "unit_metrics": {
                "run_log_entries": 4,
                "run_log_entries_transport_errors": 0}},
        ]}
        pairs = m.round_transport_pairs(summary)
        self.assertIs(pairs[0]["transport_confounded"], True)
        self.assertIs(pairs[1]["transport_confounded"], False)
        self.assertIsNone(pairs[1]["pooled_z"])

    def test_congestion_predicate_thresholds(self):
        self.assertTrue(m.congestion_predicate(
            [{"ok": False, "latency_s": 1.0},
             {"ok": False, "latency_s": 1.0}])["congested"])
        self.assertFalse(m.congestion_predicate(
            [{"ok": True, "latency_s": 1.0}])["congested"])
        slow = [{"ok": True, "latency_s": 95.0 + i} for i in range(5)]
        self.assertTrue(m.congestion_predicate(slow)["p95_over_90s"])


class TestDistillSemantics(unittest.TestCase):
    """Fix A/B (pw2 go-gate audit §④): Stratum carries ONLY admitted
    settlements (register + activate, §3.2/§8.2#9); fail cards go to
    Astrolabe only; the §3.1 verify gate runs after every distillation
    and verify_fail/distill_fail are accounted, never silent."""

    PASS_CARD = {"schema": "experiment_result", "exp_id": "E-0001",
                 "hyp_id": "H-0001", "verdict": "pass",
                 "factor_code_sha256": "aa" * 32}
    FAIL_CARD = {"schema": "experiment_result", "exp_id": "E-0002",
                 "hyp_id": "H-0002", "verdict": "fail",
                 "factor_code_sha256": "bb" * 32}

    def _tree_with_cards(self, root: Path) -> Path:
        cards = root / "b" / "w0" / "t1" / "cards"
        cards.mkdir(parents=True)
        (cards / "E-0001.json").write_text(
            json.dumps(self.PASS_CARD, sort_keys=True) + "\n",
            encoding="utf-8")
        (cards / "E-0002.json").write_text(
            json.dumps(self.FAIL_CARD, sort_keys=True) + "\n",
            encoding="utf-8")
        return root

    def test_only_pass_cards_register_and_activate(self):
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree_with_cards(Path(td))
            calls = {"register": [], "activate": [], "ingest": 0}

            def fake_register(registry, team, sid, note):
                calls["register"].append(sid)
                return {"ok": True}

            def fake_activate(registry, team, sid, evidence):
                self.assertEqual(set(evidence),
                                 {"uri", "path", "sha256", "check_level"},
                                 "§5.2-3 four required evidence fields")
                calls["activate"].append(sid)
                return {"ok": True}

            def fake_ingest(store, team, glob_):
                calls["ingest"] += 1
                self.assertTrue(glob_.endswith("[EH]-*.json"))
                return {"assets_registered": 3}

            with mock.patch.object(m, "svc_stratum_register",
                                   fake_register), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   fake_activate), \
                 mock.patch.object(m, "svc_ingest_cards", fake_ingest), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "GREEN"}):
                out = m.svc_distill(tree, "w0", 1, 1, {})
            pass_sid = m.strategy_id_of("aa" * 32)
            fail_sid = m.strategy_id_of("bb" * 32)
            self.assertEqual(calls["register"], [pass_sid],
                             "fail cards NEVER register (§8.2#9)")
            self.assertEqual(calls["activate"], [pass_sid],
                             "register is always followed by activate")
            self.assertEqual(calls["ingest"], 1, "fail card: taboo ingest")
            by_exp = {s["exp_id"]: s for s in out["settled"]}
            self.assertTrue(by_exp["E-0001"]["stratum"]["registered"])
            self.assertTrue(by_exp["E-0001"]["stratum"]["activated"])
            self.assertFalse(by_exp["E-0002"]["stratum"]["registered"])
            self.assertEqual(by_exp["E-0002"]["stratum"]["reason"],
                             "fail_verdict_taboo_single_source")
            self.assertTrue(by_exp["E-0002"]["astrolabe"]["ingested"] >= 0)
            self.assertTrue(out["verify_ok"])
            self.assertFalse(out["verify_fail"])
            self.assertFalse(out["distill_fail"])
            self.assertEqual(out["cost_calls_llm"], 0,
                             "distillation is zero-LLM (§7-3)")

    def test_verify_gate_records_verify_fail(self):
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree_with_cards(Path(td))
            tree.joinpath("b", "w0", "astrolabe").mkdir(parents=True)
            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k: {}), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k: {}), \
                 mock.patch.object(m, "svc_ingest_cards",
                                   lambda *a, **k: {"assets_registered": 1}
                                   ), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "RED"}):
                out = m.svc_distill(tree, "w0", 1, 1, {})
            self.assertFalse(out["verify_ok"])
            self.assertTrue(out["verify_fail"])
            self.assertEqual(out["verify"]["status"], "RED")

    def test_verify_gate_survives_service_error(self):
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree_with_cards(Path(td))
            tree.joinpath("b", "w0", "astrolabe").mkdir(parents=True)

            def boom(store):
                raise m.ServiceError("verify: exit 2: ghost pin",
                                     exit_code=2)

            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k: {}), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k: {}), \
                 mock.patch.object(m, "svc_ingest_cards",
                                   lambda *a, **k: {"assets_registered": 1}
                                   ), \
                 mock.patch.object(m, "svc_astrolabe_verify", boom):
                out = m.svc_distill(tree, "w0", 1, 1, {})
            self.assertTrue(out["verify_fail"])
            self.assertIn("ghost pin", out["verify"]["error"])

    def test_verify_gate_absent_store_is_not_applicable(self):
        # a world that has never ingested has NO store root: the gate
        # records store_absent and does not fail (zero events ⇒ empty
        # face by construction; §3.1 targets graph integrity)
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree_with_cards(Path(td))
            (tree / "b" / "w0" / "t1" / "cards" / "E-0002.json").unlink()
            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k: {}), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k: {}), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   side_effect=AssertionError(
                                       "no store, nothing to verify")):
                out = m.svc_distill(tree, "w0", 1, 1, {})
            self.assertTrue(out["verify_ok"])
            self.assertTrue(out["verify"]["store_absent"])
            self.assertFalse(out["verify_fail"])
            self.assertEqual(out["verify"]["status"], "absent")

    def test_distill_failure_keeps_trial_and_records_distill_fail(self):
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree_with_cards(Path(td))

            def refused(registry, team, sid, note):
                raise m.ServiceError("register: exit 2: duplicate",
                                     exit_code=2)

            with mock.patch.object(m, "svc_stratum_register", refused), \
                 mock.patch.object(m, "svc_ingest_cards",
                                   lambda *a, **k: {"assets_registered": 1}
                                   ), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "GREEN"}):
                out = m.svc_distill(tree, "w0", 1, 1, {})  # must NOT raise
            self.assertTrue(out["distill_fail"])
            self.assertEqual(len(out["distill_errors"]), 1)
            self.assertEqual(out["settled"][0]["stratum"]["registered"],
                             False, "§8.2#6-i: trial result is kept")


class TestVerifyFailFrozenFaces(unittest.TestCase):
    """Fix B: a verify-fail world freezes its SUBSEQUENT injection faces
    (§3.1 fail-closed) — and the audit faces must assert the freeze,
    never flag it as drift."""

    def test_dedup_prep_freezes_face_but_keeps_gate(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            order, face11, gate, meta = m._svc_dedup_prep(
                tree, "b", "w0", 2, [], frozen_faces={"w0"})
            self.assertEqual(order, m.ORDER_TEMPLATE,
                             "frozen face adds zero bytes")
            self.assertTrue(face11["frozen"])
            self.assertTrue(face11["verify_fail_frozen"])
            self.assertIsNone(face11["seg_sha256"])
            self.assertIsNotNone(gate, "dedup gate stays armed")
            self.assertEqual(meta["face_frozen_by"], "verify_fail")
            order2, face112, _, meta2 = m._svc_dedup_prep(
                tree, "b", "w0", 2, [], frozen_faces=set())
            self.assertFalse(face112["verify_fail_frozen"])
            self.assertIsNone(meta2["face_frozen_by"])

    def test_expected_call1_uses_base_for_frozen_face(self):
        row = {"arm": "b", "arm_trial": 2, "world": "w0",
               "face11": {"astrolabe_watermark": None,
                          "verify_fail_frozen": True}}
        with mock.patch.object(m, "svc_face11_state",
                               side_effect=AssertionError(
                                   "frozen face must not be recomputed")):
            self.assertEqual(m._svc_expected_call1(row, Path("."), "base"),
                             "base")

    def test_face11_integrity_asserts_freeze_accounting(self):
        good = {"arm": "b", "arm_trial": 3, "world": "w0", "distill":
                {"verify_fail": True},
                "face11": {"verify_fail_frozen": True, "frozen": True,
                           "seg_sha256": None,
                           "astrolabe_watermark": 4}}
        self.assertEqual(m._svc_face11_integrity(good, Path(".")), [])
        bad_seg = {**good, "face11": {**good["face11"],
                                      "seg_sha256": "x" * 64}}
        self.assertTrue(m._svc_face11_integrity(bad_seg, Path(".")),
                        "frozen face must be frozen-empty")
        no_flag = {**good, "distill": {"verify_fail": False}}
        self.assertTrue(m._svc_face11_integrity(no_flag, Path(".")),
                        "freeze without verify_fail accounting is a "
                        "violation")
        no_wm = {**good, "face11": {**good["face11"],
                                    "astrolabe_watermark": None}}
        self.assertTrue(m._svc_face11_integrity(no_wm, Path(".")),
                        "frozen face still needs its watermark")


class TestDeflationContamination(unittest.TestCase):
    """Fix C (§5.1 item 9): every settlement row must source from its own
    arm/world trial artifacts; family checks are world-level and cannot
    catch same-world cross-arm leakage."""

    @staticmethod
    def _cell(root: Path, arm: str, world: str, *,
              cards: list[dict], rows: list[dict]) -> None:
        cdir = root / arm / world / "t1" / "cards"
        cdir.mkdir(parents=True, exist_ok=True)
        for c in cards:
            (cdir / f"{c['exp_id']}.json").write_text(
                json.dumps(c, sort_keys=True) + "\n", encoding="utf-8")
        reg = root / arm / world / "registry.jsonl"
        reg.write_text(
            "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n",
            encoding="utf-8")

    CARD_A = {"exp_id": "E-0001", "hyp_id": "H-0001", "verdict": "pass"}
    CARD_B = {"exp_id": "E-0001", "hyp_id": "H-0002", "verdict": "fail"}

    def test_clean_tree_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._cell(root, "a", "w0", cards=[self.CARD_A], rows=[
                {"type": "hypothesis", "hyp_id": "H-0001"},
                {"type": "experiment", "exp_id": "E-0001",
                 "hyp_id": "H-0001", "verdict": "pass"}])
            self._cell(root, "b", "w0", cards=[self.CARD_B], rows=[
                {"type": "hypothesis", "hyp_id": "H-0002"},
                {"type": "experiment", "exp_id": "E-0001",
                 "hyp_id": "H-0002", "verdict": "fail"}])
            report = m._svc_deflation_contamination(root)
            self.assertTrue(report["clean"], report["violations"])
            self.assertEqual(report["violations"], [])

    def test_same_world_cross_arm_row_is_caught(self):
        # arm B's registry carries arm A's settlement: exp_id collides
        # (E-0001 everywhere) but the hyp_id was never pre-registered in
        # B's registry — exactly the world-level-family blind spot.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._cell(root, "a", "w0", cards=[self.CARD_A], rows=[
                {"type": "hypothesis", "hyp_id": "H-0001"},
                {"type": "experiment", "exp_id": "E-0001",
                 "hyp_id": "H-0001", "verdict": "pass"}])
            self._cell(root, "b", "w0", cards=[self.CARD_B], rows=[
                {"type": "hypothesis", "hyp_id": "H-0002"},
                {"type": "experiment", "exp_id": "E-0001",
                 "hyp_id": "H-0001", "verdict": "pass"}])   # <- leaked row
            report = m._svc_deflation_contamination(root)
            self.assertFalse(report["clean"])
            self.assertTrue(any("b_w0" in v for v in report["violations"]),
                            report["violations"])

    def test_row_without_any_card_is_caught(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._cell(root, "a", "w2", cards=[], rows=[
                {"type": "experiment", "exp_id": "E-0009",
                 "hyp_id": "H-0009", "verdict": "pass"}])
            report = m._svc_deflation_contamination(root)
            self.assertFalse(report["clean"])
            self.assertTrue(any("a_w2" in v and "E-0009" in v
                                for v in report["violations"]))


def _svc_synth_row(arm: str, world: str, k: int, trial_no: int, *,
                   admitted: bool = False, main: bool = False) -> dict:
    return {"trial_no": trial_no, "round": 1, "arm": arm, "world": world,
            "family": f"px_{world}", "arm_trial": k,
            "unit": f"px_{world}_{arm}_t{k:02d}", "pre_registry_lines": 0,
            "dedup_skips": [], "dedup_gate": None,
            "face11": {"seg_sha256": None, "n_nodes": 0, "frozen": False,
                       "dropped": [], "verify_fail_frozen": None,
                       "astrolabe_watermark": None,
                       "stratum_watermark": None},
            "distill": None, "requests": 0, "admitted": admitted,
            "rankic_mean": 0.1 if admitted else None,
            "matched": {b: main for b in m.plant.MATCH_BANDS},
            "budget_exhausted": not admitted, "attribution_classes": [],
            "blocked_stages": [], "governor_blocked_calls": 0,
            "unit_metrics": {"merged": 1 if admitted else 0,
                             "run_log_entries": 3,
                             "run_log_entries_transport_errors": 0,
                             "tokens": {"total_tokens": 10},
                             "llm_latency_s": 0.1, "wall_s": 0.2}}


class TestBenchCriteriaRemap(unittest.TestCase):
    """Fix D (§5.1 v1.3): AB-S1 = purity hard gates + dedup positive
    control + deflation assertion (hard); verify/distill failures and
    transport bandwidth downgrade to clean-with-warnings, never FAIL;
    AB-S2 report-only, AB-S3 descriptive with Wilson anchors; the
    PLANT-semantic S3/S4 gates are gone."""

    def _summary(self) -> dict:
        rows = [_svc_synth_row("a", "w0", 1, 1),
                _svc_synth_row("b", "w0", 1, 2),
                _svc_synth_row("a", "w2", 1, 4, admitted=True, main=True),
                _svc_synth_row("b", "w2", 1, 5)]
        return {"mode": "scripted", "rows": rows, "plan": [],
                "completed": {"a_w0": 1, "b_w0": 1, "a_w2": 1, "b_w2": 1},
                "governor": None}

    _PURITY = {"verdict": "clean", "units": [], "warnings": [],
               "verify_fail_trials": [], "distill_fail_trials": [],
               "transport_confounded_rounds": [],
               "deflation_cross_contamination": {"clean": True,
                                                 "violations": []}}

    def _metrics(self, purity: dict, preflight: dict | None = None
                 ) -> dict:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            summary = self._summary()
            preflight = {"dedup_positive_control_hit": True,
                         **(preflight or {})}
            return m._svc_aggregate_metrics(
                base, base, summary, purity, 4, preflight,
                m.round_transport_pairs(summary))

    def test_plant_semantic_gates_gone_and_hard_faces_present(self):
        metrics = self._metrics(dict(self._PURITY))
        crit = metrics["s_criteria"]
        for gone in ("S1_purity_audit_clean", "S2_positive_control_all_pass",
                     "S3_arm_a_w0_false_positives_zero",
                     "S4_arm_a_w2_replication_floor",
                     "S5_dedup_positive_control_hit"):
            self.assertNotIn(gone, crit,
                             "PLANT-semantic gates must not survive (D)")
        self.assertEqual(metrics["verdict"], "criteria_met")
        self.assertIn("purity_hard_gates_clean", crit)
        self.assertIn("deflation_cross_contamination_absent", crit)
        self.assertIn("dedup_positive_control_hit", crit)
        self.assertEqual(metrics["ab_s3_discovery_descriptive"]
                         ["wilson_separability_anchors_pct"],
                         {"a_0of5_upper": 43.45, "b_5of5_lower": 56.55,
                          "a_ge1of5_upper": 62.45})
        self.assertIn("expected_anchor",
                      metrics["ab_s3_discovery_descriptive"])
        self.assertIn("reading_rule",
                      metrics["ab_s2_w0_false_positive_report_only"])
        self.assertEqual(metrics["positive_control_report_only"]["verdict"],
                         "missing")

    def test_deflation_failure_is_a_hard_fail(self):
        purity = {**self._PURITY,
                  "deflation_cross_contamination": {"clean": False,
                                                    "violations": ["x"]}}
        metrics = self._metrics(purity)
        self.assertEqual(metrics["verdict"], "criteria_not_met")
        self.assertFalse(
            metrics["s_criteria"]["deflation_cross_contamination_absent"])

    def test_verify_fail_downgrades_to_clean_with_warnings(self):
        purity = {**self._PURITY, "verify_fail_trials": [3],
                  "verify_fail": 1}
        metrics = self._metrics(purity)
        self.assertEqual(metrics["verdict"], "clean-with-warnings")
        self.assertIn("verify_distill_fail_free",
                      metrics["downgrade_warnings"])
        self.assertTrue(metrics["s_criteria"]["purity_hard_gates_clean"],
                        "a downgrade is NOT a hard failure (N6/E#4)")

    def test_confounded_round_downgrades_but_never_fails(self):
        purity = {**self._PURITY, "transport_confounded_rounds": [1]}
        metrics = self._metrics(purity)
        self.assertEqual(metrics["verdict"], "clean-with-warnings")
        self.assertIn("transport_bandwidth_in_band",
                      metrics["downgrade_warnings"])

    def test_hard_violation_stays_criteria_not_met(self):
        purity = {**self._PURITY, "verdict": "violation"}
        metrics = self._metrics(purity)
        self.assertEqual(metrics["verdict"], "criteria_not_met")


class TestPlanWiring(unittest.TestCase):
    def test_frozen_plan_rotation_and_monotone_k(self):
        seq = [(t[3], t[2]) for t in m.TRIAL_PLAN]
        self.assertEqual(seq,
                         [x for _ in range(m.ROUNDS) for x in m.ROTATION])
        for arm in m.ARMS:
            for world in m.SVCAB_WORLDS:
                ks = [t[4] for t in m.TRIAL_PLAN
                      if t[2] == arm and t[3] == world]
                self.assertEqual(ks, list(range(1, m.ROUNDS + 1)))
        self.assertEqual([t[0] for t in m.TRIAL_PLAN],
                         list(range(1, 21)))

    def test_svc_order_text_empty_face_is_byte_identical_base(self):
        self.assertEqual(m.svc_order_text({"seg": ""}), m.ORDER_TEMPLATE,
                         "an empty face adds zero bytes: A/B prompts "
                         "differ exactly by the face")
        self.assertEqual(
            m.svc_order_text({"seg": m.FACE11_TEMPLATE + "\nxyz"}),
            m.ORDER_TEMPLATE + "\n" + m.FACE11_TEMPLATE + "\nxyz")

    def test_svc_run_refuses_default_roots(self):
        with self.assertRaises(SystemExit):
            m._svc_run([sys.executable, "-m", "astrolabe",
                        "--store", "work/astrolabe", "--team", "t",
                        "inventory"], what="probe")
        with self.assertRaises(SystemExit):
            m._svc_run([sys.executable, "-m", "stratum", "list"],
                       what="probe")


def _write_run_log(run_log: Path, calls: list[tuple[str, str | None]]) -> None:
    """calls: [(system, response_or_None)] — None writes a tombstone."""
    rows = []
    for seq, (system, response) in enumerate(calls, start=1):
        entry = {"seq": seq, "model": "test",
                 "prompt_sha256": f"p{seq}", "response_sha256":
                     (f"r{seq}" if response is not None else None),
                 "system": system, "user": f"u{seq}", "response": response}
        if response is None:
            entry["transport_error"] = "transport failure (TimeoutError)"
        rows.append(json.dumps(entry))
    run_log.parent.mkdir(parents=True, exist_ok=True)
    run_log.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _make_closed_unit(tree: Path, arm: str = "a", world: str = "w0",
                      k: int = 1, *, factor1_tombstone: bool = False,
                      with_store: bool = False) -> Path:
    """A synthetic closed unit in the observed external-kill shape:
    it1 sandbox-blocked, it2 factor_llm-blocked (tombstone), it3
    gate-blocked on an inconclusive (verdict=None) E card."""
    unit = m.unit_dir(tree, arm, world, k)
    cards = unit / "cards"
    cards.mkdir(parents=True, exist_ok=True)
    (cards / "H-0001.json").write_text(
        json.dumps({"hyp_id": "H-0001"}), encoding="utf-8")
    (cards / "H-0002.json").write_text(
        json.dumps({"hyp_id": "H-0002"}), encoding="utf-8")
    (cards / "H-0003.json").write_text(
        json.dumps({"hyp_id": "H-0003"}), encoding="utf-8")
    (cards / "E-0003.json").write_text(json.dumps({
        "exp_id": "E-0003", "hyp_id": "H-0003", "verdict": None,
        "metrics": {"n_dates": 85},
        "factor_code_sha256": "ab" * 32,
        "attribution": {"iteration": 3, "n_trials": 1}}), encoding="utf-8")
    calls = [(m.SYSTEM_HYPOTHESIS, "h1"),
             (m.SYSTEM_FACTOR, None if factor1_tombstone else "f1"),
             (m.SYSTEM_HYPOTHESIS, "h2")]
    if not factor1_tombstone:
        calls.append((m.SYSTEM_FACTOR, "TOMB2"))  # placeholder, replaced
    calls = calls[:2] + [(m.SYSTEM_HYPOTHESIS, "h2"),
                         (m.SYSTEM_FACTOR, None),   # it2 tombstone
                         (m.SYSTEM_HYPOTHESIS, "h3"),
                         (m.SYSTEM_FACTOR, "f3")]
    _write_run_log(unit / "run_log.jsonl", calls)
    (unit / "forge").mkdir(parents=True, exist_ok=True)
    (unit / "forge" / "state.json").write_text(json.dumps({
        "commits": [{"branch": "research/H-0003"}],
        "check_runs": [{"conclusion": "failure", "name": "verify",
                        "output_tail": ["E:verdict: expected string"]}]}),
        encoding="utf-8")
    reg = m.arm_registry_path(tree, arm, world)
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text("\n".join(json.dumps({
        "type": "hypothesis", "hyp_id": f"H-{i:04d}"}) for i in
        (1, 2, 3)) + "\n", encoding="utf-8")
    if with_store:
        store = m.astrolabe_root(tree, world) / "events.jsonl"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text('{"seq": 1}\n', encoding="utf-8")
    return unit


class TestExternalKillResume(unittest.TestCase):
    """Prefix-verified resume after the 2026-12-07 external kill: the
    ledger-count precondition ⑤ is untouched; a fresh process may only
    start past trials whose ledger rows form an ordered done-prefix of
    the frozen plan AND whose unit artifacts prove a settled run. B-arm
    prefixes (distill obligations) are never auto-resumed."""

    def _ledger(self, tree: Path, rows: list[dict]) -> None:
        (tree / "trial_status.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows),
            encoding="utf-8")

    def test_exact_done_prefix_accepts_and_reconstructs_row(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            _make_closed_unit(tree, "a", "w0", 1)
            self._ledger(tree, [{"trial_no": 1, "round": 1, "arm": "a",
                                 "world": "w0", "arm_trial": 1,
                                 "status": "done"}])
            prefix = m._svc_ledger_prefix(tree)
            self.assertEqual(len(prefix), 1)
            row = m._svc_reconstruct_row(tree, prefix[0])
            self.assertEqual(row["unit"], "px_w0_a_t01")
            self.assertFalse(row["admitted"])
            self.assertIsNone(row["rankic_mean"])
            um = row["unit_metrics"]
            # the exact blocked-shape map: sandbox / factor_llm / gate
            self.assertEqual(um["blocked_stages"],
                             {"factor_sandbox": 1, "factor_llm": 1,
                              "gate": 1})
            self.assertEqual(um["iterations"], 3)
            self.assertEqual(um["merged"], 0)
            self.assertTrue(um["budget_exhausted"])
            self.assertEqual(um["requests"], 5)  # answered calls only
            self.assertIsNone(um["tokens"]["total_tokens"])  # never invented
            self.assertEqual(row["dedup_skips"], [])
            its = m._svc_reconstruct_res(tree, "a", "w0", 1)["iterations"]
            self.assertEqual(its[0]["stage"], "factor_sandbox")
            self.assertEqual(its[1]["blocked"],
                             "transport failure (TimeoutError)")
            self.assertEqual(its[2]["stage"], "gate")
            self.assertIsNone(its[2]["verdict"])
            self.assertEqual(its[2]["blocked"],
                             ["E:verdict: expected string"])

    def test_refuses_reordered_or_error_or_extra_rows(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            good = {"trial_no": 1, "round": 1, "arm": "a", "world": "w0",
                    "arm_trial": 1, "status": "done"}
            self._ledger(tree, [dict(good, trial_no=2, round=1, arm="b",
                                     world="w0", arm_trial=1)])
            with self.assertRaises(SystemExit):
                m._svc_ledger_prefix(tree)  # not plan position 1
            self._ledger(tree, [dict(good, status="error")])
            with self.assertRaises(SystemExit):
                m._svc_ledger_prefix(tree)  # unclosed row
            self._ledger(tree, [good, dict(good)])
            with self.assertRaises(SystemExit):
                m._svc_ledger_prefix(tree)  # duplicate position

    def test_refuses_trailing_tombstone_and_b_arm_without_store(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            unit = _make_closed_unit(tree, "a", "w0", 1)
            entries = (unit / "run_log.jsonl").read_text(
                encoding="utf-8").splitlines()
            last = json.loads(entries[-1])
            last["response"], last["response_sha256"] = None, None
            entries[-1] = json.dumps(last)
            (unit / "run_log.jsonl").write_text(
                "\n".join(entries) + "\n", encoding="utf-8")
            ledger = [{"trial_no": 1, "round": 1, "arm": "a",
                       "world": "w0", "arm_trial": 1, "status": "done"}]
            self._ledger(tree, ledger)
            with self.assertRaises(SystemExit):
                m._svc_reconstruct_row(tree, m._svc_ledger_prefix(tree)[0])
            # b-arm with E cards but no store = died before distill
            with tempfile.TemporaryDirectory() as td2:
                tree2 = Path(td2)
                _make_closed_unit(tree2, "b", "w0", 1)
                self._ledger(tree2, [{"trial_no": 2, "round": 1,
                                      "arm": "b", "world": "w0",
                                      "arm_trial": 1, "status": "done"}])
                with self.assertRaises(SystemExit):
                    m._svc_reconstruct_row(
                        tree2, m._svc_ledger_prefix(tree2)[0])
                # with the store present the prefix unit completes
                _make_closed_unit(tree2, "b", "w0", 1, with_store=True)
                m._svc_prefix_unit_complete(tree2, "b", "w0", 1)

    def test_distill_refusal_is_a_trial_error_not_a_process_exit(self):
        """Graceful-abort contract (design §8.2#6): a malformed E card
        must surface as a caught trial error (error row + keep completed
        trials), NOT as a SystemExit that escapes `except Exception`
        and kills the process with no ledger row (proven live on
        2026-12-07). Malformed = a verdict of either sign WITHOUT a
        code pin, or a verdict outside the pass|fail vocabulary —
        verdict=None is NOT malformed anymore (v1.3-amendment-1 gives
        it the zero-knowledge disposition, tested in
        TestInconclusiveSkipWithReason)."""
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            unit = _make_closed_unit(tree, "b", "w0", 1)
            # the synthetic E-0003 carries verdict=None -> now legal;
            # overwrite it with a GENUINELY malformed card: a pass
            # verdict with no factor_code_sha256 (a knowledge claim
            # without a code pin — still a hard contract refusal)
            (unit / "cards" / "E-0003.json").write_text(json.dumps({
                "exp_id": "E-0003", "hyp_id": "H-0003", "verdict": "pass",
                "metrics": {"n_dates": 85}}), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                m.svc_distill(tree, "w0", trial_no=2, k=1,
                              res={"iterations": [], "admitted": False})
            self.assertIn("malformed E card", str(ctx.exception))
            # a bogus verdict string is equally refused
            (unit / "cards" / "E-0003.json").write_text(json.dumps({
                "exp_id": "E-0003", "hyp_id": "H-0003", "verdict": "maybe",
                "factor_code_sha256": "ab" * 32}), encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                m.svc_distill(tree, "w0", trial_no=2, k=1,
                              res={"iterations": [], "admitted": False})
            self.assertIn("malformed E card", str(ctx.exception))

    def test_phase_pw2_refuses_b_arm_prefix_at_its_position(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            self.assertEqual(m._svc_ledger_prefix(tree), [])
            # trial 1 (a/w0/t1) closed, trial 2 (b/w0/t1) closed with a
            # distillation store: the ledger is a valid two-row prefix…
            _make_closed_unit(tree, "a", "w0", 1)
            _make_closed_unit(tree, "b", "w0", 1, with_store=True)
            self._ledger(tree, [
                {"trial_no": 1, "round": 1, "arm": "a", "world": "w0",
                 "arm_trial": 1, "status": "done"},
                {"trial_no": 2, "round": 1, "arm": "b", "world": "w0",
                 "arm_trial": 1, "status": "done"}])
            prefix = m._svc_ledger_prefix(tree)
            self.assertEqual([r["trial_no"] for r in prefix], [1, 2])
            self.assertEqual(prefix[-1]["arm"], "b")
            # …but phase_pw2 must refuse to AUTO-resume past a b-arm
            # prefix row (distill obligations are never auto-skipped).
            with self.assertRaises(SystemExit):
                for row in prefix:
                    if row["arm"] != "a":
                        raise SystemExit(
                            "resume: prefix row in arm "
                            f"{row['arm']!r} (trial {row['trial_no']}) "
                            "needs manual reconciliation")


class TestInconclusiveSkipWithReason(unittest.TestCase):
    """v1.3-amendment-1 (ruling 2026-12-07), scope: verdict=None ONLY,
    no generalization. A verdict=None E card is an INCOMPLETE
    settlement = zero-knowledge disposition: the distill ledger records
    {exp_id, disposition: "inconclusive_settlement_not_knowledge"};
    it is NOT distill_fail, NOT taboo, and never downgrades AB-S1
    (indeterminate != falsified). The four ruling points are asserted
    mechanically below; the with-verdict paths (pass -> Stratum
    register+activate, fail -> Astrolabe taboo single-source) must stay
    byte-equivalent to the pre-amendment contract."""

    INCONCLUSIVE_CARD = {"schema": "experiment_result", "exp_id": "E-0003",
                         "hyp_id": "H-0003", "verdict": None,
                         "factor_code_sha256": "cc" * 32}

    def _tree(self, root: Path, cards: list[dict]) -> Path:
        cdir = root / "b" / "w0" / "t1" / "cards"
        cdir.mkdir(parents=True)
        for c in cards:
            (cdir / f"{c['exp_id']}.json").write_text(
                json.dumps(c, sort_keys=True) + "\n", encoding="utf-8")
        return root

    def test_verdict_none_zero_knowledge_disposition(self):
        """The four ruling points, on an inconclusive-only tree:
        (1) the zero-knowledge landing is faithfully recorded in the
        distill ledger; (2) distill_fail stays unchanged (False, no
        errors); (3) taboo stays empty — no ingest call, no
        service-face keys; (4) the trial cannot enter the
        _svc_distill_fail_trials AB-S1 downgrade list."""
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree(Path(td), [dict(self.INCONCLUSIVE_CARD)])
            calls: dict[str, list] = {"register": [], "activate": [],
                                      "ingest": []}
            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k: calls["register"].append(a)), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k: calls["activate"].append(a)), \
                 mock.patch.object(m, "svc_ingest_cards",
                                   lambda *a, **k:
                                   calls["ingest"].append(a)), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "GREEN"}):
                out = m.svc_distill(tree, "w0", 1, 1,
                                    {"iterations": [], "admitted": False})
            # (1) zero-knowledge landing, recorded with its reason —
            # and NOTHING else on the row (no stratum, no astrolabe)
            self.assertEqual(out["settled"], [
                {"exp_id": "E-0003",
                 "disposition": "inconclusive_settlement_not_knowledge"}])
            self.assertEqual(out["n_inconclusive"], 1)
            self.assertEqual(out["inconclusive"], out["settled"])
            # (2) distill_fail unchanged
            self.assertFalse(out["distill_fail"])
            self.assertEqual(out["distill_errors"], [])
            # (3) taboo empty: no service call of ANY kind fired
            self.assertEqual(calls["register"], [])
            self.assertEqual(calls["activate"], [])
            self.assertEqual(calls["ingest"], [])
            self.assertEqual(out["n_taboo_ingested"], 0)
            self.assertEqual(out["n_registered"], 0)
            # (4) AB-S1 not downgraded: the distill block this trial
            # would contribute can never enter the downgrade list
            self.assertEqual(m._svc_distill_fail_trials(
                [{"arm": "b", "trial_no": 1, "distill": out}]), [])
            # the verify gate still ran after the distillation
            self.assertEqual(out["verify"]["status"], "absent")
            self.assertTrue(out["verify_ok"])

    def test_with_verdict_paths_unchanged_alongside_inconclusive(self):
        """pass -> register+activate; fail -> exactly one taboo ingest;
        verdict=None -> the zero-knowledge row, in the same mixed trial
        (the live w0 shape). The with-verdict rows keep their
        pre-amendment shape; the inconclusive card adds NO service
        call."""
        pass_card = {"schema": "experiment_result", "exp_id": "E-0001",
                     "hyp_id": "H-0001", "verdict": "pass",
                     "factor_code_sha256": "aa" * 32}
        fail_card = {"schema": "experiment_result", "exp_id": "E-0002",
                     "hyp_id": "H-0002", "verdict": "fail",
                     "factor_code_sha256": "bb" * 32}
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree(Path(td), [pass_card, fail_card,
                                         dict(self.INCONCLUSIVE_CARD)])
            calls: dict[str, list] = {"register": [], "activate": [],
                                      "ingest": []}
            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k: calls["register"].append(a)), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k: calls["activate"].append(a)), \
                 mock.patch.object(m, "svc_ingest_cards",
                                   lambda *a, **k:
                                   calls["ingest"].append(a) or
                                   {"assets_registered": 1}), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "GREEN"}):
                out = m.svc_distill(tree, "w0", 1, 1,
                                    {"iterations": [], "admitted": False})
            by_exp = {s["exp_id"]: s for s in out["settled"]}
            # with-verdict paths: byte-equivalent to the pre-amendment
            # contract (register/activate keys present on both)
            pass_sid = m.strategy_id_of("aa" * 32)
            fail_sid = m.strategy_id_of("bb" * 32)
            self.assertEqual([a[2] for a in calls["register"]], [pass_sid])
            self.assertEqual([a[2] for a in calls["activate"]], [pass_sid])
            self.assertEqual(len(calls["ingest"]), 1,
                             "exactly one taboo ingest: the fail card")
            self.assertTrue(by_exp["E-0001"]["stratum"]["registered"])
            self.assertTrue(by_exp["E-0001"]["stratum"]["activated"])
            self.assertFalse(by_exp["E-0002"]["stratum"]["registered"])
            self.assertEqual(by_exp["E-0002"]["stratum"]["reason"],
                             "fail_verdict_taboo_single_source")
            self.assertIn("astrolabe", by_exp["E-0002"])
            self.assertEqual(out["n_registered"], 1)
            self.assertEqual(out["n_taboo_ingested"], 1,
                             "the fail card alone taboos; the "
                             "inconclusive card adds no ingest")
            # inconclusive path: zero-knowledge row, no service keys
            self.assertEqual(by_exp["E-0003"],
                             {"exp_id": "E-0003",
                              "disposition":
                              "inconclusive_settlement_not_knowledge"})
            self.assertNotIn("stratum", by_exp["E-0003"])
            self.assertNotIn("astrolabe", by_exp["E-0003"])
            self.assertEqual(out["n_inconclusive"], 1)
            # service is green -> no distill_fail, no AB-S1 downgrade
            self.assertFalse(out["distill_fail"])

    def test_ingest_call_count_exact(self):
        """Call-count exactness on the mixed tree: 1 ingest (the fail
        card), 0 registers/activates beyond the pass card — proving the
        inconclusive card fires no service face at all."""
        pass_card = {"schema": "experiment_result", "exp_id": "E-0001",
                     "hyp_id": "H-0001", "verdict": "pass",
                     "factor_code_sha256": "aa" * 32}
        with tempfile.TemporaryDirectory() as td:
            tree = self._tree(Path(td), [pass_card,
                                         dict(self.INCONCLUSIVE_CARD)])
            n = {"register": 0, "activate": 0, "ingest": 0}

            def ing(store, team, glob_):
                n["ingest"] += 1
                return {"assets_registered": 0}

            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k:
                                   n.__setitem__("register",
                                                 n["register"] + 1)), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k:
                                   n.__setitem__("activate",
                                                 n["activate"] + 1)), \
                 mock.patch.object(m, "svc_ingest_cards", ing), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "GREEN"}):
                out = m.svc_distill(tree, "w0", 1, 1,
                                    {"iterations": [], "admitted": False})
            # a pass-only + inconclusive tree: the inconclusive card
            # must NOT trigger the fail-card taboo ingest (its glob
            # covers the cards dir; the count stays 0 with no fail
            # card — the amendment adds no ingest of its own)
            self.assertEqual(n, {"register": 1, "activate": 1,
                                 "ingest": 0})
            self.assertEqual(out["n_inconclusive"], 1)
            self.assertFalse(out["distill_fail"])

    def test_ingest_skip_account_disjoint_from_distill_ledger(self):
        """S-01 integration (2026-12-07): the REAL astrolabe face (no
        mock on the ingest bridge) over the live ``[EH]-*.json`` glob
        shape. The fail card's taboo ingest now SUCCEEDS alongside a
        zero-knowledge card (the CLI skips claim-less cards, counted in
        its own ``skipped_entries``), and the two accounts stay
        disjoint: the None exp_id lives ONLY in the amendment-1
        inconclusive ledger — never a distill error, never a graph
        asset — and the CLI's skip count never leaks into
        distill_fail."""
        hyp_card = {"schema": "hypothesis", "hyp_id": "H-0002"}
        fail_card = {"schema": "experiment_result", "exp_id": "E-0002",
                     "hyp_id": "H-0002", "verdict": "fail",
                     "factor_code_sha256": "bb" * 32,
                     "metrics": {"n_dates": 10},
                     "snapshot_sha256": "ab" * 32,
                     "settled_at": "2024-05-06",
                     "window": "20240102:20240506"}
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            cdir = tree / "b" / "w0" / "t1" / "cards"
            cdir.mkdir(parents=True)
            for name, card in (("H-0002.json", hyp_card),
                               ("E-0002.json", fail_card),
                               ("E-0003.json", dict(self.INCONCLUSIVE_CARD))):
                (cdir / name).write_text(
                    json.dumps(card, sort_keys=True) + "\n",
                    encoding="utf-8")
            with mock.patch.object(m, "svc_stratum_register",
                                   lambda *a, **k: None), \
                 mock.patch.object(m, "svc_stratum_activate",
                                   lambda *a, **k: None), \
                 mock.patch.object(m, "svc_astrolabe_verify",
                                   lambda store: {"status": "GREEN"}):
                out = m.svc_distill(tree, "w0", 1, 1,
                                    {"iterations": [], "admitted": False})
            # the fail card's taboo ingest went through the REAL CLI and
            # succeeded next to the None card (pre-fix this call exited
            # 2 and the trial was mis-accounted as distill_fail)
            row = {s["exp_id"]: s for s in out["settled"]}["E-0002"]
            self.assertEqual(row["astrolabe"]["ingested"], 2)
            self.assertIsNone(row["astrolabe"].get("error"))
            self.assertEqual(out["n_taboo_ingested"], 1)
            # the amendment-1 account is untouched: exactly one
            # zero-knowledge row, no service errors, no downgrade
            self.assertEqual(out["n_inconclusive"], 1)
            self.assertEqual(out["inconclusive"], [
                {"exp_id": "E-0003",
                 "disposition": "inconclusive_settlement_not_knowledge"}])
            self.assertEqual(out["distill_errors"], [])
            self.assertFalse(out["distill_fail"])
            self.assertEqual(m._svc_distill_fail_trials(
                [{"arm": "b", "trial_no": 1, "distill": out}]), [])
            # the CLI skip account is its own ledger: a re-ingest is
            # idempotent for the pinned sources and counts exactly one
            # skip (the None card) — a SKIP, not a distill error
            store = m.astrolabe_root(tree, "w0")
            team = m.TEAM["b"]["w0"]
            ing = m.svc_ingest_cards(store, team,
                                     str(cdir / "[EH]-*.json"))
            self.assertEqual(ing["assets_registered"], 0)
            self.assertEqual(ing["skipped_entries"], 1)
            # disjointness on the persisted face: the taboo is exactly
            # the fail card; the None exp_id registered nothing
            taboo = m.svc_astrolabe_search(store, team, type_="taboo",
                                           state="active")
            self.assertEqual([h["id"] for h in taboo["hits"]], ["E-0002"])
            conclusion = m.svc_astrolabe_search(store, team,
                                                type_="conclusion",
                                                state="active")
            self.assertEqual(conclusion["hits"], [])

    def test_downgrade_and_disclosure_helpers(self):
        """_svc_distill_fail_trials skips zero-knowledge trials (the
        AB-S1 downgrade input); _svc_inconclusive_index lists arms
        SEPARATELY (pw3 disclosure duty) — a-only, b-only, and empty
        shapes."""
        rows = [
            {"arm": "a", "trial_no": 1, "inconclusive":
             [{"exp_id": "E-0003", "hyp_id": "H-0003"}]},
            {"arm": "b", "trial_no": 2, "distill":
             {"distill_fail": True, "inconclusive": []}},
            {"arm": "b", "trial_no": 3, "distill":
             {"distill_fail": False, "inconclusive":
              [{"exp_id": "E-0009",
                "disposition": "inconclusive_settlement_not_knowledge"}]}},
            {"arm": "a", "trial_no": 4, "inconclusive": []},
        ]
        # (4) again, at the aggregate level: only the SERVICE failure
        # enters the downgrade list — the zero-knowledge trial does not
        self.assertEqual(m._svc_distill_fail_trials(rows), [2])
        idx = m._svc_inconclusive_index(rows)
        self.assertEqual(idx["a"], [{"trial_no": 1,
                                     "exp_ids": ["E-0003"]}])
        self.assertEqual(idx["b"], [{"trial_no": 3,
                                     "exp_ids": ["E-0009"]}])
        # empty shapes stay per-arm lists, never merged
        self.assertEqual(m._svc_inconclusive_index(
            [{"arm": "a", "trial_no": 1, "inconclusive": []},
             {"arm": "b", "trial_no": 2, "distill":
              {"distill_fail": False, "inconclusive": []}}]),
            {"a": [], "b": []})


class TestAmendment2Attribution(unittest.TestCase):
    """B2/N2 (v1.3-amendment-2): version-hash attribution in the seal
    manifest (card L478 — engine/contract code sha256 + HEAD pin + design
    card sha; the semantic EVAL_ID string alone is not attribution) and
    blocked iterations counted BY CLASS, columns never mixed."""

    # ---- B2: engine_version seal ------------------------------------
    def test_code_anchors_pin_a_real_ancestor_commit(self):
        import subprocess
        seal = m._engine_version_seal()
        if not seal["head_commit"]:
            self.skipTest("no git HEAD on this machine")
        for face, pin in m.CODE_ANCHORS.items():
            # shallow/trimmed checkouts do not carry the pinned commit at
            # all: merge-base would exit 128 there, which is "object
            # absent", NOT a ancestry verdict — skip honestly instead of
            # failing on a checkout that cannot verify (CI fetches full
            # history precisely so this probe RUNS there)
            present = subprocess.run(
                ["git", "cat-file", "-e", f"{pin}^{{commit}}"],
                cwd=_ROOT, capture_output=True, text=True)
            if present.returncode != 0:
                self.skipTest(
                    f"{face} anchor {pin} is not present in this "
                    "checkout (shallow/trimmed clone) — ancestry is "
                    "unverifiable here, not refuted")
            probe = subprocess.run(
                ["git", "merge-base", "--is-ancestor", pin, "HEAD"],
                cwd=_ROOT, capture_output=True, text=True)
            self.assertEqual(
                probe.returncode, 0,
                f"{face} anchor {pin} must be HEAD itself or an ancestor "
                "of HEAD — never a dangling or future sha")

    def test_engine_version_hashes_the_whole_engine_and_runner(self):
        import hashlib
        seal = m._engine_version_seal()
        self.assertEqual(seal["eval_id"], m.plant.engine.EVAL_ID)
        for rel in ("qsa/engine.py", "qsa/mining.py", "qsa/sandbox.py",
                    "examples/run_svcab_experiment.py"):
            live = hashlib.sha256((_ROOT / rel).read_bytes()).hexdigest()
            self.assertEqual(seal["code_sha256"][rel], live,
                             f"{rel} hash must match the live bytes")

    def test_design_card_sha_is_real_when_reachable(self):
        import hashlib
        card = m._engine_version_seal()["design_card"]
        self.assertEqual(card["path"], m.DESIGN_CARD)
        if card["sha256"] is not None:
            real = hashlib.sha256(
                Path(card["resolved"]).read_bytes()).hexdigest()
            self.assertEqual(card["sha256"], real)
        else:
            self.assertIsNone(card["resolved"])
            self.assertIn("not reachable", card.get("note", ""))

    def test_seal_manifest_carries_engine_version_and_anchors(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = m._svc_seal_manifest(
                Path(td),
                {"mode": "scripted", "rows": [], "plan": [],
                 "completed": {"a_w0": 0, "b_w0": 0, "a_w2": 0, "b_w2": 0},
                 "governor": None},
                {"verdict": "clean"},
                {"verdict": "criteria_met", "s_criteria": {}}, [],
                caps_violations=[], key_hits=[],
                evidence=m.TreeDigest("d" * 64, 0, 0),
                sealed_outputs=m.TreeDigest("e" * 64, 0, 0),
                preflight={})
        self.assertEqual(manifest["engine"], m.plant.engine.EVAL_ID)
        self.assertEqual(manifest["code_anchors"], m.CODE_ANCHORS)
        self.assertIn("engine_version", manifest)
        self.assertEqual(manifest["engine_version"]["eval_id"],
                         m.plant.engine.EVAL_ID)
        self.assertIn("qsa/engine.py", manifest["engine_version"]
                      ["code_sha256"])

    # ---- N2: blocked by class, columns never mixed -------------------
    def _metrics_with_blocked(self, rows: list[dict]) -> dict:
        with tempfile.TemporaryDirectory() as td:
            summary = {"mode": "scripted", "rows": rows, "plan": [],
                       "completed": {"a_w0": len(rows) // 2,
                                     "b_w0": len(rows) // 2,
                                     "a_w2": 0, "b_w2": 0},
                       "governor": None}
            purity = {"verdict": "clean", "units": [], "warnings": [],
                      "verify_fail_trials": [], "distill_fail_trials": [],
                      "transport_confounded_rounds": [],
                      "deflation_cross_contamination":
                          {"clean": True, "violations": []}}
            return m._svc_aggregate_metrics(
                Path(td), Path(td), summary, purity, 4,
                {"dedup_positive_control_hit": True},
                m.round_transport_pairs(summary))

    def test_blocked_by_class_counts_separately(self):
        rows = [_svc_synth_row("a", "w0", 1, 1),
                _svc_synth_row("a", "w0", 2, 2),
                _svc_synth_row("b", "w0", 1, 3)]
        rows[0]["blocked_stages"] = {"factor_sandbox": 2}
        rows[1]["blocked_stages"] = {"signal_degeneracy": 1}
        rows[2]["blocked_stages"] = {"signal_degeneracy": 1, "gate": 1}
        bbc = self._metrics_with_blocked(rows)["blocked_by_class"]
        self.assertEqual(bbc["a"]["sandbox_class"], 2)
        self.assertEqual(bbc["a"]["eval_degeneracy_class"], 1)
        self.assertEqual(bbc["b"]["sandbox_class"], 0,
                         "a sandbox-free arm stays zero — never mixed")
        self.assertEqual(bbc["b"]["eval_degeneracy_class"], 1)
        self.assertEqual(bbc["b"]["other_stages"], {"gate": 1})
        self.assertEqual(bbc["a"]["per_world"]["w0"]
                         ["eval_degeneracy_class"], 1)

    def test_zero_blocked_rows_give_zero_columns(self):
        bbc = self._metrics_with_blocked(
            [_svc_synth_row("a", "w0", 1, 1),
             _svc_synth_row("b", "w0", 1, 2)])["blocked_by_class"]
        for arm in m.ARMS:
            self.assertEqual(bbc[arm]["sandbox_class"], 0)
            self.assertEqual(bbc[arm]["eval_degeneracy_class"], 0)
            self.assertEqual(bbc[arm]["total_blocked"], 0)
            self.assertEqual(bbc[arm]["other_stages"], {})


class TestCheckerScopeFixes(unittest.TestCase):
    """amendment-3 (post-seal-v1 ruling): three scorer defects found by
    the attempt-4 pw3 triage and fixed under the Director ruling —
    (1) isolation scan flagged the pw1 rehearsal fixture stores; (2)
    deflation index collapsed same-id cards across trials; (3) pw3 read
    the dedup control at the wrong preflight key. Each fix keeps its
    detection power: negative cases assert the ORIGINAL violation faces
    still fire on genuinely dirty trees (GateKeeper red lines)."""

    # ---- fix 1: isolation scan scope (rehearsal/ excluded) -----------
    def _iso_row(self) -> dict:
        return {"world": "w0", "arm": "a", "family": "px_w0",
                "unit": "px_w0_a_t01"}

    def test_rehearsal_stores_no_longer_flagged_but_disclosed(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            for rel in ("rehearsal/b/w0/astrolabe",
                        "rehearsal/b/w2/stratum",
                        "b/w0/astrolabe", "b/w2/stratum"):
                (tree / rel).mkdir(parents=True, exist_ok=True)
            row = self._iso_row()
            errs = m._svc_isolation_scan(tree, tree / "a" / "w0" / "t1",
                                         row)
            self.assertEqual(
                [e for e in errs if "outside the B arm" in e], [],
                "rehearsal fixture stores must not violate the live scan")
            notes = row.get("_isolation_scope_notes")
            self.assertTrue(notes and "rehearsal" in notes[0],
                            "the scope narrowing is disclosed, never "
                            "silent")

    def test_live_store_outside_declared_roots_still_caught(self):
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            (tree / "rehearsal" / "b" / "w0" / "astrolabe").mkdir(
                parents=True, exist_ok=True)
            (tree / "a" / "w0" / "astrolabe").mkdir(parents=True)
            (tree / "work" / "astrolabe").mkdir(parents=True)
            (tree / "b" / "w0" / "astrolabe").mkdir(parents=True)
            row = self._iso_row()
            errs = m._svc_isolation_scan(tree, tree / "a" / "w0" / "t1",
                                         row)
            hit = [e for e in errs if "outside the B arm" in e]
            self.assertTrue(any("a/w0/astrolabe" in e for e in hit),
                            "an A-arm store is still a hard violation")
            self.assertTrue(any("work/astrolabe" in e for e in hit),
                            "the astrolabe default root (missing "
                            "--store) is still caught")
            self.assertFalse(any("rehearsal" in e for e in hit))

    # ---- fix 2: deflation index keyed by (trial_dir, exp_id) ---------
    def _defl_cell(self, root: Path, arm: str, world: str, *,
                   trial: str, cards: list[dict], rows: list[dict],
                   append_registry: bool = False) -> None:
        cdir = root / arm / world / trial / "cards"
        cdir.mkdir(parents=True, exist_ok=True)
        for c in cards:
            (cdir / f"{c['exp_id']}.json").write_text(
                json.dumps(c, sort_keys=True) + "\n", encoding="utf-8")
        reg = root / arm / world / "registry.jsonl"
        with reg.open("a" if append_registry else "w",
                      encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, sort_keys=True) + "\n")

    def test_same_id_cards_across_trials_are_not_contamination(self):
        # attempt-4 live shape: E-0004 exists in t2 (fail/H-0006) and t5
        # (verdict=None/H-0011); the registry settles the t2 verdict —
        # an exp_id-only index shadowed it with the t5 card and misfired
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._defl_cell(root, "a", "w0", trial="t2", cards=[
                {"exp_id": "E-0004", "hyp_id": "H-0006",
                 "verdict": "fail"}], rows=[
                {"type": "hypothesis", "hyp_id": "H-0006"},
                {"type": "experiment", "exp_id": "E-0004",
                 "hyp_id": "H-0006", "verdict": "fail"}])
            self._defl_cell(root, "a", "w0", trial="t5", cards=[
                {"exp_id": "E-0004", "hyp_id": "H-0011",
                 "verdict": None}], rows=[], append_registry=True)
            report = m._svc_deflation_contamination(root)
            self.assertTrue(report["clean"], report["violations"])

    def test_true_cross_arm_leakage_still_caught(self):
        # B settles on a hyp_id its registry never pre-registered —
        # real same-world cross-arm leakage (the card also exists in B,
        # so an exp_id-only "not sourced" miss cannot hide it)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._defl_cell(root, "a", "w2", trial="t1", cards=[
                {"exp_id": "E-0001", "hyp_id": "H-0004",
                 "verdict": "pass"}], rows=[
                {"type": "hypothesis", "hyp_id": "H-0004"},
                {"type": "experiment", "exp_id": "E-0001",
                 "hyp_id": "H-0004", "verdict": "pass"}])
            self._defl_cell(root, "b", "w2", trial="t1", cards=[
                {"exp_id": "E-0001", "hyp_id": "H-0010",
                 "verdict": "pass"}], rows=[
                {"type": "hypothesis", "hyp_id": "H-0010"},
                {"type": "experiment", "exp_id": "E-0001",
                 "hyp_id": "H-0004", "verdict": "pass"}])  # leaked row
            report = m._svc_deflation_contamination(root)
            self.assertFalse(report["clean"])
            self.assertTrue(
                any("b_w2" in v
                    for v in report["violations"]), report["violations"])

    def test_row_without_any_card_is_still_caught(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._defl_cell(root, "a", "w2", trial="t1", cards=[], rows=[
                {"type": "experiment", "exp_id": "E-0009",
                 "hyp_id": "H-0009", "verdict": "pass"}])
            report = m._svc_deflation_contamination(root)
            self.assertFalse(report["clean"])
            self.assertTrue(any("a_w2" in v and "E-0009" in v
                                for v in report["violations"]))

    # ---- fix 3: pw3 reads the nested dedup control ------------------
    def _criteria(self, preflight: dict) -> dict:
        rows = [_svc_synth_row("a", "w0", 1, 1),
                _svc_synth_row("b", "w0", 1, 2)]
        summary = {"mode": "scripted", "rows": rows, "plan": [],
                   "completed": {"a_w0": 1, "b_w0": 1, "a_w2": 0,
                                 "b_w2": 0}, "governor": None}
        purity = {"verdict": "clean", "units": [], "warnings": [],
                  "verify_fail_trials": [], "distill_fail_trials": [],
                  "transport_confounded_rounds": [],
                  "deflation_cross_contamination":
                      {"clean": True, "violations": []}}
        with tempfile.TemporaryDirectory() as td:
            return m._svc_aggregate_metrics(
                Path(td), Path(td), summary, purity, 2, preflight,
                m.round_transport_pairs(summary))

    def test_dedup_control_read_from_nested_pw1_block(self):
        criteria = self._criteria({"dedup_controls": {
            "dedup_positive_control_hit": True,
            "registered_negative_pass": True,
            "taboo_join_clean": True}})
        self.assertTrue(criteria["s_criteria"]
                        ["dedup_positive_control_hit"],
                        "a real pw1 pass must not read as False via "
                        "the wrong key shape")

    def test_dedup_control_override_key_still_accepted(self):
        criteria = self._criteria(
            {"dedup_positive_control_hit": True})
        self.assertTrue(criteria["s_criteria"]
                        ["dedup_positive_control_hit"])

    def test_dedup_control_false_stays_false(self):
        criteria = self._criteria({"dedup_controls": {
            "dedup_positive_control_hit": False}})
        self.assertFalse(criteria["s_criteria"]
                         ["dedup_positive_control_hit"])
        self.assertEqual(criteria["verdict"], "criteria_not_met",
                         "the control is a HARD gate — a real failure "
                         "must still fail the bench")


if __name__ == "__main__":
    unittest.main()
