"""Fingerprint side-channel ingestion — read-only extraction (v0.1).

Ingest walks an explicit source-glob set (default: the measured
work-tree layout), distills the structured JSON layer through the dead
mapping in ``schema``, and appends one ``asset_registered`` event per
new asset. The source tree is NEVER written: every file is fingerprinted
(mtime + sha256) before and after its read, a non-zero delta refuses the
whole ingest and self-incriminates, and the mtime is discarded — the
persistent face stores only the content fingerprint (path + sha256),
never a wall-clock value.

Idempotency is the fingerprint index: a source whose normalized path
and digest are already pinned yields zero events, so a second ingest
over the same tree is a no-op (and a source whose digest CHANGED is
refused outright — corrections flow through the lifecycle edges, not
through silent re-extraction).
"""
from __future__ import annotations

import glob as globmod
import json
from pathlib import Path
from typing import Any

from .schema import (distill_card, distill_order_row,
                     normalize_sha256, normalize_source_path, sha256_file)
from .state import replay

# measured work-tree layout (structured layer only — free text layers
# are explicitly out of v0.1 scope)
DEFAULT_SOURCE_GLOBS = ("work/cards/*.json",
                        "work/*/orders.jsonl",
                        "work/*/blackboard.jsonl",
                        "work/*/gate.json")


class IngestError(Exception):
    """Every ingestion refusal. Message is two-element: what is wrong
    plus how to fix it."""


def collect_sources(patterns: list[str]) -> list[str]:
    """Resolve the globs into a sorted, de-duplicated list of files,
    keyed by normalized path (spelling variants collapse to one file)."""
    if not patterns:
        patterns = list(DEFAULT_SOURCE_GLOBS)
    found: dict[str, str] = {}
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            raise IngestError(
                f"invalid --source-glob {pattern!r} — fix: pass a glob "
                "pattern like 'work/cards/*.json'")
        matches = [m for m in globmod.glob(pattern) if Path(m).is_file()]
        if not matches and "*" not in pattern and "?" not in pattern:
            # an explicit (non-glob) path that does not exist is a
            # caller mistake, not an empty match
            raise IngestError(
                f"source '{pattern}' does not exist — fix: pass an "
                "existing file or a glob pattern")
        for match in matches:
            found[normalize_source_path(match)] = match
    if not found:
        raise IngestError(
            "no source files matched any of: "
            f"{', '.join(patterns)} — fix: pass --source-glob with the "
            "structured-layer globs, or run from the work-tree root the "
            "default layout expects")
    return sorted(found)


def _fingerprint(path: str) -> tuple[int, str]:
    stat = Path(path).stat()
    return stat.st_mtime_ns, normalize_sha256(sha256_file(path),
                                              what=f"digest of {path}")


def _read_only_proof(path: str, before: tuple[int, str],
                     after: tuple[int, str]) -> None:
    """The read-only proof: identical fingerprint before/after the read.
    The mtime comparison is temporary and in-memory only — it is never
    persisted (a wall-clock value must not enter the durable face)."""
    if before != after:
        raise IngestError(
            f"source '{path}' changed while it was being read "
            f"(mtime/digest moved) — ingest reads the source tree "
            "strictly read-only and refuses on any observed mutation; "
            "fix: stop whatever is writing the source tree, then "
            "re-run the ingest")


def extract(path: str) -> tuple[list[tuple[dict, list[dict]]], int]:
    """Distill one source file -> [(payload, edges)], skipped count.
    Structured layer only; anything the mapping does not recognize is
    counted as skipped, never guessed."""
    suffix = Path(path).suffix.lower()
    payloads: list[tuple[dict, list[dict]]] = []
    skipped = 0
    text = Path(path).read_text(encoding="utf-8")
    if suffix == ".jsonl":
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise IngestError(
                    f"{path} line {lineno} is not valid JSON ({exc}) — "
                    "fix: repair the source file") from exc
            distilled = distill_order_row(row)
            if distilled:
                payloads.extend(distilled)
            else:
                skipped += 1
        return payloads, skipped
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise IngestError(
            f"{path} is not valid JSON ({exc}) — fix: repair the source "
            "file") from exc
    distilled = distill_card(obj)
    if distilled is None:
        return [], 1
    payloads.append(distilled)
    return payloads, skipped


