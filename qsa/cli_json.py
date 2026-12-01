"""cli_json — the machine tool face (v0.3.0 Phase 4, dimension 10).

Six tools, every one a THIN JSON wrapper over an existing public
function (red line 2: zero new business logic):

* ``qsa_submit_order``     → :func:`qsa.cli.ask_core` (the ask double-write)
* ``qsa_order_status``     → Store row + liveboard order block
* ``qsa_watch_snapshot``   → :func:`qsa.liveboard.snapshot` (the Phase 3
  ``GET /snapshot`` hook, verbatim)
* ``qsa_recall_memory``    → Blackboard.search/entries + memreport.ratchet_check
* ``qsa_verify_candidate`` → :func:`qsa.verify.gate` (report-only, never
  self-repairs; ``ok=false`` is a legal, honest answer)
* ``qsa_watchdog_explain`` → :func:`qsa.watchdog.explain` (the plain-language
  verdict, rule template — deterministic)

Two faces, one core (the cli.py 收编 discipline): ``run_tool`` is the
single dispatcher the stdio MCP bridge (``qsa.mcp_bridge``) and the
console face share. The TOOLS constant table is the machine-readable
source of truth — ``tools/make_skill_md.py`` renders SKILL.md from it
so the two can never drift.

非实盘 boundary (red line 4): every tool description starts with the
``research-only:`` prefix constant; there is no broker/exchange
interface anywhere.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import verify
from .cli import ask_core

RESEARCH_ONLY = "research-only:"

#: the six tools — name / one-line description / JSON-Schema subset.
#: THE single source of truth for tools/list, SKILL.md, and docs.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "qsa_submit_order",
        "description": RESEARCH_ONLY + " turn one sentence of research "
                       "intent into an admitted research order "
                       "(planner compile + hash-chain book + store "
                       "double-write); the only write tool",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string",
                         "description": "one-sentence research intent"},
                "thresh": {"type": "number",
                           "description": "explicit admission bar overwrite"},
                "min_months": {"type": "integer",
                               "description": "explicit OOS window overwrite"},
                "universe": {"type": "string",
                             "description": "explicit universe name overwrite"},
            },
            "required": ["goal"],
        },
    },
    {
        "name": "qsa_order_status",
        "description": RESEARCH_ONLY + " one order's structured status: "
                       "store row, slot states, ledger tail, usage",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "root": {"type": "string",
                         "description": "work root (default: the bridge "
                                        "--root)"},
            },
            "required": ["order_id"],
        },
    },
    {
        "name": "qsa_watch_snapshot",
        "description": RESEARCH_ONLY + " the whole liveboard snapshot dict "
                       "(orders/roles/watchdog/usage) — byte-identical to "
                       "the SSE GET /snapshot face",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string"},
            },
            "required": [],
        },
    },
    {
        "name": "qsa_recall_memory",
        "description": RESEARCH_ONLY + " search the cross-session team "
                       "blackboard (lessons/decay/conventions) and replay "
                       "the tighten-only ratchet check",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string",
                         "description": "substring to search titles/bodies"},
                "kind": {"type": "string",
                         "description": "filter by entry kind"},
                "limit": {"type": "integer",
                          "description": "max entries returned (default 20)"},
            },
            "required": [],
        },
    },
    {
        "name": "qsa_verify_candidate",
        "description": RESEARCH_ONLY + " run the verify gate on an H/E card "
                       "pair against a snapshot dir; reports errors only, "
                       "never self-repairs (ok=false is a legal answer)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hypothesis": {"type": "string",
                               "description": "path to the H card"},
                "result": {"type": "string",
                           "description": "path to the E card"},
                "snapshot": {"type": "string",
                             "description": "path to the snapshot dir"},
                "registry": {"type": "string",
                             "description": "optional registry ledger path"},
                "settlement": {"type": "string",
                               "description": "optional settlement ledger "
                                              "path"},
            },
            "required": ["hypothesis", "result", "snapshot"],
        },
    },
    {
        "name": "qsa_watchdog_explain",
        "description": RESEARCH_ONLY + " plain-language verdict for one "
                       "order: status, recent scoring, spin check, "
                       "incidents (offline rule template)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "root": {"type": "string"},
            },
            "required": ["order_id"],
        },
    },
]

#: FIB classes the bare verify gate covers; +2/9/19 once a
#: registry/settlement ledger is supplied (verify.py docstring).
_FIB_BASE = "1,3,4,7,14,15"
_FIB_FULL = "1,3,4,7,14,15 + 2,9,19 (registry/settlement)"


def _resolve(root: Path, p: str) -> Path:
    """Tool string paths resolve against the bridge root (relative ones
    so an MCP host that only knows the root still works)."""
    path = Path(p)
    return path if path.is_absolute() else (root / path)


def tool_root(arguments: dict[str, Any], *, root: Path) -> Path:
    """Per-call root override; relative to the bridge root, never above
    it by magic — the caller's strings are taken at face value."""
    r = arguments.get("root")
    if not r:
        return root
    path = Path(r)
    return path if path.is_absolute() else (root / path)


