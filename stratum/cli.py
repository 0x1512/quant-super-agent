"""Subprocess CLI — the only seam between stratum and the outside (v0.1).

Twelve subcommands: register / new-version / activate / deprecate /
quarantine / release / archive / show / list / export --canonical /
events / verify. Consumers integrate by spawning ``python -m stratum
...`` and reading canonical JSON from stdout — never by importing this
package into a host process (hash references plus a subprocess CLI are
the whole contract).

Conventions:

* stdout carries canonical JSON only (sorted keys, no whitespace);
  human-facing chatter goes to stderr;
* every refusal is two-element on stderr: what was refused, how to fix
  it;
* exit codes: 0 success · 1 usage/environment (bad flags, unknown ids,
  missing git) · 2 mechanism refusal (whitelist violation, evidence
  block, id reuse, verify FAIL). argparse-level usage errors are
  remapped to 1 so the three-code contract stays clean;
* global flags ``--config/--registry/--team/--actor`` work at BOTH the
  main and the sub-command position, with the same meaning (the
  sub-command position wins);
* note/evidence requirements come from the config-driven matrix
  (``statemachine.json``), not from argparse, so a config flip changes
  the contract without touching this file.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .evidence import EvidenceError, parse_evidence
from .machine import (MachineError, StateMachine, canonical_json,
                      load_deployment, load_state_machine)
from .storage import GitUnavailable, Registry, StorageError

PACKAGE_CONFIG_DIR = Path(__file__).resolve().parent / "config"
MUTATION_EDGES = ("register", "new-version", "activate", "deprecate",
                  "quarantine", "release", "archive")
EVIDENCE_EDGES = ("activate", "release")
# CLI face uses hyphens; event/edge names are machine keys (underscores,
# they become event types in the ledger).
EDGE_OF_COMMAND = {c: c.replace("-", "_") for c in MUTATION_EDGES}


class UsageError(Exception):
    """Usage/environment errors (exit code 1); message is two-element."""


class _ArgumentParser(argparse.ArgumentParser):
    """argparse exits 2 on usage errors, colliding with the mechanism-refusal
    code; remap every argparse usage error to the usage channel."""

    def error(self, message: str):  # noqa: D401 (argparse signature)
        raise UsageError(f"{message} — run 'python -m stratum --help' to "
                         "see the command face")


_GLOBAL_FLAGS = [
    ("--config", "config directory (statemachine/evidence/deployment JSON)"),
    ("--registry", "registry storage root (default from deployment.json)"),
    ("--team", "team slug; keyspaces are isolated per team"),
    ("--actor", "actor slug recorded in events and the git author"),
]


def build_parser() -> argparse.ArgumentParser:
    main_flags = argparse.ArgumentParser(add_help=False)
    for flag, label in _GLOBAL_FLAGS:
        main_flags.add_argument(flag, default=None,
                                help=f"{label} (main position)")
    sub_flags = argparse.ArgumentParser(add_help=False)
    for flag, label in _GLOBAL_FLAGS:
        # SUPPRESS default: absent at sub position -> the main-position
        # value survives; present -> the sub position wins (same meaning).
        sub_flags.add_argument(flag, default=argparse.SUPPRESS,
                               help=f"{label} (sub-command position)")

    parser = _ArgumentParser(
        prog="python -m stratum",
        description="Stratum — strategy version recorder: append-only "
                    "versions, whitelist lifecycle, git-backed determinism.",
        parents=[main_flags],
        epilog="exit codes: 0 success | 1 usage/environment | 2 mechanism "
               "refusal. stdout is canonical JSON; refusals go to stderr "
               "with a what+how message.")
    parser.add_argument("--version", action="version",
                        version=f"stratum {__version__}")
    sub = parser.add_subparsers(dest="command", required=True,
                                metavar="<command>")

    p = sub.add_parser("register", parents=[sub_flags],
                       help="create a strategy id in state draft (requires note)")
    p.add_argument("strategy_id")
    p.add_argument("--note", default=None,
                   help="why this strategy exists (required by the matrix)")

    p = sub.add_parser("new-version", parents=[sub_flags],
                       help="append an immutable content deposit (never rewrites)")
    p.add_argument("strategy_id")
    p.add_argument("--content", default=None, metavar="FILE",
                   help="file holding the version content (pinned by sha256)")
    p.add_argument("--note", default=None,
                   help="optional annotation for this version")

    p = sub.add_parser("activate", parents=[sub_flags],
                       help="registered -> active, requires pinned evidence")
    p.add_argument("strategy_id")
    p.add_argument("--evidence", default=None, metavar="JSON",
                   help="evidence object {uri, path, sha256, check_level}")

    p = sub.add_parser("deprecate", parents=[sub_flags],
                       help="active -> deprecated, requires note")
    p.add_argument("strategy_id")
    p.add_argument("--note", default=None,
                   help="why the strategy retires (required by the matrix)")

    p = sub.add_parser("quarantine", parents=[sub_flags],
                       help="suspend a registered/active strategy, requires note")
    p.add_argument("strategy_id")
    p.add_argument("--note", default=None,
                   help="why the strategy suspends (required by the matrix)")

    p = sub.add_parser("release", parents=[sub_flags],
                       help="quarantined -> pre-quarantine state, requires evidence")
    p.add_argument("strategy_id")
    p.add_argument("--evidence", default=None, metavar="JSON",
                   help="evidence object justifying the release")

    p = sub.add_parser("archive", parents=[sub_flags],
                       help="freeze into the terminal archived state (takes no evidence)")
    p.add_argument("strategy_id")

    p = sub.add_parser("show", parents=[sub_flags],
                       help="print one strategy as canonical JSON")
    p.add_argument("strategy_id")
    p.add_argument("--history", action="store_true",
                   help="attach the strategy's raw event list")

    p = sub.add_parser("list", parents=[sub_flags],
                       help="list one team's strategies (summary)")

    p = sub.add_parser("export", parents=[sub_flags],
                       help="read face: full authoritative snapshot")
    p.add_argument("--canonical", action="store_true",
                   help="emit the canonical snapshot (the only export face)")

    p = sub.add_parser("events", parents=[sub_flags],
                       help="read face: seq-monotonic event stream (JSONL)")

    p = sub.add_parser("verify", parents=[sub_flags],
                       help="full-repo self-check: chain/replay/blobs/"
                            "evidence/git nails/cleanliness")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        _dispatch(args)
    except UsageError as exc:
        print(f"stratum: {exc}", file=sys.stderr)
        return 1
    except GitUnavailable as exc:
        print(f"stratum: {exc}", file=sys.stderr)
        return 1
    except (MachineError, StorageError, EvidenceError) as exc:
        print(f"stratum: {exc}", file=sys.stderr)
        return 2
    return 0


def _merged(args: argparse.Namespace, name: str) -> Any:
    """Dual-position flag merge: the sub-command position wins."""
    return getattr(args, name, None)


def _emit(obj: Any) -> None:
    print(canonical_json(obj).decode("utf-8"))


def _require(value: Any, what: str, command: str) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise UsageError(
            f"command '{command}' requires {what} — pass it at either the "
            "main or the sub-command position (both work, sub wins)")
    return value


def _open_registry(args: argparse.Namespace) -> tuple[Registry, StateMachine, dict]:
    config_dir = Path(_merged(args, "config") or PACKAGE_CONFIG_DIR)
    machine = load_state_machine(config_dir)
    deployment = load_deployment(config_dir)
    root = _merged(args, "registry") or deployment["default_registry"]
    return Registry(Path(root), machine, deployment), machine, deployment


def _dispatch(args: argparse.Namespace) -> None:
    command = args.command
    if command == "verify":
        registry, _machine, _dep = _open_registry(args)
        _emit({"status": "GREEN", "checks": registry.verify()})
        return

    team = _require(_merged(args, "team"), "--team <slug>", command)
    registry, machine, deployment = _open_registry(args)

    if command in MUTATION_EDGES:
        actor = _require(_merged(args, "actor"), "--actor <slug>", command)
        _mutate(args, command, registry, machine, deployment, team, actor)
    elif command == "show":
        _emit(registry.show(args.strategy_id, team,
                            with_history=args.history))
    elif command == "list":
        _emit(registry.list(team))
    elif command == "export":
        if not args.canonical:
            raise UsageError(
                "export requires --canonical in v0.1 — the canonical full "
                "snapshot is the only export face")
        _emit(registry.team_snapshot(team))
    elif command == "events":
        for ev in registry.team_events(team):
            print(canonical_json(ev).decode("utf-8"))
    else:  # pragma: no cover - argparse makes this unreachable
        raise UsageError(f"unknown command '{command}' — see --help")


def _mutate(args: argparse.Namespace, command: str, registry: Registry,
            machine: StateMachine, deployment: dict, team: str,
            actor: str) -> None:
    kwargs: dict = {"strategy_id": args.strategy_id, "team": team,
                    "actor": actor}
    edge = EDGE_OF_COMMAND[command]
    if command == "register":
        kwargs["note"] = getattr(args, "note", None)
    elif command == "new-version":
        content = _require(args.content, "--content <file>", command)
        content_path = Path(content)
        if not content_path.is_file():
            raise UsageError(
                f"content file '{content}' does not exist — write the "
                "strategy definition first, then deposit it with new-version")
        kwargs["content_bytes"] = content_path.read_bytes()
        kwargs["content_note"] = getattr(args, "note", None)
    elif command in EVIDENCE_EDGES:
        # evidence=None flows into the matrix check, which raises the
        # mechanism refusal; parse only when something was supplied.
        kwargs["evidence"] = parse_evidence(
            getattr(args, "evidence", None),
            deployment["default_check_level"])
    else:
        kwargs["note"] = getattr(args, "note", None)
    _emit(registry.mutate(edge, **kwargs))
