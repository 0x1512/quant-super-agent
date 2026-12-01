"""liveboard — the realtime observation layer (Phase 3 §2, dimension 4).

The board/panel/watch trio stay untouched (design §2.4: four orthogonal
pieces — liveboard is the ADDED realtime layer, read-only, zero writes).
Three pure data/render functions plus a thin localhost service:

* :func:`snapshot` — one read-only dict assembled from the STRUCTURED
  faces only (E-2 discipline: kind + columns, never string scraping):
  orders.jsonl state counts, the store's worker_leases +
  orders.summary_json (the Phase 2 §1.7 fenced machine-readable face),
  the worktree results.tsv tail (parsed by evoloop.ResultsLedger),
  incident ledgers (kind counts + tail), and the usage ledger sums.
* :func:`render_ansi` — dark high-contrast TUI frame; ``color=False``
  (or a non-TTY stdout, wired by cli.watch) is the deterministic
  golden-test face.
* :func:`render_html` — single dark page, zero JS, zero external
  links; palette hexes are the SAME tokens as factorcard.DARK_CSS
  (同源色板, OQ-7 default口径).
* :func:`serve` — stdlib ThreadingHTTPServer bound to 127.0.0.1:
  ``GET /`` the page, ``GET /stream`` text/event-stream (a frame is
  pushed only when the snapshot hash CHANGES — zero churn, zero
  traffic), ``GET /snapshot`` the JSON machine face (the Phase 4
  ``cli_json.qsa_watch_snapshot`` hook).

非实盘 boundary (red line 4): this is an observation surface; it
writes nothing anywhere.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from . import roles
from . import usage as usage_mod
from .evoloop import ResultsLedger
from .orders import OrderBook
from .store import Store

__all__ = ["SEVERE_KINDS", "ROLE_DISPLAY", "EVENT_TAIL", "INCIDENT_TAIL",
           "snapshot", "render_ansi", "render_html", "serve", "main"]

#: OQ-5 default (card 2026N0005): the incident attributions that turn
#: the watchdog lamp red. lease_lost is NOT severe (routine self-heal —
#: the patrol's takeover is the designed path); it shows as a lamp-less
#: incident row only.
SEVERE_KINDS = frozenset(
    {"fib_tamper", "illegal_transition", "budget_exceeded"})

#: roles.py machine name → display name (the four named roles, verbatim
#: constant, same mapping the console face prints).
ROLE_DISPLAY = {"data": "DataEngineer", "factor": "FactorAnalyst",
                "risk": "RiskOfficer", "manager": "ResearchManager"}

EVENT_TAIL = 5                    # results.tsv rows shown per order
INCIDENT_TAIL = 12                # incident rows in the tail window
WORKTREE_DIRNAME = "worktrees"    # worker.WORKTREE_DIRNAME (same layout)


# ------------------------------------------------------------------ data
def _incidents(root: Path) -> list[dict]:
    """Every incident row from both ledgers, oldest first. Structured
    rows only (JSON decode failures are skipped — a torn tail line is
    never an incident)."""
    rows: list[dict] = []
    for rel in ("watchdog/incidents.jsonl", "daemon/incidents.jsonl"):
        p = root / rel
        if not p.exists():
            continue
        for ln in p.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                row = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _order_block(root: Path, oid: str, state: str, hypothesis: str,
                 store: "Store | None", event_tail: int) -> dict:
    """One order's live cell: fenced summary + lease + ledger tail +
    usage sum. Every field structured; gaps stay None/empty."""
    block: dict = {"order_id": oid, "state": state,
                   "hypothesis": (hypothesis or "")[:60],
                   "round": None, "best_score": None, "slots": [],
                   "budget": None, "verdict": None, "lease": None,
                   "events": [], "usage": {"calls": 0, "layers": {}}}
    if store is not None:
        row = store.get_order(oid)
        if row and row.get("summary_json"):
            try:
                summ = json.loads(row["summary_json"])
            except json.JSONDecodeError:
                summ = {}
            block["round"] = summ.get("round")
            block["best_score"] = summ.get("best_score")
            block["slots"] = summ.get("slots") or []
            block["budget"] = summ.get("budget")
            block["verdict"] = summ.get("verdict")
        for lease in store.list_leases():
            if lease["order_id"] == oid:
                block["lease"] = {"worker_id": lease["worker_id"],
                                  "fencing_token": lease["fencing_token"],
                                  "expires_at": lease["expires_at"]}
    tsv = root / WORKTREE_DIRNAME / oid / "results.tsv"
    if tsv.exists():
        try:
            rows = ResultsLedger(tsv).raw_rows()
        except Exception:
            rows = []
        block["events"] = [
            {"round": r.get("round"), "slot": r.get("slot"),
             "event": r.get("event"), "score": r.get("score"),
             "note": (r.get("note") or "")[:40]}
            for r in rows[-event_tail:]]
    usage_p = root / WORKTREE_DIRNAME / oid / "work" / "usage.jsonl"
    if usage_p.exists():
        block["usage"] = usage_mod.sum_usage(usage_p)
    return block


def snapshot(root: "str | Path", *, event_tail: int = EVENT_TAIL,
             incident_tail: int = INCIDENT_TAIL) -> dict:
    """The read-only data face (§2.1). Pure function of the root
    directory's files — same files in, same dict out."""
    root = Path(root)
    counts: dict[str, int] = {}
    orders: list[dict] = []
    book_p = root / "orders.jsonl"
    if book_p.exists():
        book = OrderBook(book_p)
        counts = book.summary()
        store = Store(root / "qsa.db") if (root / "qsa.db").exists() \
            else None
        try:
            for oid in sorted(book.orders):
                o = book.orders[oid]
                orders.append(_order_block(root, oid, o["state"],
                                           o.get("hypothesis", ""),
                                           store, event_tail))
        finally:
            if store is not None:
                store.close()
    incidents = _incidents(root)
    tail = incidents[-incident_tail:]
    counts_kind: dict[str, int] = {}
    for row in incidents:
        kind = str(row.get("attribution") or row.get("kind") or "unknown")
        counts_kind[kind] = counts_kind.get(kind, 0) + 1
    severe_in_tail = sorted(
        {str(r.get("attribution") or r.get("kind"))
         for r in tail
         if str(r.get("attribution") or r.get("kind")) in SEVERE_KINDS})
    total_usage = {"calls": 0, "layers": {}}
    for b in orders:
        total_usage["calls"] += b["usage"].get("calls", 0)
        for layer, bucket in (b["usage"].get("layers") or {}).items():
            dst = total_usage["layers"].setdefault(
                layer, {"calls": 0, "prompt_tokens": 0,
                        "completion_tokens": 0, "total_tokens": 0})
            dst["calls"] += bucket.get("calls", 0)
            for f in ("prompt_tokens", "completion_tokens", "total_tokens"):
                dst[f] += bucket.get(f) or 0
    return {"root": str(root),
            "orders_count": counts,
            "orders": orders,
            "roles": [ROLE_DISPLAY.get(r, r) for r in roles.DEFAULT_ROLES],
            "watchdog": {"counts": counts_kind,
                         "tail": [{"task": r.get("task") or r.get("order_id"),
                                   "attribution": r.get("attribution")
                                   or r.get("kind"),
                                   "ts": r.get("ts")} for r in tail],
                         "severe_in_tail": severe_in_tail,
                         "green": not severe_in_tail},
            "usage": total_usage}