def plan(events: list[dict], team: str,
         sources: list[str]) -> dict[str, Any]:
    """Build the ingest plan against the current stream: which sources
    are new, which are unchanged, which changed underneath us."""
    graph = replay(events)
    keyspace = graph["teams"].get(team, {"assets": {}})
    pinned: dict[str, str] = {}
    for event in events:
        if event.get("type") != "asset_registered":
            continue
        origin = (event.get("asset") or {}).get("origin")
        if origin:
            if pinned.setdefault(origin["path"],
                                 origin["sha256"]) != origin["sha256"]:
                raise IngestError(
                    f"source '{origin['path']}' is pinned with two "
                    "different digests in the event stream — fix: "
                    "restore the original stream")
    new_sources: list[str] = []
    unchanged = 0
    for path in sources:
        digest = normalize_sha256(sha256_file(path), what=f"digest of {path}")
        known = pinned.get(path)
        if known is None:
            new_sources.append(path)
        elif known == digest:
            unchanged += 1
        else:
            raise IngestError(
                f"source '{path}' changed since it was ingested (pinned "
                f"{known}, now {digest}) — a registration is never "
                "re-extracted from moved goalposts; fix: correct the "
                "graph through the lifecycle edges (refute/supersede) or "
                "ingest the changed content under a fresh source")
    return {"keyspace": keyspace, "pinned": pinned,
            "new_sources": new_sources, "unchanged": unchanged}


def ingest(store, team: str, actor: str,
           patterns: list[str]) -> dict[str, Any]:
    """Run one ingest: plan -> distill -> validate -> append. All-or-
    nothing: a refusal anywhere leaves the stream untouched."""
    sources = collect_sources(patterns)
    read_proofs = {p: _fingerprint(p) for p in sources}
    events = store.load_events()
    plan_data = plan(events, team, sources)

    payloads: list[tuple[dict, list[dict]]] = []
    skipped = 0
    for path in plan_data["new_sources"]:
        file_payloads, file_skipped = extract(path)
        payloads.extend(file_payloads)
        skipped += file_skipped
        digest = normalize_sha256(sha256_file(path), what=f"digest of {path}")
        for payload, edges in file_payloads:
            payload["origin"] = {"path": path, "sha256": digest}
            payload["evidence_level"] = "machine_pinned"

    # id collisions: inside this batch, and against the team keyspace
    known_ids = set(plan_data["keyspace"]["assets"])
    seen: dict[str, str] = {}
    for payload, _edges in payloads:
        asset_id = payload["id"]
        previous = seen.get(asset_id)
        if previous is not None:
            raise IngestError(
                f"asset id '{asset_id}' would be registered twice by "
                f"this ingest (from {previous} and "
                f"{payload['origin']['path']}) — ids are unique per "
                "team; fix: deduplicate the sources or rename the asset")
        seen[asset_id] = payload["origin"]["path"]
        if asset_id in known_ids:
            current = plan_data["keyspace"]["assets"][asset_id]
            raise IngestError(
                f"asset id '{asset_id}' already exists in team '{team}' "
                f"(type {current['type']!r}, state {current['state']!r}, "
                f"registered from source "
                f"{current.get('origin', {}).get('path')!r}) — ingest "
                "never overwrites; fix: correct the graph through "
                "refute/supersede, or register under a fresh id")
        known_ids.add(asset_id)

    # read-only proof closes the window over the whole batch
    for path in sources:
        _read_only_proof(path, read_proofs[path], _fingerprint(path))

    seq_base = len(events)
    new_events = []
    for offset, (payload, edges) in enumerate(payloads, start=1):
        new_events.append({"seq": seq_base + offset,
                           "type": "asset_registered", "team": team,
                           "actor": actor, "asset": payload,
                           "edges": edges})
    if new_events:
        store.append(new_events)
    return {"team": team,
            "sources_scanned": len(sources),
            "sources_new": len(plan_data["new_sources"]),
            "sources_unchanged": plan_data["unchanged"],
            "assets_registered": len(payloads),
            "edges_registered": sum(len(e) for _p, e in payloads),
            "skipped_entries": skipped,
            "events_appended": len(new_events),
            "seq_range": [seq_base + 1, seq_base + len(new_events)]
            if new_events else None}
