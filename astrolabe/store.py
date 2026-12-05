"""The store: append-only events JSONL + derived graph JSON (v0.1).

Layout under one storage root (default ``work/astrolabe``, gitignored —
the root is this service's own and shares no file, port, or write
channel with anything else):

    meta.json     static store identity (format strings), written once
    events.jsonl  the single authority — append-only, canonical lines,
                  seq-monotonic from 1
    graph.json    derived cache — a fresh replay of the events, byte
                  compared by verify, rewritten by every mutation

Discipline:

* reads never trust the derived face — inventory / search / lineage
  replay the events directly, so the graph is rebuilt from the
  authority on every read;
* verify judges the FILES, not an in-memory cache, and raises on the
  first failure with a locating detail (byte offset AND, for graph
  drift, the JSON path of the first differing field);
* hashes and paths read back from files or arguments are normalized
  first and compared after (normalize-then-compare, never raw string
  equality) — this module routes every such comparison through the
  schema helpers;
* no wall clock, no mtime, no absolute-path dependence anywhere in the
  persistent face: the same operation sequence on any machine leaves
  byte-identical store files.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .schema import (SchemaError, canonical_json, normalize_sha256,
                     sha256_file)
from .state import StateError, replay

META_FILE = "meta.json"
EVENTS_FILE = "events.jsonl"
GRAPH_FILE = "graph.json"
STORE_FORMAT = "astrolabe.store.v1"
EVENTS_FORMAT = "astrolabe.events.v1"
DEFAULT_STORE = "work/astrolabe"

META_IDENTITY = {"format": STORE_FORMAT, "events": EVENTS_FORMAT,
                 "graph": "astrolabe.graph.v1"}


class StoreError(Exception):
    """Mechanism refusal from the store layer (exit code 2)."""


def _byte_diff(expected: bytes, actual: bytes) -> str:
    n = min(len(expected), len(actual))
    offset = next((i for i in range(n) if expected[i] != actual[i]), n)
    lo = max(0, offset - 16)
    return (f"first difference at byte {offset} "
            f"(expected {expected[lo:offset + 16]!r}, "
            f"found {actual[lo:offset + 16]!r})")


def _first_field_path(expected: Any, actual: Any,
                      prefix: str = "") -> str | None:
    """Locate the first differing JSON path between two decoded values
    (verify names the field, per the locating-refusal discipline)."""
    if type(expected) is not type(actual):
        return prefix or "<root>"
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in expected:
                return f"{path} (unexpected key)"
            if key not in actual:
                return f"{path} (missing key)"
            found = _first_field_path(expected[key], actual[key], path)
            if found:
                return found
        return None
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{prefix} (length {len(expected)} vs {len(actual)})"
        for i, (e, a) in enumerate(zip(expected, actual)):
            found = _first_field_path(e, a, f"{prefix}[{i}]")
            if found:
                return found
        return None
    return None if expected == actual else (prefix or "<root>")


class Store:
    """One astrolabe storage root holding every team's keyspaces."""

    def __init__(self, root: Path):
        self.root = Path(root)

    # -- bootstrap ------------------------------------------------------

    def exists(self) -> bool:
        return self.root.is_dir()

    def init(self) -> None:
        """Create the root and its identity file (write path only). A
        root whose meta.json disagrees with this build's formats is not
        our store and is refused rather than silently adopted."""
        self.root.mkdir(parents=True, exist_ok=True)
        meta_path = self.root / META_FILE
        if not meta_path.is_file():
            meta_path.write_bytes(canonical_json(META_IDENTITY) + b"\n")
            return
        try:
            found = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise StoreError(
                f"{META_FILE} is not valid JSON ({exc}) — the store "
                "identity is corrupt; fix: restore the file") from exc
        if found != META_IDENTITY:
            raise StoreError(
                f"{META_FILE} is {found!r} but this build speaks "
                f"{META_IDENTITY!r} — the root belongs to a different "
                "store generation; fix: point --store at this service's "
                "own root (default " + DEFAULT_STORE + ")")

    def _require_root(self, *, for_write: bool) -> None:
        if not self.root.is_dir():
            if for_write:
                self.init()
                return
            raise StoreError(
                f"store root '{self.root}' does not exist — there is "
                "nothing to read or verify there; fix: point --store at "
                f"the store you ingested into (default {DEFAULT_STORE})")

    # -- events ----------------------------------------------------------

    def events_path(self) -> Path:
        return self.root / EVENTS_FILE

    def graph_path(self) -> Path:
        return self.root / GRAPH_FILE

    def load_events(self) -> list[dict]:
        """Parse events.jsonl from the FILE (verify judges the file, not
        a cache). Empty/absent stream = empty store, not an error."""
        path = self.events_path()
        if not path.is_file():
            return []
        events: list[dict] = []
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except ValueError as exc:
                raise StoreError(
                    f"{EVENTS_FILE} line {lineno} is not valid JSON "
                    f"({exc}) — the event stream is corrupt; fix: restore "
                    "the original file") from exc
        return events

    def append(self, new_events: list[dict]) -> None:
        """Append events (canonical lines) and rewrite the derived graph.
        Callers must have validated everything first: append-only means
        nothing is ever taken back."""
        if not new_events:
            return
        self._require_root(for_write=True)
        with self.events_path().open("a", encoding="utf-8") as fh:
            for event in new_events:
                fh.write(canonical_json(event).decode("utf-8") + "\n")
        self.write_graph()

    def write_graph(self) -> None:
        self.graph_path().write_bytes(
            canonical_json(replay(self.load_events())) + b"\n")

    # -- read faces (always replayed, never the cached file) -------------

    def graph(self) -> dict:
        self._require_root(for_write=False)
        return replay(self.load_events())

    def sources_index(self) -> dict[str, str]:
        """Normalized source-path -> sha256 for every origin pin in the
        stream (the ingest idempotency key)."""
        index: dict[str, str] = {}
        for event in self.load_events():
            if event.get("type") != "asset_registered":
                continue
            origin = (event.get("asset") or {}).get("origin")
            if not origin:
                continue
            path, sha = origin["path"], origin["sha256"]
            if index.setdefault(path, sha) != sha:
                raise StoreError(
                    f"source '{path}' is pinned with two different "
                    "digests in the event stream — the stream is "
                    "corrupt; fix: restore the original file")
        return index

    # -- mutations used by the CLI verbs ------------------------------------

    def register_asset(self, *, team: str, actor: str, payload: dict,
                       edges: list[dict]) -> dict:
        try:
            events = self.load_events()
            keyspace = replay(events)["teams"].get(team, {"assets": {}})
        except (StateError, SchemaError) as exc:
            raise StoreError(str(exc)) from None
        asset_id = payload["id"]
        if asset_id in keyspace["assets"]:
            current = keyspace["assets"][asset_id]
            raise StoreError(
                f"asset id '{asset_id}' already exists in team '{team}' "
                f"(type {current['type']!r}, state {current['state']!r}) — "
                "ids are unique per team and a registration never "
                "overwrites; fix: use a fresh id, or correct the existing "
                "asset through refute/supersede")
        seq = len(events) + 1
        event = {"seq": seq, "type": "asset_registered", "team": team,
                 "actor": actor, "asset": payload, "edges": edges}
        self._append_validated(events, event)
        return {"registered": asset_id, "type": payload["type"],
                "team": team, "seq": seq,
                "evidence_level": payload["evidence_level"]}

    def change_state(self, *, team: str, actor: str, asset_id: str,
                     edge: str, note: str | None,
                     successor: str | None) -> dict:
        try:
            from .state import check_transition, require_asset
            events = self.load_events()
            keyspace = replay(events)["teams"].get(
                team, {"assets": {}, "edges": []})
            asset = require_asset(keyspace, team, asset_id)
        except (StateError, SchemaError) as exc:
            raise StoreError(str(exc)) from None
        current = asset["state"]
        target = check_transition(edge, current)
        seq = len(events) + 1
        event: dict[str, Any] = {
            "seq": seq, "type": "state_changed", "team": team,
            "actor": actor, "id": asset_id, "edge": edge,
            "from": current, "to": target,
            "note": (note or "").strip() or None,
            "successor": successor,
        }
        # dry-run first: the event must survive replay BEFORE it touches
        # the stream (append-only forbids a torn append)
        self._append_validated(events, event)
        return {"id": asset_id, "edge": edge, "team": team, "seq": seq,
                "from": current, "to": target}

    def _append_validated(self, events: list[dict], event: dict) -> None:
        """Replay the stream WITH the new event before appending — a
        whitelist/schema violation must refuse the write, never poison
        the stream."""
        try:
            replay(events + [event])
        except (StateError, SchemaError) as exc:
            raise StoreError(str(exc)) from None
        self.append([event])

    # -- verify -----------------------------------------------------------

    def verify(self) -> dict:
        """Full-store self-check; raises StoreError with a locating
        detail on the first failure, returns the passed check names and
        the unchecked-pin warnings otherwise."""
        self._require_root(for_write=False)
        self._check_meta()
        events = self.load_events()
        self._check_stream(events)
        self._check_graph_matches_replay(events)
        graph = replay(events)
        self._check_calibers(graph)
        self._check_edge_references(graph)
        warnings = self._check_pins(graph)
        return {"status": "GREEN",
                "checks": ["meta_identity", "event_stream",
                           "replay_matches_graph", "caliber_integrity",
                           "edge_references", "source_pins"],
                "warnings": warnings}

    def _check_meta(self) -> None:
        meta_path = self.root / META_FILE
        if not meta_path.is_file():
            raise StoreError(
                f"{META_FILE} is missing — a store without its identity "
                "file is not verifiable; fix: restore the file or point "
                f"--store at the right root (default {DEFAULT_STORE})")
        try:
            found = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise StoreError(
                f"{META_FILE} is not valid JSON ({exc}) — fix: restore "
                "the store identity file") from exc
        if found != META_IDENTITY:
            path = _first_field_path(META_IDENTITY, found, "meta") or "meta"
            raise StoreError(
                f"{META_FILE} drifted: field {path} — expected "
                f"{META_IDENTITY!r}, found {found!r}; fix: restore the "
                "identity file (it is written once at store creation)")

    def _check_stream(self, events: list[dict]) -> None:
        try:
            replay(events)
        except (StateError, SchemaError) as exc:
            raise StoreError(f"event stream refused: {exc}") from None

    def _check_graph_matches_replay(self, events: list[dict]) -> None:
        path = self.graph_path()
        if not path.is_file():
            if events:
                raise StoreError(
                    f"{GRAPH_FILE} is missing while the event stream "
                    f"holds {len(events)} event(s) — the derived face "
                    "was deleted or never written; fix: restore it (any "
                    "mutation rewrites it) or rebuild the store")
            return
        expected = canonical_json(replay(events)) + b"\n"
        actual = path.read_bytes()
        if expected != actual:
            detail = _byte_diff(expected, actual)
            try:
                fe = json.loads(expected.decode("utf-8"))
                fa = json.loads(actual.decode("utf-8"))
                field = _first_field_path(fe, fa)
            except ValueError:
                field = None
            where = f" (field {field})" if field else ""
            raise StoreError(
                f"graph drift{where}: {detail} — {GRAPH_FILE} is derived "
                "data and must equal a fresh replay of the events; fix: "
                "investigate who edited it, then restore the file (any "
                "mutation rewrites it from the events)")

    def _check_calibers(self, graph: dict) -> None:
        from .schema import has_numbers
        for team, keyspace in graph["teams"].items():
            for asset_id, asset in keyspace["assets"].items():
                if has_numbers(asset["fields"]) and not asset["caliber"]:
                    raise StoreError(
                        f"caliber integrity: asset {asset_id!r} in team "
                        f"{team!r} carries numeric fields without a "
                        "caliber — a number without its caliber may not "
                        "live in the graph; fix: correct the asset at "
                        "registration (the graph never edits in place)")

    def _check_edge_references(self, graph: dict) -> None:
        for team, keyspace in graph["teams"].items():
            known = keyspace["assets"]
            for edge in keyspace["edges"]:
                for side in ("src", "dst"):
                    if edge[side] not in known:
                        raise StoreError(
                            f"edge reference: {edge['type']} edge "
                            f"{edge['src']!r}->{edge['dst']!r} in team "
                            f"{team!r} points at unknown asset {edge[side]!r}"
                            f" — every lineage endpoint must exist; fix: "
                            "register the missing asset or restore the "
                            "original event stream")

    def _check_pins(self, graph: dict) -> list[dict]:
        """Re-pin every machine-pinned reference (origins and cites):
        exists+mismatch is a FAIL (ghost artifact), missing is a warning
        (the source tree is external and may legitimately have moved)."""
        warnings: list[dict] = []
        for team, keyspace in graph["teams"].items():
            for asset_id, asset in keyspace["assets"].items():
                for kind in ("origin", "cite"):
                    ref = asset.get(kind)
                    if not ref or asset["evidence_level"] != "machine_pinned":
                        continue
                    path = Path(ref["path"])
                    if not path.is_file():
                        warnings.append({"asset": asset_id, "team": team,
                                         "kind": kind, "path": ref["path"],
                                         "reason": "missing"})
                        continue
                    actual = normalize_sha256(sha256_file(path),
                                              what=f"recomputed {kind} digest")
                    if actual != ref["sha256"]:
                        raise StoreError(
                            f"source pin mismatch: {kind} of asset "
                            f"{asset_id!r} (team {team!r}) at "
                            f"'{ref['path']}': pinned {ref['sha256']}, "
                            f"recomputed {actual} — the artifact the "
                            "graph rested on changed after the fact "
                            "(ghost asset); fix: investigate the change, "
                            "then supersede the asset with a fresh "
                            "registration")
        return warnings