def snapshot_hash(snap: dict) -> str:
    """Stable content hash — the SSE push condition (push only on
    change)."""
    canon = json.dumps(snap, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- ansi
def _c(text: str, code: str, color: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if color and text else text


def render_ansi(snap: dict, *, color: bool = True) -> str:
    """The TUI frame (§2.2). Deterministic given (snap, color); the
    no-color face is the golden-test surface."""
    lines: list[str] = []
    counts = snap.get("orders_count") or {}
    running = counts.get("running", 0)
    budget_live = [b for b in snap.get("orders", [])
                   if b.get("budget")]
    calls = (snap.get("usage") or {}).get("calls", 0)
    wd = snap.get("watchdog") or {}
    lamp = _c("● 绿", "32", color) if wd.get("green") \
        else _c("● 红", "31", color)
    head = (f"liveboard · 在跑 {running} · LLM 调用 {calls}"
            f" · watchdog {lamp}"
            + (f" · 预算块 {len(budget_live)}" if budget_live else ""))
    lines.append(_c(head, "1;36", color))
    lines.append(_c("─" * 62, "2", color))
    for b in snap.get("orders", []):
        lease = b.get("lease")
        holder = (f"租约 {lease['worker_id']}#={lease['fencing_token']}"
                  if lease else "无租约")
        verdict = b.get("verdict")
        title = (f"[{b['order_id']}] {b['state']}"
                 + (f" · {verdict}" if verdict else "")
                 + f" · r{b.get('round') or 0}"
                 + (f" · best {b['best_score']:.4g}"
                    if isinstance(b.get("best_score"), (int, float))
                    else "")
                 + f" · {holder}")
        lines.append(_c(title, "1", color))
        lines.append("  角色 " + "、".join(snap.get("roles", [])))
        for s in b.get("slots", []):
            fam = s.get("family", "-")
            score = s.get("best_score")
            score_s = f"{score:.4g}" if isinstance(score, (int, float)) \
                else "-"
            lines.append(
                f"  槽{s.get('slot_id')} {fam:<12} "
                f"lineage {s.get('lineage', 0)} "
                f"自愈 {s.get('repairs_used', 0)} "
                f"stall {s.get('stall_count', 0)} "
                f"{s.get('status', '-')} {score_s}")
        for ev in b.get("events", []):
            score = ev.get("score")
            score_s = f"{score:.4g}" if isinstance(score, (int, float)) \
                else "-"
            lines.append(
                f"  · r{ev.get('round')} s{ev.get('slot')} "
                f"{ev.get('event')} {score_s} {ev.get('note', '')}".rstrip())
    if not snap.get("orders"):
        lines.append("（无订单——qsa ask \"<一句话>\" 开一张）")
    inc_tail = wd.get("tail") or []
    if inc_tail:
        lines.append(_c(f"事件窗 {len(inc_tail)} 条"
                        + (f" · SEVERE: {','.join(wd['severe_in_tail'])}"
                           if wd.get("severe_in_tail") else " · 无 SEVERE"),
                        "33" if wd.get("severe_in_tail") else "2", color))
        for r in inc_tail[-5:]:
            lines.append(f"  ! {r.get('ts', '-')} "
                         f"{r.get('attribution')} {r.get('task')}")
    return "\n".join(lines)


# ---------------------------------------------------------------- html
#: 同源色板 — the SAME ten hex tokens as factorcard.DARK_CSS (v6 token
#: system). Zero JS, zero external references: the SSE face is an
#: <event-source>-free plain page that a meta-refresh or the /stream
#: endpoint drives from OUTSIDE the document.
LIVE_CSS = """
:root{--bg:#0B0E14;--panel:#141923;--panel-2:#10151D;
--up:#34C186;--down:#D0695A;--gold:#E0B04B;
--ink-1:#DCE3EC;--ink-2:#8B98A9;--ink-3:#7C8A9B;
--line:rgba(255,255,255,.06);
--mono:ui-monospace,'JetBrains Mono',Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink-1);
font:14px/1.7 -apple-system,'Segoe UI','PingFang SC',sans-serif;
font-feature-settings:'tnum' 1}
main{max-width:960px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}
.sub{color:var(--ink-2);font-size:12px}
.topbar{display:flex;gap:14px;flex-wrap:wrap;align-items:baseline;
background:var(--panel);border:1px solid var(--line);border-radius:8px;
padding:10px 14px;margin:14px 0}
.lamp{font-weight:600}
.lamp.green{color:var(--up)}.lamp.red{color:var(--down)}
.card{background:var(--panel);border:1px solid var(--line);
border-radius:8px;padding:12px 14px;margin:12px 0}
.card h2{font-size:14px;margin:0 0 6px}
.card .verdict-verified{color:var(--up)}
.card .verdict-honest-negative{color:var(--gold)}
table{border-collapse:collapse;width:100%;font-family:var(--mono);
font-size:12px}
td,th{border-top:1px solid var(--line);padding:3px 8px;text-align:left}
th{color:var(--ink-2);font-weight:500}
.ev{color:var(--ink-2)}
.lease{color:var(--gold)}
.badge{display:inline-block;border:1px solid var(--line);
border-radius:5px;padding:1px 8px;font-size:12px;color:var(--ink-2)}
footer{color:var(--ink-3);font-size:10px;margin-top:18px}
"""


def _esc(text) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def render_html(snap: dict) -> str:
    """The single dark page (§2.2). Zero ``<script``; zero external
    http(s) references — deterministic bytes given the snapshot."""
    wd = snap.get("watchdog") or {}
    lamp_cls = "green" if wd.get("green") else "red"
    lamp_txt = "绿灯" if wd.get("green") else "红灯"
    counts = snap.get("orders_count") or {}
    usage = snap.get("usage") or {}
    parts: list[str] = [
        "<!doctype html><html lang=\"zh\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        "<title>liveboard · quant-super-agent</title>",
        f"<style>{LIVE_CSS}</style></head><body><main>",
        "<h1>liveboard</h1>",
        "<div class=\"sub\">研究订单实时看板 · 非实盘 · 本机观测面</div>",
        "<div class=\"topbar\">",
        f"<span>在跑 <b>{counts.get('running', 0)}</b></span>",
        f"<span>订单 "
        + " ".join(f"{k}:{v}" for k, v in sorted(counts.items()))
        + "</span>",
        f"<span>LLM 调用 <b>{usage.get('calls', 0)}</b></span>",
        f"<span class=\"lamp {lamp_cls}\">watchdog {lamp_txt}</span>",
        "</div>"]
    for b in snap.get("orders", []):
        verdict = b.get("verdict")
        v_html = (f"<span class=\"verdict-{_esc(verdict)}\">"
                  f"{_esc(verdict)}</span>" if verdict else "")
        lease = b.get("lease")
        lease_html = (f"<span class=\"lease\">租约 {_esc(lease['worker_id'])}"
                      f"#={lease['fencing_token']}</span>" if lease
                      else "<span class=\"badge\">无租约</span>")
        parts.append(f"<div class=\"card\"><h2>#{_esc(b['order_id'])} "
                     f"{_esc(b['state'])} {v_html} {lease_html}</h2>")
        parts.append(f"<div class=\"ev\">{_esc(b['hypothesis'])}</div>")
        if b.get("slots"):
            parts.append("<table><tr><th>槽</th><th>方向</th><th>lineage"
                         "</th><th>自愈</th><th>stall</th><th>状态</th>"
                         "<th>best</th></tr>")
            for s in b["slots"]:
                score = s.get("best_score")
                score_s = f"{score:.4g}" if isinstance(score, (int, float)) \
                    else "-"
                parts.append(
                    f"<tr><td>{_esc(s.get('slot_id'))}</td>"
                    f"<td>{_esc(s.get('family'))}</td>"
                    f"<td>{_esc(s.get('lineage', 0))}</td>"
                    f"<td>{_esc(s.get('repairs_used', 0))}</td>"
                    f"<td>{_esc(s.get('stall_count', 0))}</td>"
                    f"<td>{_esc(s.get('status'))}</td>"
                    f"<td>{score_s}</td></tr>")
            parts.append("</table>")
        if b.get("events"):
            parts.append("<div class=\"ev\">最新事件：</div>")
            parts.append("<table>")
            for ev in b["events"]:
                score = ev.get("score")
                score_s = f"{score:.4g}" if isinstance(score, (int, float)) \
                    else "-"
                parts.append(
                    f"<tr><td>r{_esc(ev.get('round'))}</td>"
                    f"<td>s{_esc(ev.get('slot'))}</td>"
                    f"<td>{_esc(ev.get('event'))}</td>"
                    f"<td>{score_s}</td>"
                    f"<td>{_esc(ev.get('note'))}</td></tr>")
            parts.append("</table>")
        parts.append("</div>")
    if not snap.get("orders"):
        parts.append("<div class=\"card\">（无订单——qsa ask \"<一句话>\" "
                     "开一张）</div>")
    if wd.get("severe_in_tail"):
        parts.append("<div class=\"card\"><h2 class=\"lamp red\">SEVERE "
                     + _esc(",".join(wd["severe_in_tail"]))
                     + "</h2></div>")
    parts.append("<footer>liveboard · 只读零写 · GET /stream=事件流 · "
                 "GET /snapshot=JSON 机读面</footer></main></body></html>")
    return "\n".join(parts)


# ---------------------------------------------------------------- serve
def serve(root: "str | Path", port: int = 8787, poll_s: float = 1.0,
          clock: "Callable[[], float] | None" = None) -> None:
    """The localhost service (§2.3). ``GET /`` the page, ``GET /stream``
    SSE (push only when the snapshot hash changes), ``GET /snapshot``
    the JSON face. Bound to 127.0.0.1 — never the LAN."""
    root = Path(root)
    now = clock or time.time

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):        # silence per-request stderr
            pass

        def _send(self, code, ctype, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:         # noqa: N802 (stdlib API)
            path = self.path.split("?", 1)[0]
            if path == "/":
                page = render_html(snapshot(root)).encode("utf-8")
                self._send(200, "text/html; charset=utf-8", page)
            elif path == "/snapshot":
                body = json.dumps(snapshot(root), ensure_ascii=False,
                                  sort_keys=True).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                last = None
                try:
                    while True:
                        snap = snapshot(root)
                        h = snapshot_hash(snap)
                        if h != last:
                            last = h
                            frame = json.dumps(snap, ensure_ascii=False,
                                               sort_keys=True)
                            self.wfile.write(
                                f"data: {frame}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        time.sleep(poll_s)
                except (ConnectionError, BrokenPipeError):
                    return
            else:
                self._send(404, "text/plain; charset=utf-8",
                           b"not found\n")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print(f"[liveboard] http://127.0.0.1:{port}/  (Ctrl-C 停)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: "list[str] | None" = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="python -m qsa.liveboard",
        description="realtime liveboard: TUI one-shot or localhost SSE")
    ap.add_argument("--root", default="work")
    ap.add_argument("--once", action="store_true",
                    help="print one ANSI frame and exit (no server)")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--poll-s", type=float, default=1.0)
    a = ap.parse_args(argv)
    if a.once:
        print(render_ansi(snapshot(Path(a.root)),
                          color=not a.no_color and sys.stdout.isatty()))
        return 0
    serve(Path(a.root), port=a.port, poll_s=a.poll_s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
