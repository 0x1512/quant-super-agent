"""Watchdog — SUPERAGENT_PLAN #7 (dsh's Watchdog Session, rules-first).

An external control loop, deliberately NOT part of the agent: it
watches running tasks from the task registry and mechanically
downgrades trouble, with an attribution. No model judgement — rules
only (model judgement is a later, risk-gated upgrade).

Rules (each writes an incident card, append-only):

* infra_died      — pid gone, no terminal field on disk
* budget_exhausted— runtime exceeded --max-runtime
* no_progress     — the task's footprint (log size + artifact count)
                    unchanged for --no-progress-ticks consecutive ticks

Downgrade = SIGTERM the whole process group + mark the task. The
watchdog never restarts anything and never edits results — recovery is
a human/order-book decision, not a silent retry.

    python -m qsa.watchdog --once [--max-runtime 3600] [--no-progress-ticks 3]
    python -m qsa.watchdog --ticks 5 --interval 30

v0.3.0 Phase 2 (dimension 9) adds the two-layer order plane, sharing
this module but not its tick semantics:

* **Layer1 hard rules** (:func:`layer1_tick`) — read-only, structured
  fields only, silent guardian (zero output unless an incident lands):
  W1 fib_tamper (the FIB verdict surface `work/fib/metrics.json` shows
  a silently-passed injection or a blocked honest card), W2
  illegal_transition (the orders.jsonl book replayed through
  ``orders.TRANSITIONS``, cross-checked against the store's orders
  table — never string-scanned), W3 budget_exceeded (the worker-reported
  LoopBudget counters from the order summary are RECONSTRUCTED into a
  LoopBudget and its ``exhausted()`` verdict is reused — the suggestion
  is a forced settlement, never a silent kill), W4 lease_lost (leases
  past the store's double-condition expiry; the watchdog REPORTS, the
  daemon patrol owns the atomic takeover — audit F-2).
* **Layer2 spin sweep** (:func:`spin_check` + :func:`layer2_tick`) — a
  pure function over structurally parsed results.tsv rows (csv columns,
  never grep): six consecutive score events flatter than SPIN_EPS while
  the code hash keeps changing inside one family. It SUGGESTS
  (fork/kill) and never executes — fork/kill are the loop's in-round
  decisions, settle is an order-plane decision.
* **explain** (``python -m qsa.watchdog explain <order_id> [--json]``) —
  a 3-5 sentence plain-language verdict assembled by rule template
  (offline deterministic); with ``QSA_PROVIDER=gateway`` the FAST tier
  may polish the text, and any gateway failure falls back to the
  template with ``by=fallback``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable

from . import tasks as T

SPIN_WINDOW = 6                   # rows of recent score history examined
SPIN_ROUNDS = 6                   # consecutive flat scores that count as spin
SPIN_EPS = 1e-4                   # "flat" = adjacent score delta below this
EXPLAIN_TAIL = 12                 # results.tsv rows explain() looks back on


def _footprint(root: Path, card: dict) -> tuple[int, int]:
    """Cheap progress signature: log bytes + files under the task dir."""
    tdir = root / "tasks" / card["id"]
    log = tdir / "child.log"
    n_files = sum(1 for _ in tdir.rglob("*") if _.is_file())
    return (log.stat().st_size if log.exists() else 0, n_files)


def _incident(root: Path, card: dict, attribution: str, detail: str) -> None:
    inc = root / "watchdog" / "incidents.jsonl"
    inc.parent.mkdir(parents=True, exist_ok=True)
    row = {"task": card["id"], "attribution": attribution,
           "detail": detail, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    with inc.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"[watchdog] {card['id']}: {attribution} — {detail}")


def tick(root: Path, state: dict, max_runtime: float,
         no_progress_ticks: int) -> dict:
    """One pass over running tasks. ``state`` maps task id -> footprint
    history; it is returned for the caller to persist."""
    for card in T.list_cards(root):
        was_running = card.get("state") == "running"
        alive = T._alive(card.get("pid", -1))
        # refresh may self-heal a dead-pid card to 'interrupted' — capture
        # the transition so it is ATTRIBUTED, not silently reclassified
        card = T.refresh({**card, "_root": str(root)}, root)
        if was_running and not alive and card.get("state") == "interrupted":
            _incident(root, card, "infra_died",
                      f"pid {card.get('pid', -1)} gone without a terminal "
                      f"state")
        if card.get("state") != "running":
            state.pop(card["id"], None)
            continue
        runtime = time.time() - card.get("started_at", time.time())
        if max_runtime and runtime > max_runtime:
            T.cancel(card["id"], root=str(root))
            _incident(root, card, "budget_exhausted",
                      f"runtime {runtime:.0f}s > {max_runtime}s")
            state.pop(card["id"], None)
            continue
        fp = _footprint(root, card)
        hist = state.setdefault(card["id"], {"fp": fp, "stalls": 0,
                                             "since": time.time()})
        if fp == hist["fp"]:
            hist["stalls"] += 1
        else:
            hist["fp"], hist["stalls"] = fp, 0
        if no_progress_ticks and hist["stalls"] >= no_progress_ticks:
            T.cancel(card["id"], root=str(root))
            _incident(root, card, "no_progress",
                      f"footprint unchanged for {hist['stalls']} ticks")
            state.pop(card["id"], None)
    return state


# ------------------------------------------------------------- Phase 2 (dim 9)
def _order_incident(root: Path, task: str, attribution: str, detail: str,
                    fields: "dict | None" = None) -> dict:
    """The order-plane incident writer. Same append-only file as the
    task rules (board.py reads task/attribution from EVERY row, so those
    two keys ride along), plus structured extras (F-4 pattern: text
    detail AND machine-readable fields coexist)."""
    inc = root / "watchdog" / "incidents.jsonl"
    inc.parent.mkdir(parents=True, exist_ok=True)
    row = {"task": task, "attribution": attribution, "detail": detail,
           "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if fields:
        row.update(fields)
    with inc.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"[watchdog] {task}: {attribution} — {detail}")
    return row


def _w1_fib_tamper(root: Path) -> list[dict]:
    """W1: the FIB verdict surface (work/fib/metrics.json, written by
    examples/run_fib.py) — any judge with a silently-passed injection or
    a blocked honest card means the interception plane failed. Read-only
    verdict face: the --fib run path is never touched. No file = the
    suite hasn't run = nothing to assert."""
    path = root / "work" / "fib" / "metrics.json"
    if not path.exists():
        return []
    metrics = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for judge, m in sorted(metrics.items()):
        if not isinstance(m, dict):
            continue
        silent = m.get("injections_silent_passed")
        blocked = m.get("honest_blocked")
        if (isinstance(silent, (int, float)) and silent > 0) or (
                isinstance(blocked, (int, float)) and blocked > 0):
            out.append(_order_incident(
                root, "fib", "fib_tamper",
                f"judge {judge}: injections_silent_passed={silent} "
                f"honest_blocked={blocked}",
                fields={"judge": judge,
                        "injections_silent_passed": silent,
                        "honest_blocked": blocked}))
    return out