# ------------------------------------------------------------- the tools
def _t_submit_order(arguments: dict[str, Any], *, root: Path) -> dict:
    goal = arguments.get("goal")
    if not goal or not isinstance(goal, str):
        raise ValueError("qsa_submit_order requires a non-empty 'goal' string")
    receipt = ask_core(root, str(goal),
                       thresh=arguments.get("thresh"),
                       min_months=arguments.get("min_months"),
                       universe=arguments.get("universe"))
    deduped = receipt.pop("deduped")
    crew = (f"{receipt['workers']} roles x {receipt['slots']} slots")
    return {"order_id": receipt["order_id"],
            "thread_id": receipt["thread_id"],
            "fingerprint": receipt["fingerprint"],
            "deduped": deduped,
            "crew": crew,
            "status": receipt["state"],
            "watch": "qsa watch / qsa board --port 8787"}


def _t_order_status(arguments: dict[str, Any], *, root: Path) -> dict:
    oid = arguments.get("order_id")
    if not oid or not isinstance(oid, str):
        raise ValueError("qsa_order_status requires an 'order_id' string")
    from . import liveboard
    from .store import Store
    r = tool_root(arguments, root=root)
    db = r / "qsa.db"
    store = Store(db) if db.exists() else None
    try:
        row = store.get_order(oid) if store else None
        lease = store.current_lease(oid) if store else None
    finally:
        if store is not None:
            store.close()
    summary: dict = {}
    if row and row.get("summary_json"):
        try:
            summary = json.loads(row["summary_json"])
        except json.JSONDecodeError:
            summary = {}
    # the liveboard block = the SSE face, reused verbatim (no second
    # implementation of the same read)
    block: dict = {}
    for b in liveboard.snapshot(r).get("orders", []):
        if b.get("order_id") == oid:
            block = b
            break
    return {"order_id": oid,
            "status": (row or {}).get("status")
                      or block.get("state") or "unknown",
            "summary": summary,
            "slots": block.get("slots") or summary.get("slots") or [],
            "events": block.get("events") or [],
            "verdict": block.get("verdict"),
            "lease": block.get("lease"),
            "usage": block.get("usage") or {"calls": 0, "layers": {}},
            "worktree": (lease or {}).get("worktree_path")
                        or summary.get("worktree")}


def _t_watch_snapshot(arguments: dict[str, Any], *, root: Path) -> dict:
    from . import liveboard
    return liveboard.snapshot(tool_root(arguments, root=root))


