"""mcp_bridge — the stdio JSON-RPC 2.0 minimal face (Phase 4 §1.1).

PURE STDLIB (red line 1): ``json`` + ``sys`` + ``argparse`` — there is
no ``mcp`` package and no third-party dependency anywhere (asserted by
tests that scan ``sys.modules``).

Protocol discipline:

* transport = newline-delimited JSON-RPC 2.0 over stdin/stdout;
  **stdout carries protocol frames ONLY** — every human-readable line
  goes to stderr, so a chatty tool can never corrupt a frame;
* exactly three methods: ``initialize`` (echo protocolVersion),
  ``tools/list`` (the TOOLS catalogue from cli_json — one constant,
  two consumers), ``tools/call`` (dispatch to ``cli_json.run_tool``;
  tool errors come back as ``isError: true`` results, never as a
  dropped connection);
* notifications (messages without an ``id``) are ACKed by silence —
  JSON-RPC semantics forbid a response; unknown methods with an id
  answer ``-32601`` (``ping`` included: the minimal face has no ping
  and hosts tolerate that);
* stateless: no session, no tokens; ``--root`` (default ``work``) is
  the only configuration, injected once at startup.

非实盘 boundary (red line 4): every tool description in tools/list
starts with the ``research-only:`` prefix; none of the six tools
touches a broker or exchange.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

PROTOCOL_VERSION_DEFAULT = "2024-11-05"
SERVER_NAME = "qsa-mcp-bridge"

# JSON-RPC 2.0 error codes (spec: https://www.jsonrpc.org/specification)
_PARSE_ERROR = -32700
_METHOD_NOT_FOUND = -32601
_INVALID_REQUEST = -32600


def _wire(obj: Any) -> str:
    """One protocol frame: compact, key-sorted, newline-terminated —
    the byte-stable face the golden tests pin."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"


def _result(msg_id: Any, result: Any) -> str:
    return _wire({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _error(msg_id: Any, code: int, message: str) -> str:
    return _wire({"jsonrpc": "2.0", "id": msg_id,
                  "error": {"code": code, "message": message}})


def _server_info() -> dict:
    import qsa
    return {"name": SERVER_NAME, "version": qsa.__version__}


def handle_message(msg: dict, *, root, clock=None,
                   out=sys.stdout) -> "str | None":
    """Route one decoded message. Returns the wire frame to write, or
    None for a notification (ACKed by silence). ``root``/``clock`` are
    injected (deterministic tests pass a tmp root and a fixed clock)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" \
            or not isinstance(msg.get("method"), str):
        return _error(msg.get("id") if isinstance(msg, dict) else None,
                      _INVALID_REQUEST, "not a JSON-RPC 2.0 request")
    method = msg["method"]
    msg_id = msg.get("id")
    if msg_id is None:                    # notification: ACK = silence
        return None
    if method == "initialize":
        req = msg.get("params") or {}
        if not isinstance(req, dict):
            req = {}
        return _result(msg_id, {
            "protocolVersion": req.get("protocolVersion",
                                       PROTOCOL_VERSION_DEFAULT),
            "capabilities": {"tools": {}},
            "serverInfo": _server_info()})
    if method == "tools/list":
        from .cli_json import TOOLS
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        from .cli_json import run_tool
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return _result(msg_id, {
                "content": [{"type": "text",
                             "text": "tools/call params must be an object"}],
                "isError": True})
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            out_dict = run_tool(name, arguments, root=root, clock=clock)
        except KeyError:
            out_dict = {"error": f"unknown tool {name!r} — call tools/list "
                                 "for the catalogue"}
        except Exception as exc:         # noqa: BLE001 — report, don't drop
            out_dict = {"error": f"{type(exc).__name__}: {exc}"}
        return _result(msg_id, {
            "content": [{"type": "text",
                         "text": json.dumps(out_dict, ensure_ascii=False,
                                            sort_keys=True)}],
            "isError": "error" in out_dict})
    return _error(msg_id, _METHOD_NOT_FOUND,
                  f"method not found: {method} (minimal face: "
                  "initialize / tools/list / tools/call)")


def serve(stdin=sys.stdin, out=sys.stdout, *, root="work", clock=None) -> int:
    """The stdio loop: one JSON-RPC message per line until EOF. All
    non-protocol output belongs on stderr (callers' responsibility —
    this loop writes stdout exclusively through :func:`_wire`)."""
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            out.write(_error(None, _PARSE_ERROR, f"parse error: {exc}"))
            out.flush()
            continue
        frame = handle_message(msg, root=root, clock=clock, out=out)
        if frame is not None:
            out.write(frame)
            out.flush()
    return 0


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(
        prog="qsa.mcp_bridge",
        description="stdio JSON-RPC 2.0 minimal MCP bridge (six tools, "
                    "pure stdlib; research-only)")
    ap.add_argument("--root", default="work",
                    help="work root the tools read (default: ./work)")
    a = ap.parse_args(argv)
    print(f"[mcp_bridge] serving tools over stdio; root={a.root}",
          file=sys.stderr)                # human output stays on stderr
    return serve(sys.stdin, sys.stdout, root=a.root)


if __name__ == "__main__":
    raise SystemExit(main())