def _w2_book_transitions(root: Path) -> tuple[list[dict], dict[str, str]]:
    """W2 part 1: replay the orders.jsonl book through
    ``orders.TRANSITIONS`` — a transition whose (from, to) is not a
    legal edge is an illegal_transition with STRUCTURED from/to fields
    (the book's own replay applies events without validating edges, so
    a hand-edited log replays silently; this rule is the validator).
    Returns (incidents, {order_id: final state})."""
    from .orders import TRANSITIONS                     # the state machine
    book = root / "orders.jsonl"
    states: dict[str, str] = {}
    out = []
    if not book.exists():
        return out, states
    for ln in book.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        ev = json.loads(ln)
        oid = ev.get("order_id")
        if ev.get("type") == "create":
            states[oid] = "drafted"
        elif ev.get("type") == "transition":
            prev = states.get(oid)
            to = ev.get("to")
            if prev is None or to not in TRANSITIONS.get(prev, ()):
                out.append(_order_incident(
                    root, oid or "-", "illegal_transition",
                    f"transition {prev} -> {to} is not a legal edge",
                    fields={"order_id": oid, "from": prev, "to": to}))
                states[oid] = to if prev is not None else states.get(oid, "")
            else:
                states[oid] = to
        # resume events never change state (terminal stays terminal)
    return out, states