def _t_recall_memory(arguments: dict[str, Any], *, root: Path) -> dict:
    from .blackboard import Blackboard, bootstrapped
    from .memreport import ratchet_check
    r = tool_root(arguments, root=root)
    path = r / "blackboard.jsonl"
    if not path.exists():                 # bootstrapped() seeds real lessons
        board = bootstrapped(path)
    else:
        board = Blackboard(path)
    text = arguments.get("text")
    kind = arguments.get("kind")
    try:
        limit = int(arguments.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    entries = board.search(text) if text else board.entries(kind)
    if text and kind:                     # both filters: search then kind
        entries = [e for e in entries if e.get("kind") == kind]
    return {"entries": [
        {"index": board._entries.index(e), "kind": e.get("kind"),
         "title": e.get("title"), "body": e.get("body"),
         "status": e.get("status"), "tags": e.get("tags") or []}
        for e in entries[:max(limit, 0)]],
        "ratchet": ratchet_check(board)}


def _t_verify_candidate(arguments: dict[str, Any], *, root: Path) -> dict:
    for req in ("hypothesis", "result", "snapshot"):
        if not arguments.get(req):
            raise ValueError(f"qsa_verify_candidate requires '{req}'")
    h = _resolve(root, str(arguments["hypothesis"]))
    e = _resolve(root, str(arguments["result"]))
    snap = _resolve(root, str(arguments["snapshot"]))
    registry = arguments.get("registry")
    settlement = arguments.get("settlement")
    ok, errors = verify.gate(
        h, e, snap,
        registry_path=_resolve(root, str(registry)) if registry else None,
        settlement_path=_resolve(root, str(settlement)) if settlement else None)
    return {"ok": ok, "errors": errors,
            "fib_classes_covered": _FIB_FULL
            if (registry or settlement) else _FIB_BASE}


def _t_watchdog_explain(arguments: dict[str, Any], *, root: Path,
                        clock: Callable[[], float] | None = None,
                        ) -> dict:
    oid = arguments.get("order_id")
    if not oid or not isinstance(oid, str):
        raise ValueError("qsa_watchdog_explain requires an 'order_id' string")
    from .store import Store
    from . import watchdog
    r = tool_root(arguments, root=root)
    db = r / "qsa.db"
    store = Store(db) if db.exists() else None
    try:
        # gateway=False: the MCP face is deterministic (rule template);
        # the console face keeps its env-driven polish.
        return watchdog.explain(oid, r, store=store,
                                clock=clock or time.time, gateway=False)
    finally:
        if store is not None:
            store.close()


_DISPATCH = {
    "qsa_submit_order": _t_submit_order,
    "qsa_order_status": _t_order_status,
    "qsa_watch_snapshot": _t_watch_snapshot,
    "qsa_recall_memory": _t_recall_memory,
    "qsa_verify_candidate": _t_verify_candidate,
    "qsa_watchdog_explain": _t_watchdog_explain,
}


def run_tool(name: str, arguments: dict[str, Any], *, root,
             clock: Callable[[], float] | None = None) -> dict:
    """The single dispatcher (the MCP face's core). Unknown names raise
    KeyError — the bridge turns that into a protocol-level error, the
    console face prints it. ``clock`` feeds the explain face (tests
    inject a fixed one; the default is the wall clock)."""
    root = Path(root)
    if name == "qsa_watchdog_explain":
        return _DISPATCH[name](arguments, root=root,
                               clock=clock or time.time)
    return _DISPATCH[name](arguments, root=root)


def main(argv: "list[str] | None" = None) -> int:
    """Console face — the MCP face's human entry and test double:
    ``python -m qsa.cli_json list`` or
    ``python -m qsa.cli_json call qsa_watch_snapshot '{}'``."""
    ap = argparse.ArgumentParser(
        prog="qsa.cli_json",
        description="machine tool face (six tools, same core as the "
                    "stdio MCP bridge; research-only)")
    ap.add_argument("cmd", choices=["list", "call"],
                    help="list = tool catalogue JSON; call = run one tool")
    ap.add_argument("tool", nargs="?", default=None,
                    help="tool name (call)")
    ap.add_argument("arguments", nargs="?", default=None,
                    help="arguments as a JSON object string (call)")
    ap.add_argument("--root", default="work")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        print(json.dumps({"tools": TOOLS}, ensure_ascii=False, indent=1))
        return 0
    if not a.tool:
        print("[cli_json] call 需要工具名：python -m qsa.cli_json call "
              "<tool> '<json>'", file=sys.stderr)
        return 2
    try:
        arguments = json.loads(a.arguments or "{}")
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be a JSON object")
        out = run_tool(a.tool, arguments, root=Path(a.root))
    except KeyError:
        print(f"[cli_json] unknown tool {a.tool!r} — see "
              "python -m qsa.cli_json list", file=sys.stderr)
        return 2
    except Exception as exc:                     # noqa: BLE001 — report, exit 1
        print(f"[cli_json] {a.tool} failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
