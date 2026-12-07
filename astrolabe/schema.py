"""Asset shapes, the caliber rule, and the distillation mapping.

Five asset types — conclusion / hypothesis / constraint / taboo / goal —
are the entire graph vocabulary. Any asset whose fields carry numeric
values must also carry the caliber four-piece (``as_of`` / ``unit`` /
``precision_tier`` / ``sample_window``): a number without its caliber
may not enter the graph, in either entry path (ingest and manual add
alike). The rule is enforced here, once, for both.

The distillation mapping is DATA, written dead in this module and
asserted by the test fixtures:

    hypothesis card  (schema == "hypothesis")          -> hypothesis
    experiment card  (schema == "experiment_result",
                      verdict == "pass")               -> conclusion
    experiment card  (verdict == "fail")               -> taboo
                                                        plus a
                                                        ``contradicts``
                                                        edge to the
                                                        hypothesis asset
    experiment card  (verdict == "inconclusive")       -> skipped
    experiment card  (verdict absent or null)          -> skipped
                                                        (zero-knowledge:
                                                        no settlement
                                                        conclusion exists,
                                                        so no knowledge
                                                        claim is made)
    order row (type == "create", params.settle_if)     -> constraint
    order row (type == "create", params.metric)        -> goal
    order row (type == "transition")                   -> skipped

Anything the mapping does not recognize is counted as skipped and never
guessed into an asset — the graph only ever holds what a written rule
put there.

Normalization discipline (this module owns it for the whole package):
values read back across processes or versions — hashes, paths, ids —
are normalized FIRST and compared AFTER; no raw string comparison ever
decides acceptance. ``normalize_sha256`` is the only door through which
a digest may enter a pin or a comparison; ``normalize_source_path``
collapses spelling variants of the same relative path so an ingest
re-run recognizes its own sources.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

ASSET_TYPES = ("conclusion", "hypothesis", "constraint", "taboo", "goal")
CALIBER_KEYS = ("as_of", "unit", "precision_tier", "sample_window")
EVIDENCE_LEVELS = ("machine_pinned", "asserted")
EDGE_TYPES = ("supersedes", "contradicts")

ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$"
SLUG_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"

CARD_HYPOTHESIS = "hypothesis"
CARD_EXPERIMENT = "experiment_result"


class SchemaError(Exception):
    """Every shape/mapping refusal. Message is two-element: what is wrong
    plus how to fix it."""


# -- canonical bytes and hashes -----------------------------------------------

def canonical_json(obj: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, no whitespace, UTF-8.

    Same style as the engine's snapshot canonicalization, but an
    independent implementation (the packages never import each other).
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


# -- normalization (normalize first, compare after — no bare strings) ----------

def normalize_sha256(text: Any, *, what: str = "sha256") -> str:
    """Normalize one digest: trim surrounding whitespace, lowercase, then
    validate the 64-hex shape. Every pin and every hash comparison in the
    package goes through this door, so ``<SHA>`` and ``<sha>`` denote the
    same pin instead of fighting over letter case."""
    if not isinstance(text, str):
        raise SchemaError(
            f"{what} must be a hex string — got {type(text).__name__}; "
            "fix: pass the digest as a 64-character hex string")
    norm = text.strip().lower()
    if len(norm) != 64 or any(c not in "0123456789abcdef" for c in norm):
        raise SchemaError(
            f"{what} {text!r} is not 64 hex chars — fix: compute it with "
            "'sha256sum <file>' (or an equivalent) and pass the exact "
            "digest of the file bytes")
    return norm


def normalize_source_path(text: Any, *, what: str = "path") -> str:
    """Normalize one filesystem path lexically: collapse ``./`` and
    duplicate separators so ``cards/x.json`` and ``./cards//x.json``
    normalize to the same key. Relative paths stay relative (nothing in
    the persistent face may depend on the absolute location of a run)."""
    if not isinstance(text, str):
        raise SchemaError(
            f"{what} must be a string — got {type(text).__name__}; "
            "fix: pass the path as a string")
    norm = os.path.normpath(text.strip())
    if not norm or norm == ".":
        raise SchemaError(
            f"{what} {text!r} collapses to an empty path — fix: pass the "
            "file path as seen from the working directory")
    return norm


def normalize_id(text: Any, *, what: str = "id") -> str:
    if not isinstance(text, str):
        raise SchemaError(
            f"{what} must be a string — got {type(text).__name__}; "
            "fix: pass the identifier as a string")
    value = text.strip()
    if not re.match(ID_PATTERN, value):
        raise SchemaError(
            f"{what} {text!r} does not match {ID_PATTERN} — ids become "
            "graph keys and must stay shell/JSON safe; fix: use an id like "
            "'H-3001' or 'ORD-demo-0001:goal'")
    return value


def normalize_slug(text: Any, *, what: str) -> str:
    """Team and actor slugs: lowercase words, trimmed. Case is significant
    (keyspaces are exact) — normalization here means trimming, never
    case-folding a keyspace identity away."""
    if not isinstance(text, str):
        raise SchemaError(
            f"{what} must be a string — got {type(text).__name__}; "
            "fix: pass a lowercase slug like 'alpha'")
    value = text.strip()
    if not re.match(SLUG_PATTERN, value):
        raise SchemaError(
            f"{what} {text!r} does not match {SLUG_PATTERN} — slugs are "
            "lowercase words like 'alpha' or 'macro-desk'; fix: pass a "
            "lowercase slug")
    return value


# -- shape validation ------------------------------------------------------------

def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def has_numbers(value: Any) -> bool:
    """True when any int/float hides anywhere inside the value (bool is
    an int subclass in Python but not a number for the caliber rule)."""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, dict):
        return any(has_numbers(v) for v in value.values())
    if isinstance(value, list):
        return any(has_numbers(v) for v in value)
    return False


def validate_fields(fields: Any) -> dict:
    """Graph-facing fields: an object of scalars or one-level-deep
    dicts/lists of scalars (deeper structure belongs to the source
    artifact, which the pin already addresses by hash)."""
    if not isinstance(fields, dict):
        raise SchemaError(
            f"fields must be a JSON object — got {type(fields).__name__}; "
            "fix: pass fields as an object of scalar (or one-level) values")
    for key, value in fields.items():
        if not isinstance(key, str) or not key:
            raise SchemaError(
                f"field key {key!r} must be a non-empty string — fix: "
                "name every field")
        if _is_scalar(value):
            continue
        if isinstance(value, dict) and all(_is_scalar(v) for v in value.values()):
            continue
        if isinstance(value, list) and all(_is_scalar(v) for v in value):
            continue
        raise SchemaError(
            f"field '{key}' carries a value nested deeper than one level — "
            "the graph stores distilled scalars; fix: flatten the value or "
            "cite the source artifact by hash instead of copying it")
    return fields


def validate_caliber(caliber: Any, *, required: bool) -> dict | None:
    """The caliber four-piece. Required (and complete) whenever the asset
    carries numbers; refused outright when present but incomplete."""
    if caliber is None:
        if required:
            raise SchemaError(
                "fields carry numeric values but no caliber — a number "
                "without its caliber may not enter the graph (as-of / "
                "unit / precision tier / sample window are missing); "
                "fix: pass --caliber with all four keys")
        return None
    if not isinstance(caliber, dict):
        raise SchemaError(
            f"caliber must be a JSON object — got {type(caliber).__name__}; "
            f"fix: pass an object with the keys {', '.join(CALIBER_KEYS)}")
    missing = [k for k in CALIBER_KEYS
               if not isinstance(caliber.get(k), str) or not caliber[k].strip()]
    if missing:
        raise SchemaError(
            f"caliber is missing or empty for {', '.join(missing)} — the "
            f"four-piece needs {', '.join(CALIBER_KEYS)} as non-empty "
            "strings; fix: complete the caliber object")
    extra = sorted(set(caliber) - set(CALIBER_KEYS))
    if extra:
        raise SchemaError(
            f"caliber carries unknown key(s) {', '.join(extra)} — the "
            f"four-piece is exactly {', '.join(CALIBER_KEYS)}; fix: move "
            "extra context into fields or drop it")
    return caliber


def validate_asset_payload(payload: Any, *, where: str = "asset") -> dict:
    """Validate one asset payload as it appears inside an event (both the
    write path and the replay path call this, so a hand-edited event
    stream cannot smuggle a malformed asset past replay)."""
    if not isinstance(payload, dict):
        raise SchemaError(
            f"{where} must be a JSON object — got "
            f"{type(payload).__name__}; fix: register a proper asset")
    asset_id = normalize_id(payload.get("id"), what="asset id")
    asset_type = payload.get("type")
    if asset_type not in ASSET_TYPES:
        raise SchemaError(
            f"{where} {asset_id!r} has type {asset_type!r} — asset types "
            f"are exactly {', '.join(ASSET_TYPES)}; fix: register one of "
            "the five types (a type is immutable once registered)")
    fields = validate_fields(payload.get("fields"))
    required = has_numbers(fields)
    caliber = validate_caliber(payload.get("caliber"), required=required)
    if caliber is not None and not required:
        raise SchemaError(
            f"{where} {asset_id!r} carries a caliber but no numeric field "
            "— caliber attaches to numbers; fix: drop the empty caliber "
            "or add the numbers it describes")
    level = payload.get("evidence_level")
    if level not in EVIDENCE_LEVELS:
        raise SchemaError(
            f"{where} {asset_id!r} has evidence_level {level!r} — levels "
            f"are exactly {', '.join(EVIDENCE_LEVELS)}; fix: pinned assets "
            "declare 'machine_pinned', asserted ones 'asserted'")
    out = {"id": asset_id, "type": asset_type, "fields": fields,
           "caliber": caliber, "evidence_level": level}
    for key in ("origin", "cite"):
        ref = payload.get(key)
        if ref is None:
            out[key] = None
            continue
        if not isinstance(ref, dict):
            raise SchemaError(
                f"{where} {asset_id!r} carries a malformed {key} — a pin "
                "is an object {path, sha256}; fix: supply both fields")
        out[key] = {"path": normalize_source_path(ref.get("path"),
                                                  what=f"{key} path"),
                    "sha256": normalize_sha256(ref.get("sha256"),
                                               what=f"{key} sha256")}
    return out


def validate_edge(edge: Any, *, where: str = "edge") -> dict:
    if not isinstance(edge, dict):
        raise SchemaError(
            f"{where} must be a JSON object — got {type(edge).__name__}; "
            "fix: pass {src, dst, type}")
    etype = edge.get("type")
    if etype not in EDGE_TYPES:
        raise SchemaError(
            f"{where} has type {etype!r} — lineage edges are exactly "
            f"{', '.join(EDGE_TYPES)}; fix: use a declared edge type")
    out = {"src": normalize_id(edge.get("src"), what="edge src"),
           "dst": normalize_id(edge.get("dst"), what="edge dst"),
           "type": etype}
    if out["src"] == out["dst"]:
        raise SchemaError(
            f"{where} loops on {out['src']!r} — a self-referencing edge "
            "carries no lineage; fix: point the edge at a distinct asset")
    return out


# -- distillation mapping (dead table, fixture-asserted) --------------------------

def _caliber_from_card(card: dict) -> dict:
    """Caliber for card-distilled numbers: as-of and window come from the
    card's own structured fields; the numbers are copied verbatim from
    the structured source layer, and each metric key names its own
    quantity (declared honestly as unit 'metric')."""
    return {"as_of": str(card.get("settled_at", "")).strip(),
            "unit": "metric",
            "precision_tier": "verbatim",
            "sample_window": str(card.get("window", "")).strip()}


def distill_card(card: Any) -> tuple[dict, list[dict]] | None:
    """Map one structured card to (asset payload, edges); None = skip.

    The mapping is the dead table from the module docstring. Refusals are
    loud (SchemaError), skips are silent but counted by the caller.
    """
    if not isinstance(card, dict):
        raise SchemaError(
            "card must be a JSON object — got "
            f"{type(card).__name__}; fix: check the source file")
    schema = card.get("schema")
    if schema == CARD_HYPOTHESIS:
        card_id = normalize_id(card.get("hyp_id"), what="hyp_id")
        payload = {
            "id": card_id,
            "type": "hypothesis",
            "fields": {
                "mechanism": str(card.get("mechanism", "")).strip(),
                "falsifiable_condition":
                    str(card.get("falsifiable_condition", "")).strip(),
            },
            # text-only asset: no numbers, no caliber
            "caliber": None,
        }
        return payload, []
    if schema == CARD_EXPERIMENT:
        card_id = normalize_id(card.get("exp_id"), what="exp_id")
        hyp_id = normalize_id(card.get("hyp_id"), what="card hyp_id")
        verdict = card.get("verdict")
        if verdict is None:
            # zero-knowledge disposition (gap-fix S-01, 2026-12-07,
            # aligned with the runner's v1.3-amendment-1 landing):
            # verdict absent or null means NO settlement conclusion
            # exists, so the card makes no knowledge claim and the
            # mapping skips it (counted by the caller) — a directory
            # glob may carry such cards alongside real ones and the
            # ingest must not refuse the batch over them. Skipping is
            # NOT a pin: the file stays unpinned, so a later rewrite
            # that settles a verdict ingests fresh. This is a NARROW
            # carve-out only — every card that DOES claim a verdict is
            # still held to the full contract below (vocabulary,
            # metrics, snapshot): nothing else is relaxed.
            return None
        if verdict == "inconclusive":
            return None
        if verdict not in ("pass", "fail"):
            raise SchemaError(
                f"experiment card {card_id!r} carries verdict {verdict!r} — "
                "verdict must be pass, fail or inconclusive; fix: repair "
                "the card at its source (the graph never guesses)")
        metrics = card.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            raise SchemaError(
                f"experiment card {card_id!r} carries no metrics object — "
                "a verdict without its measured values is unverifiable "
                "memory; fix: ingest the card with its metrics block")
        snapshot = normalize_sha256(card.get("snapshot_sha256",
                                             card.get("snapshot_hash")),
                                    what=f"snapshot digest of {card_id}")
        asset_type = "conclusion" if verdict == "pass" else "taboo"
        payload = {
            "id": card_id,
            "type": asset_type,
            "fields": {
                "hypothesis": hyp_id,
                "verdict": verdict,
                "engine": str(card.get("engine", "")).strip(),
                "settled_snapshot": snapshot,
                "metrics": {str(k): v for k, v in sorted(metrics.items())},
            },
            "caliber": _caliber_from_card(card),
        }
        edges = []
        if asset_type == "taboo":
            edges.append({"src": card_id, "dst": hyp_id,
                          "type": "contradicts"})
        return payload, edges
    return None


def distill_order_row(row: Any) -> list[tuple[dict, list[dict]]]:
    """Map one order-ledger row to asset payloads. Only ``create`` rows
    carry durable knowledge (the pre-declared settlement condition and
    the evaluation objective); everything else is skipped by the caller."""
    if not isinstance(row, dict):
        raise SchemaError(
            "order row must be a JSON object — got "
            f"{type(row).__name__}; fix: check the source file")
    if row.get("type") != "create":
        return []
    order_id = normalize_id(row.get("order_id"), what="order_id")
    params = row.get("params")
    if not isinstance(params, dict):
        raise SchemaError(
            f"order {order_id!r} carries no params object — a create row "
            "without params cannot be distilled; fix: repair the row at "
            "its source")
    out: list[tuple[dict, list[dict]]] = []
    settle_if = params.get("settle_if")
    if isinstance(settle_if, str) and settle_if.strip():
        out.append(({
            "id": f"{order_id}:settle",
            "type": "constraint",
            "fields": {
                "order": order_id,
                "condition": settle_if.strip(),
                "universe": str(params.get("universe", "")).strip(),
            },
            "caliber": None,
        }, []))
    metric = params.get("metric")
    if isinstance(metric, str) and metric.strip():
        out.append(({
            "id": f"{order_id}:goal",
            "type": "goal",
            "fields": {
                "order": order_id,
                "objective": metric.strip(),
            },
            "caliber": None,
        }, []))
    return out