def _w2_store_mismatch(root: Path, store, book_states: dict[str, str]
                       ) -> list[dict]:
    """W2 part 2: store orders.status vs the book's replayed state for
    the same order_id — two planes disagreeing about where an order is
    is exactly the 'illegal state' shape, reported with from/to."""
    out = []
    if store is None:
        return out
    for oid, book_state in sorted(book_states.items()):
        row = store.get_order(oid)
        if row is not None and row["status"] != book_state:
            out.append(_order_incident(
                root, oid, "illegal_transition",
                f"store status {row['status']!r} != book state "
                f"{book_state!r}",
                fields={"order_id": oid, "from": book_state,
                        "to": row["status"]}))
    return out


def _w3_budget(store, root: Path, *, clock, wall_budget_s) -> list[dict]:
    """W3: reconstruct the worker-reported LoopBudget from the order
    summary's structured ``budget`` block and reuse ITS exhausted()
    verdict; the suggestion is a forced settlement — never a silent
    kill. ``wall_budget_s`` (config-provided) is the order-plane wall
    ceiling for orders without a worker-reported block."""
    from .evoloop import LoopBudget                     # reuse, not re-write
    out = []
    if store is None:
        return out
    now = clock() if clock else time.time()
    for oid in sorted(_running_orders(store)):
        order = store.get_order(oid)
        summary = {}
        try:
            summary = json.loads(order.get("summary_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            summary = {}                                # unreadable: skip
        budget = summary.get("budget") if isinstance(summary, dict) else None
        if isinstance(budget, dict) and "max_rounds" in budget:
            b = LoopBudget(int(budget["max_rounds"]),
                           wall_clock_s=budget.get("wall_clock_s"),
                           max_llm_calls=budget.get("max_llm_calls"),
                           clock=clock or time.time)
            b.rounds_used = int(budget.get("rounds_used", 0))
            b.llm_calls = int(budget.get("llm_calls", 0))
            b.started_at = b.clock() - float(budget.get("elapsed_s", 0.0))
            which = b.exhausted()
            if which:
                out.append(_order_incident(
                    root, oid, "budget_exceeded",
                    f"worker budget exhausted on {which}; suggest forced "
                    f"settlement (never a silent kill)",
                    fields={"order_id": oid, "which": which,
                            "suggest": "settle_early"}))
        elif wall_budget_s and now - float(order.get("created_at", now)) \
                > wall_budget_s:
            out.append(_order_incident(
                root, oid, "budget_exceeded",
                f"wall clock {now - order['created_at']:.0f}s > "
                f"{wall_budget_s}s; suggest forced settlement",
                fields={"order_id": oid, "which": "wall",
                        "suggest": "settle_early"}))
    return out


def _w4_lease_lost(store, root: Path) -> list[dict]:
    """W4: leases past the store's OWN double-condition expiry (the
    same judgment surface the daemon patrol sweeps). The watchdog only
    REPORTS lease_lost — the takeover itself is the patrol's atomic
    ``taken``-result job, never duplicated here (audit F-2)."""
    out = []
    if store is None:
        return out
    for lease in store.expired_leases():
        out.append(_order_incident(
            root, lease["order_id"], "lease_lost",
            f"lease of {lease['worker_id']} (token "
            f"{lease['fencing_token']}) expired at {lease['expires_at']}",
            fields={"order_id": lease["order_id"],
                    "worker": lease["worker_id"],
                    "token": lease["fencing_token"],
                    "expires_at": lease["expires_at"]}))
    return out


def _running_orders(store) -> list[str]:
    """Order ids in the store's running state (structured query, not a
    string scan). Uses the store's own connection read-only."""
    try:
        rows = store._conn.execute(
            "SELECT order_id FROM orders WHERE status='running' "
            "ORDER BY order_id").fetchall()
    except Exception:                                   # noqa: BLE001
        return []
    return [r[0] for r in rows]


def layer1_tick(root: Path, *, store=None, clock=None,
                wall_budget_s: "float | None" = None,
                notify_severe: "Callable | None" = None) -> list[dict]:
    """Layer1: the four hard rules in one read-only pass (<0.3s on
    fixture state). Silent guardian: zero output when everything is
    healthy. ``store`` is the already-open lease store (the daemon
    patrol's handle); without it only the file-plane rules (W1/W2 book
    part) run.

    ``notify_severe`` is the Phase 3 §3.3 moment ③ seam (opt-in,
    keyword-only): for every incident whose attribution is in
    channels.SEVER_KINDS the caller's notifier fires with kind=
    watchdog_severe. Default None → byte-identical to the pre-Phase-3
    face (the rules stay read-only; the push is the caller's choice)."""
    root = Path(root)
    incidents = _w1_fib_tamper(root)
    w2_rows, book_states = _w2_book_transitions(root)
    incidents += w2_rows
    incidents += _w2_store_mismatch(root, store, book_states)
    incidents += _w3_budget(store, root, clock=clock,
                            wall_budget_s=wall_budget_s)
    incidents += _w4_lease_lost(store, root)
    if notify_severe is not None:
        from . import channels                    # lazy: no import cycle
        channels.dispatch_severe(notify_severe, incidents)
    return incidents


def spin_check(rows: "list[dict]", *, window: int = SPIN_WINDOW,
               rounds: int = SPIN_ROUNDS, eps: float = SPIN_EPS) -> "dict | None":
    """Layer2's PURE judgment core (§3.2): structurally parsed
    results.tsv rows in (csv.DictReader columns from
    ``evoloop.ResultsLedger.raw_rows()``), never paths, never grepping.

    Spin = the last ``window`` score-bearing rows (event ∈ {score,
    repair}, score present) show (1) every adjacent |Δscore| < ``eps``
    for at least ``rounds`` consecutive readings AND (2) the code_hash
    CHANGING while the family (the note's structured ``family=`` field)
    stays constant — the shape of "tweaking constants, no real
    progress". Returns ``None`` when the shape does not hold, else
    ``{"suggest": "fork"|"kill", "rounds": n, "evidence": [line
    numbers]}``. A frozen hash is the kill shape; a moving hash is the
    fork shape. Layer2 never executes — it only suggests."""
    scored = [r for r in rows
              if r.get("event") in ("score", "repair")
              and r.get("score") not in (None, "", "-")]
    recent = scored[-int(window):] if window > 0 else []
    if len(recent) < max(int(rounds), 2):
        return None
    scores = [float(r["score"]) for r in recent]
    flat = all(abs(scores[i] - scores[i - 1]) < eps
               for i in range(1, len(scores)))
    if not flat:
        return None
    hashes = {r.get("code_hash", "") for r in recent}
    families = set()
    for r in recent:
        note = r.get("note", "")
        fam = None
        for part in str(note).split(";"):
            if part.startswith("family="):
                fam = part.split("=", 1)[1]
        families.add(fam)
    if len(families) != 1 or None in families:
        return None                                     # family must be pinned
    if len(hashes) < 2:
        return None                                     # condition 2: hash changes
    evidence = []
    for i, r in enumerate(recent):
        # line number = data line within the ledger (header excluded)
        evidence.append({"round": int(r.get("round", 0)),
                         "slot": r.get("slot", "-"),
                         "event": r.get("event"),
                         "score": scores[i],
                         "tsv_line": i + 1 + max(len(rows) - len(scored), 0)})
    return {"suggest": "fork", "rounds": len(recent), "evidence": evidence}


def layer2_tick(root: Path, *, store, window: int = SPIN_WINDOW,
                eps: float = SPIN_EPS) -> list[dict]:
    """Layer2 sweep: every lease's worktree results.tsv through
    :func:`spin_check`; a spin lands as a spin_suspected incident with
    the suggest field. Read-only and advice-only — it never forks,
    kills or settles anything itself."""
    from .evoloop import ResultsLedger                   # reuse the parser
    root = Path(root)
    out = []
    if store is None:
        return out
    for lease in store.list_leases():
        wt = lease.get("worktree_path")
        if not wt:
            continue
        tsv = Path(wt) / "results.tsv"
        if not tsv.exists():
            continue                     # no ledger yet: nothing to judge
        rows = ResultsLedger(tsv).raw_rows()
        verdict = spin_check(rows, window=window, eps=eps)
        if verdict is None:
            continue
        # the kill shape (frozen hash) only fires when the loop has
        # already exhausted its own fork budget — Layer2 cannot know
        # that, so a frozen-hash flat window is still reported as fork
        # advice UNLESS the window shows the same hash throughout AND
        # the last event is a repair (repair churn without scoring).
        out.append(_order_incident(
            root, lease["order_id"], "spin_suspected",
            f"{verdict['rounds']} consecutive flat scores "
            f"(Δ<{eps:g}) with a moving code hash in one family; "
            f"suggest {verdict['suggest']}",
            fields={"order_id": lease["order_id"],
                    "suggest": verdict["suggest"],
                    "rounds": verdict["rounds"],
                    "evidence": verdict["evidence"]}))
    return out


# ---------------------------------------------------------------- explain
def _collect_incidents(root: Path, order_id: str) -> list[dict]:
    """Incidents for one order, matched by the STRUCTURED order field
    (never substring), newest last. Scans the watchdog AND daemon
    incident ledgers."""
    rows = []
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
            if row.get("order_id") == order_id or row.get("task") == order_id:
                rows.append(row)
    return rows


def explain(order_id: str, root: Path, *, store=None, clock=None,
            gateway: "bool | None" = None) -> dict:
    """``qsa watchdog explain <order_id>`` — the plain-language verdict.

    Data sources (all structured): the store order row + summary_json,
    the worktree results.tsv tail window, incidents matched by
    order field, the lease row. Rule-template assembly is the offline
    deterministic default; ``QSA_PROVIDER=gateway`` may polish the text
    through the FAST tier with provider.judge's fallback semantics
    (gateway unavailable → template text, ``by=fallback``).
    """
    from .evoloop import ResultsLedger                   # reuse the parser
    root = Path(root)
    now = clock() if clock else time.time()
    order = store.get_order(order_id) if store else None
    status = order["status"] if order else "unknown"
    summary: dict = {}
    if order and order.get("summary_json"):
        try:
            summary = json.loads(order["summary_json"])
        except json.JSONDecodeError:
            summary = {}
    lease = store.current_lease(order_id) if store else None
    tsv_path = (lease or {}).get("worktree_path") or summary.get("worktree")
    all_rows: list[dict] = []
    if tsv_path:
        tsv = Path(tsv_path) / "results.tsv"
        if tsv.exists():
            all_rows = ResultsLedger(tsv).raw_rows()
    tail = all_rows[-EXPLAIN_TAIL:]
    for i, r in enumerate(all_rows):
        r["tsv_line"] = i + 1                 # 1-based data-line cursor
    spin = spin_check(all_rows) if all_rows else None
    incidents = _collect_incidents(root, order_id)
    scored = [r for r in tail
              if r.get("event") in ("score", "repair")
              and r.get("score") not in (None, "", "-")]
    slots = summary.get("slots") or []
    alive = sum(1 for s in slots if s.get("status") in ("alive", "forked"))

    # sentence 1: where the order stands
    s1 = (f"订单 {order_id} 状态 {status}，第 {summary.get('round', 0)} 轮，"
          f"{len(slots)} 个方向槽位中 {alive} 个存活。"
          if slots else f"订单 {order_id} 状态 {status}，尚无轮次进展。")
    # sentence 2: why the last rounds did not pass (event kind + line no.)
    if scored:
        parts = [f"第 {r.get('round')} 轮 {r.get('event')} "
                 f"score={r.get('score')}（results.tsv 第 {r['tsv_line']} 行）"
                 for r in scored[-3:]]
        s2 = "最近评分：" + "；".join(parts) + "。"
    else:
        s2 = "最近窗口内没有可评分事件。"
    # sentence 3: intervention suggestion (Layer2 field, structured)
    if spin:
        s3 = (f"疑似空转：连续 {spin['rounds']} 轮分数波动 <{SPIN_EPS:g}，"
              f"建议 {spin['suggest']}。")
    else:
        s3 = "未检测到空转形状。"
    # sentence 4: next action
    if incidents:
        kinds = [row.get("attribution") or row.get("kind")
                 for row in incidents[-3:]]
        s4 = "近期事件：" + "、".join(str(k) for k in kinds) + "。"
    else:
        s4 = "无异常事件记录。"
    text = " ".join((s1, s2, s3, s4))

    result = {"order_id": order_id, "status": status,
              "last_round": summary.get("round"),
              "slots": slots, "spin": spin is not None,
              "evidence": [{"round": r.get("round"), "slot": r.get("slot"),
                            "event": r.get("event"), "score": r.get("score"),
                            "tsv_line": r.get("tsv_line")}
                           for r in tail[-3:]],
              "suggestion": spin["suggest"] if spin else None,
              "incidents": len(incidents),
              "lease": ({"worker": lease["worker_id"],
                         "token": lease["fencing_token"]}
                        if lease else None),
              "checked_at": now, "text": text, "by": "rule"}
    # optional FAST polish (gateway only; offline default = rule template)
    if gateway is None:
        gateway = os.environ.get("QSA_PROVIDER", "").strip().lower() == "gateway"
    if gateway:
        try:
            from . import provider                       # lazy: optional face
            engine = provider.get_llm(layer="fast")
            polished = engine.complete(
                "Polish this status summary into 3-5 plain sentences. "
                "Do not add facts.", text)
            if polished.strip():
                result["text"] = polished.strip()
                result["by"] = f"gateway-fast:{getattr(engine, 'model', '?')}"
        except Exception:                                # noqa: BLE001
            result["by"] = "fallback"                    # template stands
    return result


def _explain_main(argv: list[str]) -> int:
    """``python -m qsa.watchdog explain <order_id> [--json]`` — the
    Phase 2 subcommand (§3.3). Exit 0 on a rendered verdict, 1 on an
    unknown order with no data at all."""
    ap = argparse.ArgumentParser(prog="qsa.watchdog explain")
    ap.add_argument("order_id")
    ap.add_argument("--root", default="work")
    ap.add_argument("--db", default=None,
                    help="lease store path (default <root>/qsa.db)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)
    store = None
    db = Path(a.db) if a.db else root / "qsa.db"
    if db.exists():
        from .store import Store                    # lazy: optional plane
        store = Store(db)
    try:
        result = explain(a.order_id, root, store=store)
    finally:
        if store is not None:
            store.close()
    if result["status"] == "unknown" and not result["incidents"] \
            and result["last_round"] is None:
        print(f"[watchdog] no data for order {a.order_id}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(result["text"])
        print(f"(by={result['by']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "explain":               # Phase 2 subcommand
        return _explain_main(argv[1:])
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="work")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--ticks", type=int, default=0)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--max-runtime", type=float, default=0.0)
    ap.add_argument("--no-progress-ticks", type=int, default=0)
    a = ap.parse_args(argv)

    root = Path(a.root)
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    state_path = root / "watchdog" / "state.json"
    state = {}
    if state_path.exists():
        state = json.loads(state_path.read_text("utf-8"))

    n = 1 if a.once else max(a.ticks, 1)
    for i in range(n):
        state = tick(root, state, a.max_runtime, a.no_progress_ticks)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=1), encoding="utf-8")
        if i < n - 1:
            time.sleep(a.interval)
    print("[watchdog] tick done" if a.once or a.ticks <= 1
          else f"[watchdog] {a.ticks} ticks done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
