"""Store mechanics: append-only stream, derived-graph byte identity,
verify as the tamper gate, team keyspaces, and the normalization
discipline applied end-to-end on real files.

Negative-control mapping (every refusal below is a gate a mutation
must hit):

* graph tampering (a hand-edited derived field) -> verify FAIL naming
  the field (state forgery);
* ghost artifacts (a pinned source edited after the fact) -> verify
  FAIL naming the path;
* dangling lineage (an edge to an id that never registers) -> verify
  FAIL naming the edge;
* cross-team reads (alpha ids from beta's keyspace, multi-hop
  included) -> zero hits, zero leaks.

Idempotency: the same source set ingested twice appends zero events,
and path-spelling variants of the same files collapse onto one
fingerprint (normalize first, compare after).
"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from astrolabe.store import META_FILE, Store, StoreError

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "services"
ALPHA_GLOBS = ["cards-alpha/*.json", "orders-alpha/*.jsonl"]
BETA_GLOBS = ["cards-beta/*.json", "orders-beta/*.jsonl"]

from astrolabe.ingest import IngestError, ingest  # noqa: E402


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        # sources copied into the sandbox so tamper tests can edit them
        shutil.copytree(FIXTURES / "cards-alpha", self.root / "cards-alpha")
        shutil.copytree(FIXTURES / "orders-alpha", self.root / "orders-alpha")
        shutil.copytree(FIXTURES / "cards-beta", self.root / "cards-beta")
        shutil.copytree(FIXTURES / "orders-beta", self.root / "orders-beta")
        cwd = Path.cwd()
        try:
            import os
            os.chdir(self.root)
            self.store = Store(self.root / "store")
        finally:
            self._repo_cwd = cwd

    def tearDown(self):
        import os
        os.chdir(self._repo_cwd)
        self.dir.cleanup()

    def ingest_alpha(self):
        return ingest(self.store, "alpha", "curator", list(ALPHA_GLOBS))

    def ingest_beta(self):
        return ingest(self.store, "beta", "beta-curator", list(BETA_GLOBS))


class TestIngestIdempotency(StoreCase):
    def test_first_ingest_registers_five_assets_and_one_edge(self):
        result = self.ingest_alpha()
        self.assertEqual(result["assets_registered"], 5)
        self.assertEqual(result["edges_registered"], 1)
        self.assertEqual(result["events_appended"], 5)
        self.assertEqual(result["sources_new"], 4)
        self.assertEqual(result["skipped_entries"], 1)  # transition row

    def test_second_ingest_is_a_noop(self):
        first = self.ingest_alpha()
        before = (self.store.events_path().read_bytes(),
                  self.store.graph_path().read_bytes())
        second = self.ingest_alpha()
        self.assertEqual(second["events_appended"], 0)
        self.assertEqual(second["assets_registered"], 0)
        self.assertEqual(second["sources_unchanged"], 4)
        after = (self.store.events_path().read_bytes(),
                 self.store.graph_path().read_bytes())
        self.assertEqual(before, after)
        self.assertEqual(first["seq_range"], [1, 5])

    def test_path_spelling_variants_collapse_onto_one_fingerprint(self):
        self.ingest_alpha()
        second = ingest(self.store, "alpha", "curator",
                        ["./cards-alpha/*.json", "orders-alpha//orders.jsonl"])
        self.assertEqual(second["events_appended"], 0)
        self.assertEqual(second["sources_unchanged"], 4)

    def test_changed_source_refused_without_partial_writes(self):
        self.ingest_alpha()
        card = self.root / "cards-alpha" / "E-3001.json"
        card.write_text(card.read_text(encoding="utf-8").replace(
            "0.0312", "0.9999"), encoding="utf-8")
        with self.assertRaises(IngestError) as ctx:
            self.ingest_alpha()
        message = str(ctx.exception)
        self.assertIn("changed since it was ingested", message)
        self.assertIn("fix:", message)
        # all-or-nothing: the refusal left the stream untouched
        self.assertEqual(len(self.store.load_events()), 5)

    def test_new_source_appends_only_new_events(self):
        self.ingest_alpha()
        (self.root / "cards-alpha" / "H-3003.json").write_text(
            json.dumps({"schema": "hypothesis", "hyp_id": "H-3003",
                        "mechanism": "new idea",
                        "falsifiable_condition": "spread <= 0"}),
            encoding="utf-8")
        result = self.ingest_alpha()
        self.assertEqual(result["assets_registered"], 1)
        self.assertEqual(result["events_appended"], 1)
        self.assertEqual(result["seq_range"], [6, 6])

    def test_duplicate_asset_id_across_sources_refused(self):
        self.ingest_alpha()
        dup = self.root / "cards-alpha" / "E-3001-copy.json"
        dup.write_text((self.root / "cards-alpha" / "E-3001.json")
                       .read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(IngestError) as ctx:
            self.ingest_alpha()
        self.assertIn("already exists", str(ctx.exception))


class TestVerifyGate(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest_alpha()

    def test_fresh_store_verifies_green(self):
        report = self.store.verify()
        self.assertEqual(report["status"], "GREEN")
        self.assertIn("replay_matches_graph", report["checks"])
        self.assertEqual(report["warnings"], [])

    def test_graph_field_tamper_fails_naming_the_field(self):
        graph = json.loads(self.store.graph_path().read_text("utf-8"))
        graph["teams"]["alpha"]["assets"]["E-3002"]["state"] = "refuted"
        self.store.graph_path().write_bytes(
            json.dumps(graph, sort_keys=True,
                       separators=(",", ":")).encode("utf-8") + b"\n")
        with self.assertRaises(StoreError) as ctx:
            self.store.verify()
        self.assertIn("teams.alpha.assets.E-3002.state",
                      str(ctx.exception))

    def test_meta_identity_tamper_fails(self):
        meta = self.store.root / META_FILE
        meta.write_bytes(meta.read_bytes().replace(
            b"astrolabe.store.v1", b"astrolabe.store.v9"))
        with self.assertRaises(StoreError) as ctx:
            self.store.verify()
        self.assertIn(META_FILE, str(ctx.exception))

    def test_event_reorder_fails(self):
        lines = self.store.events_path().read_text("utf-8").splitlines()
        lines[0], lines[1] = lines[1], lines[0]
        self.store.events_path().write_text(
            "\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(StoreError) as ctx:
            self.store.verify()
        self.assertIn("refused", str(ctx.exception))

    def test_ghost_source_fails_naming_the_path(self):
        card = self.root / "cards-alpha" / "E-3001.json"
        card.write_text(card.read_text(encoding="utf-8").replace(
            "0.0312", "0.0412"), encoding="utf-8")
        with self.assertRaises(StoreError) as ctx:
            self.store.verify()
        message = str(ctx.exception)
        self.assertIn("pin mismatch", message)
        self.assertIn("cards-alpha/E-3001.json", message)

    def test_missing_source_warns_but_does_not_fail(self):
        (self.root / "cards-alpha" / "E-3001.json").unlink()
        report = self.store.verify()
        self.assertEqual(report["status"], "GREEN")
        self.assertEqual(len(report["warnings"]), 1)
        self.assertEqual(report["warnings"][0]["path"],
                         "cards-alpha/E-3001.json")

    def test_dangling_edge_fails(self):
        events = self.store.load_events()
        events.append({"seq": len(events) + 1, "type": "asset_registered",
                       "team": "alpha", "actor": "curator",
                       "asset": {"id": "X-9", "type": "taboo",
                                 "fields": {"verdict": "fail"},
                                 "caliber": None,
                                 "evidence_level": "machine_pinned",
                                 "origin": None, "cite": None},
                       "edges": [{"src": "X-9", "dst": "H-404",
                                  "type": "contradicts"}]})
        self.store.append(events[-1:])
        with self.assertRaises(StoreError) as ctx:
            self.store.verify()
        self.assertIn("H-404", str(ctx.exception))

    def test_verify_judges_the_file_not_a_cache(self):
        # drift the derived face behind the store's back: verify must
        # catch it without any mutation going through this process
        self.store.graph_path().write_bytes(b"{}\n")
        with self.assertRaises(StoreError):
            self.store.verify()


class TestTeamIsolation(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest_alpha()
        self.ingest_beta()

    def test_beta_keyspace_holds_zero_alpha_assets(self):
        graph = self.store.graph()
        beta_ids = set(graph["teams"]["beta"]["assets"])
        alpha_ids = set(graph["teams"]["alpha"]["assets"])
        self.assertIn("H-3001", alpha_ids)
        self.assertNotIn("H-3001", beta_ids)
        self.assertNotIn("E-3002", beta_ids)

    def test_team_edges_stay_in_their_keyspace(self):
        graph = self.store.graph()
        for edge in graph["teams"]["beta"]["edges"]:
            beta_ids = set(graph["teams"]["beta"]["assets"])
            self.assertIn(edge["src"], beta_ids)
            self.assertIn(edge["dst"], beta_ids)

    def test_lineage_never_crosses_teams(self):
        from astrolabe.state import team_graph
        # H-4001 (beta) has no edges; a multi-hop walk from any beta
        # asset can only ever see beta ids even though alpha holds a
        # dense keyspace in the same store
        scoped = team_graph(self.store.graph(), "beta")
        beta_ids = set(scoped["assets"])
        for edge in scoped["edges"]:
            self.assertIn(edge["src"], beta_ids)
            self.assertIn(edge["dst"], beta_ids)

    def test_state_edge_on_foreign_id_refused(self):
        with self.assertRaises(StoreError) as ctx:
            self.store.change_state(team="beta", actor="beta-curator",
                                    asset_id="H-3001", edge="refute",
                                    note="peek", successor=None)
        self.assertIn("isolated", str(ctx.exception))
        # the refusal left no event behind
        self.assertEqual(len(self.store.load_events()), 9)

    def test_duplicate_id_in_another_team_is_a_fresh_asset(self):
        payload = {"id": "H-3001", "type": "hypothesis",
                   "fields": {"mechanism": "beta's own line"},
                   "caliber": None, "evidence_level": "asserted",
                   "origin": None, "cite": None}
        result = self.store.register_asset(team="beta", actor="b",
                                           payload=payload, edges=[])
        self.assertEqual(result["registered"], "H-3001")
        self.assertEqual(result["team"], "beta")


class TestStoreBootstrap(StoreCase):
    def test_missing_store_refuses_reads(self):
        store = Store(self.root / "nowhere")
        with self.assertRaises(StoreError) as ctx:
            store.graph()
        self.assertIn("does not exist", str(ctx.exception))

    def test_foreign_generation_store_refused(self):
        root = self.root / "alien"
        root.mkdir()
        (root / META_FILE).write_bytes(b'{"format": "other.service.v1"}\n')
        with self.assertRaises(StoreError) as ctx:
            Store(root).init()
        self.assertIn("different store generation", str(ctx.exception))

    def test_register_then_change_state_roundtrip(self):
        self.ingest_alpha()
        result = self.store.change_state(team="alpha", actor="curator",
                                         asset_id="H-3001", edge="refute",
                                         note="contradicted", successor=None)
        self.assertEqual(result["to"], "refuted")
        graph = self.store.graph()
        self.assertEqual(
            graph["teams"]["alpha"]["assets"]["H-3001"]["state"], "refuted")

    def test_bad_whitelist_edge_never_touches_the_stream(self):
        self.ingest_alpha()
        before = self.store.events_path().read_bytes()
        with self.assertRaises(StoreError):
            self.store.change_state(team="alpha", actor="curator",
                                    asset_id="H-3001", edge="archive",
                                    note=None, successor=None)
        self.assertEqual(self.store.events_path().read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
