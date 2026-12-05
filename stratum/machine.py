"""Config-driven whitelist state machine — six states, six edges (v0.1).

The machine is DATA, not code: states, edges and the per-edge evidence
requirements live in ``config/statemachine.json`` and are validated at load
time. Nothing outside the whitelist is reachable — an edge that is not
configured for the current state is refused with the list of legal
successors, so every refusal carries both halves of the error discipline:
what was refused, and how to proceed.

This module also owns the event grammar (canonical bytes, sha256 helpers,
the hash chain), because replay is where the chain is *defined*: a chain
rule that lives anywhere else would drift from the replay that enforces it.

Determinism rules honored here:

* replay is a pure function of the event list — no wall clock, no random,
  no environment reads;
* the release edge resolves its target (``to: "origin"``) from the event
  history: the state the strategy held immediately before it was
  quarantined;
* timed transitions (``quarantine_auto_archive_days``) are frozen OFF for
  v0.1: a non-null value fails closed at config load, keeping the signed
  decision (no timed conversion) mechanically enforceable.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SNAPSHOT_FORMAT = "stratum.snapshot.v1"
REQUIRES_LEVELS = ("none", "note", "evidence")
ID_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"

# fixed logical epoch for commit dates: 2020-01-01T00:00:00Z. Commit dates
# derive from the event sequence (base + seq seconds), never from a clock.
_DATE_BASE = 1577836800

GENESIS_HASH = hashlib.sha256(b"stratum-events-genesis-v1").hexdigest()


class MachineError(Exception):
    """Every whitelist/replay refusal. Message is two-element: what is wrong
    plus how to fix it."""


# -- canonical bytes and the hash chain (single home: next to replay) ------

def canonical_json(obj: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, no whitespace, UTF-8.

    Same style as the engine's snapshot canonicalization, but an independent
    implementation (the services never import the engine and vice versa).
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def entry_hash(event: dict) -> str:
    """Chain hash of one event: sha256 over the canonical JSON of the event
    minus its own ``entry_hash`` field."""
    payload = {k: v for k, v in event.items() if k != "entry_hash"}
    return sha256_bytes(canonical_json(payload))


def seq_to_git_date(seq: int) -> str:
    """Deterministic git date for the commit of event ``seq`` — a UTC offset
    literal derived from the logical sequence, never from a clock."""
    return seq_to_datetime(seq).strftime("%Y-%m-%dT%H:%M:%S +0000")


def seq_to_datetime(seq: int) -> datetime:
    """Canonical time VALUE for the commit of event ``seq`` (aware UTC).

    Contracts must compare this value, never a rendered string: git's
    strict-ISO renderings of the same UTC instant differ across versions
    (``Z`` tail on git >= 2.42, ``+00:00`` on older git), so a string
    comparison would make HEAD's contract depend on the git build. The
    canonical string form, when one is needed, is ``isoformat()`` of this
    value (``+00:00`` tail).
    """
    return datetime.fromtimestamp(_DATE_BASE + seq, tz=timezone.utc)


def parse_git_iso(text: str) -> datetime:
    """Parse a git strict-ISO rendering (%aI/%cI) into the canonical UTC value.

    Accepts every UTC rendering git has shipped — ``2020-01-01T00:00:01Z``
    (git >= 2.42) and ``2020-01-01T00:00:01+00:00`` (older git) — plus any
    explicit-offset ISO-8601 input, and converts everything to UTC so the
    contract compares time values. Raises ValueError on a malformed stamp;
    callers turn that into a locating refusal.
    """
    stamp = text.strip()
    if stamp.endswith(("Z", "z")):
        # datetime.fromisoformat rejects the 'Z' tail on Python < 3.11
        stamp = stamp[:-1] + "+00:00"
    return datetime.fromisoformat(stamp).astimezone(timezone.utc)


# -- config loading and validation -----------------------------------------

def _load_json(path: Path) -> dict:
    if not path.is_file():
        raise MachineError(
            f"config file '{path}' is missing — pass --config <dir> with "
            "statemachine.json / evidence.schema.json / deployment.json, or "
            "repair the packaged config directory")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MachineError(
            f"config file '{path}' is not valid JSON ({exc}) — the machine "
            "refuses to run on a broken whitelist; fix: restore the file") from exc


def load_state_machine(config_dir: Path) -> "StateMachine":
    return StateMachine(_load_json(Path(config_dir) / "statemachine.json"))


def load_deployment(config_dir: Path) -> dict:
    dep = _load_json(Path(config_dir) / "deployment.json")
    for key in ("committer_name", "committer_email", "author_email_domain",
                "branch", "default_registry", "default_check_level"):
        if not isinstance(dep.get(key), str) or not dep[key]:
            raise MachineError(
                f"deployment config is missing the string key '{key}' — the "
                "git determinism nails need it; fix: restore deployment.json")
    if dep["default_check_level"] not in ("machine_verified", "placeholder"):
        raise MachineError(
            f"default_check_level {dep['default_check_level']!r} is not one of "
            "machine_verified/placeholder — fix deployment.json")
    if not (isinstance(dep.get("git_min_version"), list)
            and len(dep["git_min_version"]) == 2):
        raise MachineError(
            "deployment config key 'git_min_version' must be [major, minor] — "
            "fix deployment.json")
    return dep


class StateMachine:
    """Whitelist state machine compiled from statemachine.json."""

    def __init__(self, config: dict):
        if config.get("format") != "stratum.statemachine.v1":
            raise MachineError(
                f"statemachine config format {config.get('format')!r} is not "
                "'stratum.statemachine.v1' — refusing an unknown config "
                "generation; fix: ship the matching config file")
        states = config.get("states")
        if not isinstance(states, list) or not states or \
                len(set(states)) != len(states):
            raise MachineError(
                "statemachine config needs a non-empty 'states' list without "
                "duplicates — fix statemachine.json")
        self.states = tuple(states)
        self.transitions = self._validate_edges(
            config.get("transitions"), "transitions", require_to=True)
        self.content_edges = self._validate_edges(
            config.get("content_edges", {}), "content_edges",
            require_to=False)
        if not self.transitions:
            raise MachineError(
                "statemachine config defines no transitions — an empty "
                "whitelist would refuse every action; fix statemachine.json")
        # timed quarantine conversion is frozen OFF (signed v0.1 decision):
        # the parameter slot exists, enabling it fails closed.
        timer = config.get("quarantine_auto_archive_days")
        if timer is not None:
            raise MachineError(
                f"statemachine config sets quarantine_auto_archive_days="
                f"{timer!r} — timed quarantine transitions are frozen OFF "
                "for v0.1; fix: set the value to null (the parameter slot "
                "stays reserved for a future signed decision)")

    def _validate_edges(self, table: Any, what: str,
                        require_to: bool) -> dict:
        if not isinstance(table, dict):
            raise MachineError(
                f"statemachine config '{what}' must be an object — fix "
                "statemachine.json")
        for edge, spec in table.items():
            if not _is_edge_name(edge):
                raise MachineError(
                    f"edge name {edge!r} must match ^[a-z][a-z0-9_]{{0,31}}$ "
                    "— edge names become event types; fix statemachine.json")
            if not isinstance(spec, dict):
                raise MachineError(
                    f"edge '{edge}' must map to an object with from/to/"
                    "requires — fix statemachine.json")
            frm, to, req = spec.get("from"), spec.get("to"), spec.get("requires")
            if not isinstance(frm, list) or \
                    not all(s in self.states for s in frm):
                raise MachineError(
                    f"edge '{edge}' has a 'from' list outside the configured "
                    "states — fix statemachine.json")
            if require_to:
                if to != "origin" and to not in self.states:
                    raise MachineError(
                        f"edge '{edge}' target {to!r} is not a state (or "
                        "the 'origin' replay target) — fix statemachine.json")
                if not frm and to == "origin":
                    raise MachineError(
                        f"creation edge '{edge}' cannot target 'origin' — a "
                        "creation has no earlier state to replay; fix "
                        "statemachine.json")
            elif to is not None:
                raise MachineError(
                    f"content edge '{edge}' must not declare a 'to' target — "
                    "deposits change content, never state; fix "
                    "statemachine.json")
            if req not in REQUIRES_LEVELS:
                raise MachineError(
                    f"edge '{edge}' requires {req!r} is not one of "
                    f"{REQUIRES_LEVELS} — fix statemachine.json")
            if not isinstance(spec.get("unique_id", False), bool):
                raise MachineError(
                    f"edge '{edge}' unique_id must be a boolean — fix "
                    "statemachine.json")
        return table

    # -- queries ------------------------------------------------------------

    def replay(self, events: list[dict]) -> dict:
        """Rebuild the authoritative snapshot from the event list."""
        return replay(self, events)

    def is_unique_id_edge(self, edge: str) -> bool:
        """True when the edge mints a fresh id (register) — re-applying it
        to an existing id is the id-reuse refusal, never a state error."""
        spec = self.transitions.get(edge)
        return bool(spec) and bool(spec.get("unique_id", False))

    def legal_edges(self, state: str) -> list[str]:
        return [e for e, s in self.transitions.items() if state in s["from"]]

    def describe_successors(self, state: str) -> str:
        pairs = [f"{e} (to {self.transitions[e]['to']})"
                 for e in self.legal_edges(state)]
        return ", ".join(pairs) if pairs else "none (terminal state)"

    def resolve_target(self, edge: str, state: str, origin: str | None) -> str:
        spec = self.transitions.get(edge) or self.content_edges.get(edge)
        to = spec["to"]
        if to != "origin":
            return to
        if origin is None:
            raise MachineError(
                f"edge '{edge}' targets 'origin' but no pre-quarantine state "
                "exists in the event history — the strategy was never "
                "quarantined; fix: quarantine first, then release")
        return origin

    def check(self, edge: str, state: str | None,
              origin: str | None = None) -> str:
        """Whitelist gate. Returns the resolved target state; raises
        MachineError listing the legal successors otherwise. An unknown id
        (state None) is implicitly in 'draft' — so a non-creation edge on an
        unknown id refuses with the draft successors, exactly like the
        configured whitelist demands."""
        spec = self.transitions.get(edge)
        if spec is None:
            raise MachineError(
                f"unknown edge '{edge}' — configured edges: "
                f"{', '.join(sorted(self.transitions))}; fix: use a "
                "configured edge name")
        if state is None:
            state = "draft"
        if state not in spec["from"]:
            raise MachineError(
                f"cannot apply '{edge}' to a strategy in state '{state}' — "
                f"legal successors of '{state}': "
                f"{self.describe_successors(state)}; fix: inspect the "
                "current state with 'stratum show' and use a listed edge")
        return self.resolve_target(edge, state, origin)

    def check_content(self, edge: str, state: str) -> None:
        spec = self.content_edges.get(edge)
        if spec is None:
            raise MachineError(
                f"unknown content edge '{edge}' — configured: "
                f"{', '.join(sorted(self.content_edges)) or 'none'}; fix: "
                "use a configured content edge name")
        if state not in spec["from"]:
            raise MachineError(
                f"cannot apply '{edge}' to a strategy in state '{state}' — "
                f"allowed states for this content edge: "
                f"{', '.join(spec['from'])}; fix: inspect the current state "
                "with 'stratum show'")

    def check_requires(self, edge: str, *, note: str | None,
                       evidence: Any) -> None:
        """Per-edge evidence matrix (note / evidence / none)."""
        spec = self.transitions.get(edge) or self.content_edges.get(edge)
        if spec is None:
            raise MachineError(
                f"unknown edge '{edge}' — not in the whitelist; fix: use a "
                "configured edge name")
        req = spec["requires"]
        if req == "note" and not (isinstance(note, str) and note.strip()):
            raise MachineError(
                f"edge '{edge}' requires a non-empty note — pass --note "
                "'<why>' so the ledger records the reason for the decision")
        if req == "evidence" and evidence is None:
            raise MachineError(
                f"edge '{edge}' requires a pinned evidence object — pass "
                "--evidence '{\"uri\": ..., \"path\": ..., \"sha256\": ...}' "
                "pointing at an order artifact")
        if req == "none" and evidence is not None:
            raise MachineError(
                f"edge '{edge}' takes no evidence (requires: none) — drop "
                "--evidence; extra attachments would blur the evidence "
                "matrix")


def _is_edge_name(name: str) -> bool:
    if not isinstance(name, str) or not name:
        return False
    head, rest = name[0], name[1:]
    return head.isascii() and head.islower() and \
        all(c.isascii() and (c.islower() or c.isdigit() or c == "_")
            for c in rest) and len(name) <= 32


# -- replay ------------------------------------------------------------------

def replay(machine: StateMachine, events: list[dict]) -> dict:
    """Rebuild the authoritative snapshot from the event list.

    Pure function of ``events``. Validates, in order: sequence monotonicity,
    hash-chain linkage, event grammar (edge whitelist, id uniqueness, team
    consistency, version ledger). Any violation raises MachineError — a
    tampered stream must never yield a snapshot.
    """
    strategies: dict[str, dict] = {}
    prev_hash: str = GENESIS_HASH

    for idx, ev in enumerate(events, start=1):
        _check_chain(ev, idx, prev_hash)
        etype, sid, team = ev.get("type"), ev.get("strategy_id"), ev.get("team")
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            raise MachineError(
                f"event at seq {idx} has no payload object — the stream is "
                "not a stratum event stream; fix: restore the original "
                "events file")
        if etype in machine.content_edges:
            st = _existing(strategies, sid, idx, team)
            machine.check_content(etype, st["state"])
            _apply_version(st, payload, idx)
            st["event_seqs"].append(idx)
        elif etype in machine.transitions:
            created = sid not in strategies
            if created:
                st = _implicit_draft(strategies, machine, sid, team, idx,
                                     etype)
            else:
                st = _existing(strategies, sid, idx, team)
            target = machine.check(etype, st["state"],
                                   origin=st["pre_quarantine_state"])
            if etype == "quarantine":
                st["pre_quarantine_state"] = st["state"]
            elif etype == "release":
                st["pre_quarantine_state"] = None
            if machine.is_unique_id_edge(etype) and created:
                st["note"] = payload.get("note", "")
            ev_obj = payload.get("evidence")
            if machine.transitions[etype]["requires"] == "evidence":
                _check_evidence_shape(ev_obj, idx)
                st["evidence"].append({**ev_obj, "seq": idx, "edge": etype})
            st["state"] = target
            st["event_seqs"].append(idx)
        else:
            raise MachineError(
                f"unknown event type {etype!r} at seq {idx} — the stream "
                "contains a record the whitelist never produced; fix: "
                "restore the original events file")
        prev_hash = ev["entry_hash"]

    return {"format": SNAPSHOT_FORMAT, "strategies": strategies}


def _implicit_draft(strategies: dict, machine: "StateMachine", sid: Any,
                    team: Any, idx: int, etype: str) -> dict:
    """Create the implicit-draft entry for a first-mentioned id. Only edges
    whose from-list contains 'draft' may create; anything else means the
    stream references an id that was never registered."""
    if "draft" not in machine.transitions[etype]["from"]:
        raise MachineError(
            f"event at seq {idx} references unknown strategy {sid!r} — the "
            "stream is inconsistent (events before creation); fix: restore "
            "the original events file")
    st = {
        "strategy_id": sid,
        "team": team,
        "state": "draft",
        "note": "",
        "versions": [],
        "evidence": [],
        "event_seqs": [],
        # derived: the state held immediately before quarantine; set by the
        # quarantine edge, consumed by the release edge
        "pre_quarantine_state": None,
    }
    strategies[sid] = st
    return st


def _check_chain(ev: dict, idx: int, prev_hash: str) -> None:
    if ev.get("seq") != idx:
        raise MachineError(
            f"event sequence broken at position {idx}: found seq "
            f"{ev.get('seq')!r} — sequence numbers must be 1..N with no gaps; "
            "fix: restore the original events file (reordering is tampering)")
    if ev.get("prev_hash") != prev_hash:
        raise MachineError(
            f"event chain broken at seq {idx}: prev_hash does not match the "
            "previous entry — the stream was edited, deleted or reordered; "
            "fix: restore the original events file (hash chains cannot be "
            "patched)")
    if ev.get("entry_hash") != entry_hash(ev):
        raise MachineError(
            f"event chain broken at seq {idx}: entry_hash does not match "
            "the event content — a recorded event was modified after the "
            "fact; fix: restore the original events file")


def _existing(strategies: dict, sid: Any, idx: int, team: Any) -> dict:
    if sid not in strategies:
        raise MachineError(
            f"event at seq {idx} references unknown strategy {sid!r} — the "
            "stream is inconsistent (events before creation); fix: restore "
            "the original events file")
    st = strategies[sid]
    if st["team"] != team:
        raise MachineError(
            f"event at seq {idx} claims team {team!r} for strategy '{sid}' "
            f"but it was registered under team {st['team']!r} — team stamps "
            "are frozen at registration; fix: restore the original events "
            "file")
    return st


def _apply_version(st: dict, payload: dict, idx: int) -> None:
    version = f"v{len(st['versions']) + 1:03d}"
    if payload.get("version") != version:
        raise MachineError(
            f"event at seq {idx} claims version {payload.get('version')!r} "
            f"but the ledger expects {version} — versions are append-only "
            "and monotonic; fix: restore the original events file")
    csha = payload.get("content_sha256")
    if not isinstance(csha, str) or len(csha) != 64 or \
            any(c not in "0123456789abcdef" for c in csha):
        raise MachineError(
            f"event at seq {idx} carries a malformed content hash — fix: "
            "restore the original events file")
    parent = st["versions"][-1]["version"] if st["versions"] else None
    if payload.get("parent_version") != parent:
        raise MachineError(
            f"event at seq {idx} claims parent {payload.get('parent_version')!r} "
            f"but the ledger expects {parent!r} — fix: restore the original "
            "events file")
    st["versions"].append({
        "version": version,
        "content_sha256": csha,
        "content_path": payload.get("content_path"),
        "note": payload.get("note", ""),
        "parent_version": parent,
    })


def _check_evidence_shape(ev_obj: Any, idx: int) -> None:
    if not isinstance(ev_obj, dict):
        raise MachineError(
            f"event at seq {idx} carries no evidence object — evidence-"
            "required edges must pin an artifact; fix: restore the original "
            "events file")
    for key in ("uri", "path", "sha256", "check_level"):
        if not isinstance(ev_obj.get(key), str) or not ev_obj[key]:
            raise MachineError(
                f"evidence at seq {idx} is missing field '{key}' — evidence "
                "objects need uri/path/sha256/check_level; fix: restore the "
                "original events file")
    csha = ev_obj["sha256"]
    if len(csha) != 64 or any(c not in "0123456789abcdef" for c in csha):
        raise MachineError(
            f"evidence at seq {idx} has a malformed sha256 — fix: restore "
            "the original events file")
    if ev_obj["check_level"] not in ("machine_verified", "placeholder"):
        raise MachineError(
            f"evidence at seq {idx} has unknown check_level "
            f"{ev_obj['check_level']!r} — fix: restore the original events "
            "file")
