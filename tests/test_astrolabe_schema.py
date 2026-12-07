"""Schema gates: five types, the caliber four-piece, normalization and
the dead distillation mapping.

Negative-control mapping (each refusal is a gate a mutation must hit):

* caliber stripping  (numeric fields without the four-piece) is refused
  in BOTH entry paths — the ingest mapping derives it, manual add must
  pass it explicitly;
* normalization-before-comparison: digests accept case/whitespace
  variants and compare equal after normalization; path spellings
  collapse to one key.

Fixtures are static files; key digests are pinned as literals so an
accidental fixture edit fails loudly here instead of drifting silently.
"""
import json
import unittest
from pathlib import Path

from astrolabe.schema import (ASSET_TYPES, CALIBER_KEYS, EDGE_TYPES,
                              SchemaError, canonical_json, distill_card,
                              distill_order_row, has_numbers,
                              normalize_id, normalize_sha256,
                              normalize_slug, normalize_source_path,
                              validate_asset_payload, validate_caliber,
                              validate_edge, validate_fields)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "services"

# pinned fixture digests (byte-stable by policy: fixtures are static)
SHA_H3001 = "82029b650693d623821678fc585d4dbe397fdf3bbef201a04f5c369c1fcc4a06"
SHA_ORDERS_ALPHA = ("d7f9341035abbfa49f4e9a5f8c68f79e9c6b7100145a30c7411"
                    "45ad70400357c")


def load(relpath: str) -> dict:
    return json.loads((FIXTURES / relpath).read_text(encoding="utf-8"))


class TestVocabulary(unittest.TestCase):
    def test_five_types_are_frozen(self):
        self.assertEqual(
            ASSET_TYPES, ("conclusion", "hypothesis", "constraint",
                          "taboo", "goal"))

    def test_caliber_four_piece_is_frozen(self):
        self.assertEqual(
            CALIBER_KEYS, ("as_of", "unit", "precision_tier", "sample_window"))

    def test_lineage_edge_types_are_frozen(self):
        self.assertEqual(EDGE_TYPES, ("supersedes", "contradicts"))


class TestCaliberGate(unittest.TestCase):
    def test_numeric_fields_without_caliber_refused(self):
        payload = {"id": "X-1", "type": "conclusion",
                   "fields": {"score": 0.42}, "caliber": None,
                   "evidence_level": "asserted"}
        with self.assertRaises(SchemaError) as ctx:
            validate_asset_payload(payload)
        self.assertIn("caliber", str(ctx.exception))
        self.assertIn("fix:", str(ctx.exception))

    def test_incomplete_caliber_refused_field_by_field(self):
        with self.assertRaises(SchemaError) as ctx:
            validate_caliber({"as_of": "2024-05-06", "unit": "metric"},
                             required=True)
        self.assertIn("precision_tier", str(ctx.exception))
        self.assertIn("sample_window", str(ctx.exception))

    def test_extra_caliber_keys_refused(self):
        with self.assertRaises(SchemaError) as ctx:
            validate_caliber({"as_of": "d", "unit": "u",
                              "precision_tier": "p", "sample_window": "w",
                              "confidence": 0.9}, required=True)
        self.assertIn("confidence", str(ctx.exception))

    def test_caliber_without_numbers_refused(self):
        with self.assertRaises(SchemaError) as ctx:
            validate_asset_payload({"id": "X-1", "type": "hypothesis",
                                    "fields": {"mechanism": "text"},
                                    "caliber": {"as_of": "d", "unit": "u",
                                                "precision_tier": "p",
                                                "sample_window": "w"},
                                    "evidence_level": "asserted"})
        self.assertIn("no numeric field", str(ctx.exception))

    def test_nested_caliber_bool_not_a_number(self):
        self.assertFalse(has_numbers({"flag": True, "text": "1"}))
        self.assertTrue(has_numbers({"nested": {"v": 0}}))
        self.assertTrue(has_numbers([None, 3]))

    def test_deep_fields_refused_graph_stores_scalars(self):
        with self.assertRaises(SchemaError):
            validate_fields({"ok": {"flat": 1}, "deep": {"a": {"b": 2}}})


class TestNormalization(unittest.TestCase):
    def test_digest_case_and_whitespace_normalized_before_compare(self):
        upper = SHA_H3001.upper()
        padded = "  %s  " % SHA_H3001
        self.assertEqual(normalize_sha256(upper), SHA_H3001)
        self.assertEqual(normalize_sha256(padded), SHA_H3001)
        self.assertEqual(normalize_sha256(upper), normalize_sha256(padded))

    def test_bad_digest_refused_with_the_raw_value(self):
        with self.assertRaises(SchemaError) as ctx:
            normalize_sha256("zzzz")
        self.assertIn("zzzz", str(ctx.exception))
        self.assertIn("fix:", str(ctx.exception))

    def test_path_spellings_collapse_to_one_key(self):
        self.assertEqual(normalize_source_path("./cards/x.json"),
                         normalize_source_path("cards//x.json"))
        self.assertEqual(normalize_source_path("./cards/./x.json"),
                         "cards/x.json")

    def test_relative_paths_stay_relative(self):
        norm = normalize_source_path("work/cards/x.json")
        self.assertFalse(norm.startswith("/"))
        self.assertEqual(norm, "work/cards/x.json")

    def test_id_and_slug_discipline(self):
        self.assertEqual(normalize_id(" H-3001 "), "H-3001")
        with self.assertRaises(SchemaError):
            normalize_id("bad id!")
        self.assertEqual(normalize_slug("alpha", what="team"), "alpha")
        with self.assertRaises(SchemaError):
            normalize_slug("Alpha", what="team")


