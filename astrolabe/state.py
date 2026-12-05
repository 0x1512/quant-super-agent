"""The asset state machine and the event replay (v0.1).

Four states — active / refuted / superseded / archived — and three
whitelist edges: ``refute`` (active -> refuted), ``supersede``
(active -> superseded, successor required) and ``archive`` (any live
state -> archived, terminal). A refuted asset is never deleted: the
full history stays in the event stream and the asset stays in the
graph with its refuted state.

Replay is the definition of the graph: a pure function of the event
list — no wall clock, no random, no environment reads — so the same
event stream rebuilds the same graph bytes on any machine. The replay
re-validates every event it applies (asset shapes, whitelist edges,
team scoping), which makes a hand-edited event stream fail loudly here
or at ``verify``, never silently.

Two structural guarantees live here by construction:

* an asset's type is immutable — ``asset_registered`` creates, the
  state edges change state, and no event vocabulary carries a
  type/field mutation, so negative knowledge cannot be silently
  relabeled into a conclusion after the fact;
* lineage edges (``supersedes`` / ``contradicts``) are append-only and
  team-scoped — a traversal cannot leave its team's keyspace because
  the adjacency is built per team.
"""
from __future__ import annotations

from typing import Any

from .schema import (SchemaError, canonical_json, normalize_id,
                     normalize_slug, validate_asset_payload, validate_edge)

GRAPH_FORMAT = "astrolabe.graph.v1"

STATES = ("active", "refuted", "superseded", "archived")

# whitelist transitions: edge name -> (legal from-states, to-state,
# what the edge requires). Anything outside this table is refused with
# the legal successors listed.
TRANSITIONS: dict[str, dict] = {
    "refute": {"from": ("active",), "to": "refuted", "requires": "note"},
    "supersede": {"from": ("active",), "to": "superseded",
                  "requires": "successor"},
    "archive": {"from": ("active", "refuted", "superseded"),
                "to": "archived", "requires": "note"},
}

EVENT_TYPES = ("asset_registered", "state_changed")


class StateError(Exception):
    """Every state-machine / replay refusal. Message is two-element:
    what is wrong plus how to fix it."""


def legal_successors(state: str) -> tuple[str, ...]:
    """States reachable from ``state`` under the whitelist (empty for a
    terminal state)."""
    return tuple(t["to"] for t in TRANSITIONS.values() if state in t["from"])


def _successors_text(state: str) -> str:
    return (", ".join(legal_successors(state))
            or "(none, terminal state)")


def _require_note(edge: str, note: Any) -> str:
    if not isinstance(note, str) or not note.strip():
        raise StateError(
            f"edge '{edge}' requires a note — every lifecycle decision "
            "must say why; fix: pass --note with the reason")
    return note.strip()


def apply_event(graph: dict, event: Any, seq: int) -> None:
    """Apply one event to the in-rebuild graph. Raises StateError on any
    whitelist or consistency violation (corrupt stream)."""
    if not isinstance(event, dict):
        raise StateError(
            f"event at seq {seq} is not a JSON object — the event stream "
            "is corrupt; fix: restore the original stream")
    etype = event.get("type")
    if etype not in EVENT_TYPES:
        raise StateError(
            f"event at seq {seq} has unknown type {etype!r} — known "
            f"types are {', '.join(EVENT_TYPES)}; fix: restore the "
            "original stream")
    team = normalize_slug(event.get("team"), what="event team")
    normalize_slug(event.get("actor"), what="event actor")
    keyspace = graph["teams"].setdefault(
        team, {"assets": {}, "edges": []})

    if etype == "asset_registered":
        payload = validate_asset_payload(event.get("asset"),
                                         where=f"event at seq {seq}")
        asset_id = payload["id"]
        if asset_id in keyspace["assets"]:
            raise StateError(
                f"event at seq {seq} re-registers asset {asset_id!r} in "
                f"team {team!r} — ids are unique per team and never "
                "reused; fix: restore the original stream (a correction "
                "goes through refute/supersede, not a second registration)")
        edges = event.get("edges")
        if not isinstance(edges, list):
            raise StateError(
                f"event at seq {seq} carries a malformed edge list — "
                "fix: restore the original stream")
        checked = [validate_edge(e, where=f"edge of event at seq {seq}")
                   for e in edges]
        asset = dict(payload)
        asset["state"] = "active"
        asset["seq"] = seq
        keyspace["assets"][asset_id] = asset
        keyspace["edges"].extend(checked)
        return

    # state_changed
    asset_id = normalize_id(event.get("id"), what="event asset id")
    asset = keyspace["assets"].get(asset_id)
    if asset is None:
        raise StateError(
            f"event at seq {seq} moves asset {asset_id!r} which does not "
            f"exist in team {team!r} — team keyspaces are isolated and "
            "foreign assets are invisible; fix: restore the original "
            "stream or check the team field")
    edge = event.get("edge")
    spec = TRANSITIONS.get(edge)
    if spec is None:
        raise StateError(
            f"event at seq {seq} uses unknown edge {edge!r} — the "
            f"whitelist has {', '.join(sorted(TRANSITIONS))}; fix: "
            "restore the original stream")
    current = asset["state"]
    if event.get("from") != current:
        raise StateError(
            f"event at seq {seq} claims asset {asset_id!r} was "
            f"{event.get('from')!r} but replay holds {current!r} — the "
            "event stream diverges from the state it produced; fix: "
            "restore the original stream")
    if current not in spec["from"]:
        raise StateError(
            f"edge '{edge}' is not legal from state {current!r} (asset "
            f"{asset_id!r}, team {team!r}) — the whitelist allows it "
            f"from {', '.join(spec['from'])}; legal successors of "
            f"{current!r}: {_successors_text(current)}; fix: use a "
            "whitelisted edge")
    target = spec["to"]
    if event.get("to") != target:
        raise StateError(
            f"event at seq {seq} claims edge '{edge}' leads to "
            f"{event.get('to')!r} but the whitelist says {target!r} — "
            "fix: restore the original stream")
    note = event.get("note")
    # note is accepted on every edge (supersede may carry one too);
    # REQUIRED where the whitelist table says so.
    if spec["requires"] == "note":
        _require_note(edge, note)
    if spec["requires"] == "successor":
        successor = event.get("successor")
        if successor is None:
            raise StateError(
                "edge 'supersede' requires a successor — superseding "
                "means another asset takes over; fix: pass --successor "
                "with the replacing asset id")
        successor = normalize_id(successor, what="successor id")
        if successor == asset_id:
            raise StateError(
                f"asset {asset_id!r} cannot supersede itself — fix: pass "
                "the id of the replacing asset")
        successor_asset = keyspace["assets"].get(successor)
        if successor_asset is None:
            raise StateError(
                f"successor {successor!r} does not exist in team "
                f"{team!r} — a supersedes edge must point at a live asset "
                "in the same team; fix: register the successor first")
        if successor_asset["state"] != "active":
            raise StateError(
                f"successor {successor!r} is {successor_asset['state']!r}, "
                "not active — only a live asset can take over; fix: "
                "register or revive a successor first")
        event_successor = successor  # normalized; the event dict stays as-is
        keyspace["edges"].append({"src": event_successor, "dst": asset_id,
                                  "type": "supersedes"})
    asset["state"] = target


