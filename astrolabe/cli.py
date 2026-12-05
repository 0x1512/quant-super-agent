"""Subprocess CLI — the only seam between astrolabe and outside (v0.1).

Nine subcommands: ingest / add / refute / supersede / archive /
inventory / search / lineage / verify. Consumers integrate by spawning
``python -m astrolabe`` and reading canonical JSON from stdout — never
by importing this package into a host process (hash references plus a
subprocess CLI are the whole contract).

Conventions:

* stdout carries canonical JSON only (sorted keys, no whitespace);
  human-facing chatter goes to stderr;
* every refusal is two-element on stderr: what was refused, how to
  fix it;
* exit codes: 0 success · 1 usage/environment (bad flags, missing
  store) · 2 mechanism refusal (schema/state/store refusals, verify
  FAIL). argparse-level usage errors are remapped to 1 so the
  three-code contract stays clean;
* ``--team`` is REQUIRED everywhere except ``verify`` (team keyspaces
  are isolated; a missing team is a refusal, never a default keyspace);
  write commands additionally require ``--actor``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .ingest import IngestError, ingest
from .schema import (ASSET_TYPES, SchemaError, canonical_json,
                     normalize_id, normalize_sha256, normalize_slug,
                     normalize_source_path, sha256_file)
from .state import StateError
from .store import DEFAULT_STORE, Store, StoreError

COMMANDS = ("ingest", "add", "refute", "supersede", "archive",
            "inventory", "search", "lineage", "verify")
WRITE_COMMANDS = ("ingest", "add", "refute", "supersede", "archive")


class UsageError(Exception):
    """Usage/environment errors (exit code 1); message is two-element."""


class _ArgumentParser(argparse.ArgumentParser):
    """argparse exits 2 on usage errors, colliding with the mechanism-
    refusal code; remap every argparse usage error to the usage
    channel."""

    def error(self, message: str):  # noqa: D401 (argparse signature)
        raise UsageError(f"{message} — run 'python -m astrolabe --help' "
                         "to see the command face")


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="python -m astrolabe",
        description="Astrolabe — the research semantic graph service: "
                    "team-scoped knowledge assets with caliber, lineage "
                    "and a byte-replayable verify.",
        epilog="exit codes: 0 success | 1 usage/environment | 2 mechanism "
               "refusal. stdout is canonical JSON; refusals go to stderr "
               "with a what+how message.")
    parser.add_argument("--version", action="version",
                        version=f"astrolabe {__version__}")
    parser.add_argument("--store", default=None,
                        help="storage root (default " + DEFAULT_STORE + ")")
    parser.add_argument("--team", default=None,
                        help="team slug; keyspaces are isolated per team")
    parser.add_argument("--actor", default=None,
                        help="actor slug recorded on every write event")
    sub = parser.add_subparsers(dest="command", required=True,
                                metavar="<command>")

    p = sub.add_parser("ingest",
                       help="distill structured source files into graph "
                            "assets (read-only side-channel, idempotent)")
    p.add_argument("--source-glob", action="append", default=None,
                   metavar="GLOB",
                   help="source pattern (repeatable; default is the "
                        "measured work-tree layout)")

    p = sub.add_parser("add",
                       help="register one asset by hand (same caliber "
                            "gate as ingest)")
    p.add_argument("--id", required=True)
    p.add_argument("--type", required=True, choices=ASSET_TYPES)
    p.add_argument("--fields", required=True, metavar="JSON",
                   help="distilled fields object")
    p.add_argument("--caliber", default=None, metavar="JSON",
                   help="caliber four-piece (required when fields carry "
                        "numbers)")
    p.add_argument("--cite", default=None, metavar="JSON",
                   help="evidence pin {path, sha256}; turns the asset "
                        "into machine_pinned")

    p = sub.add_parser("refute",
                       help="active -> refuted (note required; history "
                            "is kept)")
    p.add_argument("--id", required=True)
    p.add_argument("--note", required=True)

    p = sub.add_parser("supersede",
                       help="active -> superseded by a live successor "
                            "(adds a supersedes edge)")
    p.add_argument("--id", required=True)
    p.add_argument("--successor", required=True)
    p.add_argument("--note", default=None)

    p = sub.add_parser("archive", help="-> archived (terminal)")
    p.add_argument("--id", required=True)
    p.add_argument("--note", required=True)

    p = sub.add_parser("inventory",
                       help="counts, state distribution and the gap list "
                            "(open hypotheses)")
    p.add_argument("--id", default=None, help=argparse.SUPPRESS)

    p = sub.add_parser("search", help="field matching over one keyspace")
    p.add_argument("--type", default=None, choices=ASSET_TYPES)
    p.add_argument("--state", default=None)
    p.add_argument("--query", default=None,
                   help="substring matched against id + fields")

    p = sub.add_parser("lineage", help="multi-hop lineage traversal")
    p.add_argument("--id", required=True)
    p.add_argument("--hops", type=int, default=3,
                   help="maximum traversal depth (default 3)")

    p = sub.add_parser("verify",
                       help="full-store self-check: replay-vs-graph byte "
                            "diff, calibers, references, source pins")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        _dispatch(args)
    except UsageError as exc:
        print(f"astrolabe: {exc}", file=sys.stderr)
        return 1
    except (SchemaError, StateError, StoreError, IngestError) as exc:
        print(f"astrolabe: {exc}", file=sys.stderr)
        return 2
    return 0


def _emit(obj: Any) -> None:
    print(canonical_json(obj).decode("utf-8"))


def _parse_json(raw: str | None, what: str) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise UsageError(
            f"{what} is not valid JSON ({exc}) — fix: pass a single JSON "
            "value on one line") from exc


def _require(value: Any, what: str, command: str) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise UsageError(
            f"command '{command}' requires {what} — team keyspaces are "
            "isolated, so there is no default; fix: pass --team <slug>")
    return value


def _require_actor(value: Any, command: str) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise UsageError(
            f"command '{command}' requires --actor <slug> — every write "
            "event records who made it; fix: pass --actor")
    return value


def _store(args: argparse.Namespace) -> Store:
    root = Path(args.store) if args.store else Path(DEFAULT_STORE)
    return Store(root)


def _parse_cite(raw: str | None, command: str) -> dict | None:
    cite = _parse_json(raw, "--cite")
    if cite is None:
        return None
    if not isinstance(cite, dict) or "path" not in cite or "sha256" not in cite:
        raise UsageError(
            f"command '{command}' got a malformed --cite — a pin is an "
            "object {path, sha256}; fix: supply both fields")
    path = normalize_source_path(cite["path"], what="cite path")
    digest = normalize_sha256(cite["sha256"], what="cite sha256")
    if not Path(path).is_file():
        raise SchemaError(
            f"cite path '{path}' does not exist — machine_pinned refuses "
            "to pin an artifact it cannot read; fix: point 'path' at the "
            "artifact file (resolved against the working directory)")
    actual = normalize_sha256(sha256_file(path), what="recomputed cite digest")
    if actual != digest:
        raise SchemaError(
            f"cite digest mismatch for '{path}': passed {digest}, "
            f"recomputed {actual} — a pin must match the file bytes "
            "exactly; fix: recompute sha256sum and pass the exact digest")
    return {"path": path, "sha256": digest}


def _dispatch(args: argparse.Namespace) -> None:
    command = args.command
    store = _store(args)

    if command == "verify":
        if not store.exists():
            raise UsageError(
                f"store root '{store.root}' does not exist — there is "
                "nothing to verify; fix: point --store at the store you "
                f"ingested into (default {DEFAULT_STORE})")
        _emit(store.verify())
        return

    team = normalize_slug(_require(args.team, "--team <slug>", command),
                          what="team")

    # only the write commands may create a store root; every read on a
    # missing root is a caller mistake worth a usage error
    if command not in ("ingest", "add") and not store.exists():
        raise UsageError(
            f"store root '{store.root}' does not exist — there is nothing "
            "to read there; fix: point --store at the store you ingested "
            f"into (default {DEFAULT_STORE})")

    if command == "ingest":
        actor = _require_actor(args.actor, command)
        _emit(ingest(store, team, actor, args.source_glob))
        return

    if command == "add":
        actor = _require_actor(args.actor, command)
        fields = _parse_json(args.fields, "--fields")
        caliber = _parse_json(args.caliber, "--caliber")
        if caliber is not None:
            from .schema import validate_caliber
            validate_caliber(caliber, required=False)
        cite = _parse_cite(args.cite, command)
        from .state import payload_from_args
        payload = payload_from_args(
            asset_id=normalize_id(args.id, what="asset id"),
            asset_type=args.type, fields=fields, caliber=caliber, cite=cite)
        _emit(store.register_asset(team=team, actor=actor, payload=payload,
                                   edges=[]))
        if cite is None:
            print("warning: asset registered as asserted (no --cite) — "
                  "unpinned knowledge stays marked as such and is never "
                  "confused with pinned evidence; fix: re-register with "
                  "--cite to pin it (a registration is immutable, so "
                  "supersede this one instead of editing)",
                  file=sys.stderr)
        return

    if command in ("refute", "supersede", "archive"):
        actor = _require_actor(args.actor, command)
        asset_id = normalize_id(args.id, what="asset id")
        successor = (normalize_id(args.successor, what="successor id")
                     if command == "supersede" else None)
        _emit(store.change_state(team=team, actor=actor, asset_id=asset_id,
                                 edge=command, note=args.note,
                                 successor=successor))
        return

    from .state import team_graph
    graph = team_graph(store.graph(), team)

    if command == "inventory":
        _emit(_inventory(graph, team))
        return
    if command == "search":
        _emit(_search(graph, team, args.type, args.state, args.query))
        return
    if command == "lineage":
        _emit(_lineage(graph, team, args.id, args.hops))
        return
    raise UsageError(f"unknown command '{command}' — see --help")  # pragma: no cover


def _inventory(graph: dict, team: str) -> dict:
    assets = graph["assets"]
    types: dict[str, int] = {}
    states: dict[str, int] = {}
    for asset in assets.values():
        types[asset["type"]] = types.get(asset["type"], 0) + 1
        states[asset["state"]] = states.get(asset["state"], 0) + 1
    touched: set[str] = set()
    for edge in graph["edges"]:
        touched.add(edge["src"])
        touched.add(edge["dst"])
    gaps = sorted(asset_id for asset_id, asset in assets.items()
                  if asset["type"] == "hypothesis"
                  and asset["state"] == "active"
                  and asset_id not in touched)
    return {"team": team,
            "assets": len(assets),
            "edges": len(graph["edges"]),
            "types": {k: types[k] for k in sorted(types)},
            "states": {k: states[k] for k in sorted(states)},
            "gaps": gaps,
            "gap_count": len(gaps)}


def _search(graph: dict, team: str, asset_type: str | None,
            state: str | None, query: str | None) -> dict:
    hits = []
    needle = (query or "").strip()
    for asset_id in sorted(graph["assets"]):
        asset = graph["assets"][asset_id]
        if asset_type and asset["type"] != asset_type:
            continue
        if state and asset["state"] != state:
            continue
        if needle:
            from .schema import canonical_json as cj
            haystack = asset_id + " " + cj(asset["fields"]).decode("utf-8")
            if needle not in haystack:
                continue
        hits.append({"id": asset_id, "type": asset["type"],
                     "state": asset["state"],
                     "evidence_level": asset["evidence_level"]})
    return {"team": team, "query": needle or None, "hits": hits,
            "hit_count": len(hits)}


def _lineage(graph: dict, team: str, raw_id: str, hops: int) -> dict:
    if hops < 1 or hops > 16:
        raise UsageError(
            f"--hops must be between 1 and 16 (got {hops}) — fix: pick a "
            "sane traversal depth")
    asset_id = normalize_id(raw_id, what="asset id")
    from .state import require_asset
    require_asset(graph, team, asset_id)
    adjacency: dict[str, set[str]] = {}
    for edge in graph["edges"]:
        adjacency.setdefault(edge["src"], set()).add(edge["dst"])
        adjacency.setdefault(edge["dst"], set()).add(edge["src"])
    frontier = {asset_id}
    reached = {asset_id: 0}
    traversed: set[bytes] = set()
    edge_index: dict[bytes, dict] = {
        canonical_json(edge): edge for edge in graph["edges"]}
    for distance in range(1, hops + 1):
        nxt: set[str] = set()
        for node in frontier:
            for neighbor in sorted(adjacency.get(node, ())):
                if neighbor not in reached:
                    reached[neighbor] = distance
                    nxt.add(neighbor)
        for edge_key, edge in edge_index.items():
            if ((edge["src"] in reached and edge["dst"] in reached)
                    and edge_key not in traversed):
                traversed.add(edge_key)
        frontier = nxt
        if not frontier:
            break
    nodes = [{"id": node, "distance": distance}
             for node, distance in sorted(reached.items(),
                                          key=lambda kv: (kv[1], kv[0]))]
    edges = sorted((edge for edge in graph["edges"]
                    if canonical_json(edge) in traversed),
                   key=canonical_json)
    return {"team": team, "root": asset_id, "hops": hops,
            "nodes": nodes, "edges": edges,
            "node_count": len(nodes), "edge_count": len(edges)}