class TestDistillationMapping(unittest.TestCase):
    def test_hypothesis_card_maps_to_hypothesis_asset(self):
        payload, edges = distill_card(load("cards-alpha/H-3001.json"))
        self.assertEqual(payload["id"], "H-3001")
        self.assertEqual(payload["type"], "hypothesis")
        self.assertIsNone(payload["caliber"])  # text-only: no numbers
        self.assertNotIn("admission", payload["fields"])  # gate math stays out
        self.assertEqual(edges, [])

    def test_pass_card_maps_to_conclusion_with_full_caliber(self):
        payload, edges = distill_card(load("cards-alpha/E-3001.json"))
        self.assertEqual(payload["id"], "E-3001")
        self.assertEqual(payload["type"], "conclusion")
        self.assertEqual(payload["caliber"], {
            "as_of": "2024-05-06", "unit": "metric",
            "precision_tier": "verbatim",
            "sample_window": "20240102:20240506"})
        self.assertEqual(payload["fields"]["settled_snapshot"],
                         "3f0a91be1e10a2f5c04db26ba3f22e28a2c4f9ff7762ab9c"
                         "62a291d0a6ef5b10")
        self.assertEqual(edges, [])

    def test_fail_card_maps_to_taboo_with_contradicts_edge(self):
        payload, edges = distill_card(load("cards-alpha/E-3002.json"))
        self.assertEqual(payload["type"], "taboo")
        self.assertEqual(edges, [{"src": "E-3002", "dst": "H-3001",
                                  "type": "contradicts"}])

    def test_inconclusive_card_skipped_not_guessed(self):
        card = load("cards-alpha/E-3001.json")
        card["verdict"] = "inconclusive"
        self.assertIsNone(distill_card(card))

    def test_null_verdict_card_skipped_zero_knowledge(self):
        """Gap-fix S-01 (2026-12-07, aligned with the runner's
        v1.3-amendment-1): verdict null means no settlement conclusion
        exists — zero knowledge, no claim, so the mapping SKIPS the
        card instead of refusing it. A directory glob may carry such
        cards next to real ones; refusing the whole batch over a card
        that claims nothing was the distill_fail mis-accounting."""
        card = load("cards-alpha/E-3001.json")
        card["verdict"] = None
        self.assertIsNone(distill_card(card))

    def test_absent_verdict_card_skipped_zero_knowledge(self):
        """Same zero-knowledge shape when the key is missing entirely:
        an unwritten conclusion is still not a knowledge claim."""
        card = load("cards-alpha/E-3001.json")
        del card["verdict"]
        self.assertIsNone(distill_card(card))

    def test_zero_knowledge_skip_relaxes_nothing_else(self):
        """The skip is a NARROW carve-out: only the no-claim shape
        (verdict null) skips. The moment a verdict IS claimed, the full
        contract applies — a metrics-less pass card and an
        out-of-vocabulary verdict stay loud refusals."""
        base = load("cards-alpha/E-3001.json")
        claimed = dict(base, verdict="pass", metrics={})
        with self.assertRaises(SchemaError) as ctx:
            distill_card(claimed)
        self.assertIn("metrics", str(ctx.exception))
        with self.assertRaises(SchemaError) as ctx:
            distill_card(dict(base, verdict="maybe"))
        self.assertIn("verdict", str(ctx.exception))

    def test_bad_verdict_refused_loudly(self):
        card = load("cards-alpha/E-3001.json")
        card["verdict"] = "maybe"
        with self.assertRaises(SchemaError) as ctx:
            distill_card(card)
        self.assertIn("verdict", str(ctx.exception))

    def test_order_create_row_maps_constraint_and_goal(self):
        lines = (FIXTURES / "orders-alpha" / "orders.jsonl") \
            .read_text(encoding="utf-8").splitlines()
        create = json.loads(lines[0])
        distilled = distill_order_row(create)
        self.assertEqual(len(distilled), 2)
        constraint, goal = distilled[0][0], distilled[1][0]
        self.assertEqual(constraint["id"], "ORD-4001:settle")
        self.assertEqual(constraint["type"], "constraint")
        self.assertIn("pre-declared", constraint["fields"]["condition"])
        self.assertEqual(goal["id"], "ORD-4001:goal")
        self.assertEqual(goal["type"], "goal")

    def test_transition_row_skipped(self):
        lines = (FIXTURES / "orders-alpha" / "orders.jsonl") \
            .read_text(encoding="utf-8").splitlines()
        self.assertEqual(distill_order_row(json.loads(lines[1])), [])

    def test_mapping_digests_pinned(self):
        import hashlib
        self.assertEqual(hashlib.sha256(
            (FIXTURES / "cards-alpha" / "H-3001.json")
            .read_bytes()).hexdigest(), SHA_H3001)
        self.assertEqual(hashlib.sha256(
            (FIXTURES / "orders-alpha" / "orders.jsonl")
            .read_bytes()).hexdigest(), SHA_ORDERS_ALPHA)


class TestEdgesAndCanonicalBytes(unittest.TestCase):
    def test_self_loop_edge_refused(self):
        with self.assertRaises(SchemaError):
            validate_edge({"src": "A", "dst": "A", "type": "supersedes"})

    def test_unknown_edge_type_refused(self):
        with self.assertRaises(SchemaError):
            validate_edge({"src": "A", "dst": "B", "type": "answers"})

    def test_canonical_json_is_key_order_insensitive(self):
        a = canonical_json({"a": 1, "b": 2})
        b = canonical_json({"b": 2, "a": 1})
        self.assertEqual(a, b)
        self.assertNotIn(b" ", a)


if __name__ == "__main__":
    unittest.main()