def replay(events: list) -> dict:
    """Rebuild the graph from the event stream — the graph IS this
    function's output; nothing else is authoritative."""
    graph: dict = {"format": GRAPH_FORMAT, "teams": {}}
    for index, event in enumerate(events, start=1):
        if not isinstance(event, dict) or event.get("seq") != index:
            found = event.get("seq") if isinstance(event, dict) else None
            raise StateError(
                f"event stream is not seq-monotonic: position {index} "
                f"carries seq {found!r} — the stream is corrupt or was "
                "reordered; fix: restore the original stream (append-only "
                "means never reorder)")
        apply_event(graph, event, index)
    # deterministic edges order inside each team (registration order may
    # vary with ingest batching; the graph bytes must not)
    for keyspace in graph["teams"].values():
        keyspace["edges"].sort(key=canonical_json)
    return graph


def team_graph(graph: dict, team: str) -> dict:
    """One team's keyspace, strictly scoped: this is the only door the
    read faces (inventory / search / lineage) may look through."""
    keyspace = graph["teams"].get(team)
    if keyspace is None:
        return {"format": GRAPH_FORMAT, "team": team,
                "assets": {}, "edges": []}
    return {"format": GRAPH_FORMAT, "team": team,
            "assets": keyspace["assets"], "edges": list(keyspace["edges"])}


def check_transition(edge: str, current: str) -> str:
    """Write-side whitelist check: edge legal from ``current``? Returns
    the target state; raises StateError listing legal successors."""
    spec = TRANSITIONS.get(edge)
    if spec is None:
        raise StateError(
            f"unknown edge {edge!r} — the whitelist has "
            f"{', '.join(sorted(TRANSITIONS))}; fix: use a whitelisted edge")
    if current not in spec["from"]:
        raise StateError(
            f"edge '{edge}' is not legal from state {current!r} — the "
            f"whitelist allows it from {', '.join(spec['from'])}; legal "
            f"successors of {current!r}: {_successors_text(current)}; "
            "fix: use a whitelisted edge from a legal state")
    return spec["to"]


def asset_or_none(keyspace: dict, asset_id: str) -> dict | None:
    return keyspace["assets"].get(asset_id)


def require_asset(keyspace: dict, team: str, asset_id: str) -> dict:
    asset = keyspace["assets"].get(asset_id)
    if asset is None:
        raise StateError(
            f"asset {asset_id!r} not found in team {team!r} — team "
            "keyspaces are isolated and foreign assets are invisible; "
            "fix: check --team, or list the team with 'astrolabe "
            "inventory --team <team>'")
    return asset


def payload_from_args(*, asset_id: str, asset_type: str, fields: Any,
                      caliber: Any, cite: Any) -> dict:
    """Build a manual-add payload from CLI arguments (same validation as
    the ingest path — one gate, both entries)."""
    if not isinstance(fields, dict):
        raise SchemaError(
            "--fields must be a JSON object — fix: pass the distilled "
            "fields as an object")
    payload: dict = {"id": asset_id, "type": asset_type, "fields": fields,
                     "caliber": caliber, "evidence_level": "asserted",
                     "origin": None, "cite": None}
    if cite is not None:
        payload["evidence_level"] = "machine_pinned"
        payload["cite"] = cite
    return validate_asset_payload(payload)
