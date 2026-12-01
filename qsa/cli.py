"""qsa — the unified console face (v0.3.0 Phase 3, dimension 1).

One entry point, eight commands, THIN DELEGATION: every subcommand is
argument parsing + a call into an existing module's public face +
formatting. ZERO business logic lives here (red line 2): the planner
compiles, the OrderBook chain, the store persists, the evoloop runs,
the watchdog explains — this file only wires them together and keeps
``python -m qsa.X`` byte-compatible (the mapping below is printed by
``qsa --help`` so the difference lives in the user's face, not in
buried docs).

Installed via the pyproject ``[project.scripts]`` section (the only
pyproject diff of Phase 3):  ``qsa = "qsa.cli:main"``.

Phase 4 (dimension 10): the ask order face lives in :func:`ask_core` so
``qsa/cli_json.py`` (the MCP tool face) reuses the exact same
double-write; console output stays byte-identical.

console ↔ module 映射（收编不破坏；存量入口零改动）:

* ``qsa ask "<一句话>"``     — 新面：planner 唯一编译器 + OrderBook/store
  双写双轨 + auto-admit 秒回回执（研究由 worker 执行，ask 不跑研究）；
* ``qsa team demo``          — qsa/teamdemo.py（多订单团队剧本），
  与 python -m qsa.demo（forge 单单生命周期）并存不互替；
* ``qsa ls``                 — 订单列表短格式（只读双源）；
  python -m qsa.board 是静态全景长格式；
* ``qsa watch``              — liveboard 实时 TUI（维度 4）；trigger bus
  的正名仍是 python -m qsa.watch，console 侧别名 ``qsa triggers``；
* ``qsa board [--port N]``   — ``--port`` 给出 → liveboard SSE Web；
  ``--once``/无 ``--port`` → python -m qsa.board 静态全景直通；
* ``qsa open <order_id>``    — 打开交付简报 deliver/<oid>/brief.html；
* ``qsa explain <oid> …``    — 直通 python -m qsa.watchdog explain；
* ``qsa triggers …``         — 直通 python -m qsa.watch；
* ``qsa worker --order …``   — 净新增薄 runner（租约→EvolutionLoop→
  verify 门结算→简报→notify→释放租约）。

非实盘（红线 4）：本入口只有研究订单语义；不存在任何下单接口。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import evoloop, planner, roles, store as store_mod

PROGRAM = "qsa"

# the mapping table lives in the help text (a code string, NOT README —
# the README/doc refresh is explicitly Phase 4 scope)
MAPPING = """\
console ↔ module 映射（收编不破坏；存量 python -m qsa.X 入口零改动）:
  qsa ask "<一句话>"    新面：planner 唯一编译器 + OrderBook/store 双写，秒回回执
  qsa team demo         qsa.teamdemo（多订单团队剧本）≠ python -m qsa.demo（forge
                        单单生命周期）——并存不互替
  qsa ls                订单列表短格式（只读）；python -m qsa.board = 全景长格式
  qsa watch             liveboard 实时 TUI；trigger bus 正名 = python -m qsa.watch，
                        console 别名 qsa triggers
  qsa board [--port N]  --port 给出 → liveboard SSE Web；--once/无 port →
                        python -m qsa.board 静态全景直通
  qsa open <order_id>   打开交付简报 deliver/<oid>/brief.html（--print 只打印）
  qsa explain <oid> …   直通 python -m qsa.watchdog explain
  qsa triggers …        直通 python -m qsa.watch
  qsa worker --order …  薄 runner：租约→EvolutionLoop→结算→简报→notify"""

ROLE_DISPLAY = {"data": "DataEngineer", "factor": "FactorAnalyst",
                "risk": "RiskOfficer", "manager": "ResearchManager"}


def _role_line() -> str:
    names = "、".join(ROLE_DISPLAY.get(r, r) for r in roles.DEFAULT_ROLES)
    return f"{len(roles.DEFAULT_ROLES)} 角色 × {evoloop.DEFAULT_MAX_SLOTS} 槽位（{names}）"


# ------------------------------------------------------------------ ask
def ask_core(root, goal, *, thresh=None, min_months=None, universe=None,
             thread=None, hold=False, db=None) -> dict:
    """The ask order face without argv (Phase 4 §1.2): the ONE function
    both the console (``qsa ask``) and the machine face (``cli_json`` /
    MCP ``qsa_submit_order``) call.

    Zero business logic (red line 2): planner.intent_to_plan compiles,
    explicit flags are equivalent Plan-field overwrites landing in
    plan.notes, then the ask double-write — OrderBook.create(+admit)
    and Store.create_order/bind_thread/record_trigger. An explicit
    *thread* already on the trigger bus replays as a no-op
    (``deduped: True``, zero duplicate orders). Console output faces are
    byte-identical to the pre-extraction ``ask`` (pinned by tests).
    """
    plan = planner.intent_to_plan(goal)
    if thresh is not None:
        plan.thresh = float(thresh)
        plan.notes.append(f"cli: 显式 --thresh={thresh} 覆写")
    if min_months is not None:
        plan.min_months = int(min_months)
        plan.notes.append(f"cli: 显式 --min-months={min_months} 覆写")
    if universe is not None:
        plan.universe = {"name": universe}
        plan.notes.append(f"cli: 显式 --universe={universe} 覆写")
    fp = planner.fingerprint(plan)

    root = Path(root)
    db = Path(db) if db else root / "qsa.db"
    st = store_mod.Store(db)
    try:
        payload = {"goal": plan.goal, "fingerprint": fp}
        thread_id = thread
        deduped = False
        oid = None
        autonomy = None
        if thread_id:                   # explicit thread: replay is a no-op
            tid = store_mod.trigger_id_for("cli", thread_id, "ask", payload)
            if st.trigger_status(tid) is not None:
                deduped = True
                sub = st.lookup_subscription(thread_id)
                oid = sub["order_id"] if sub else "(未知)"
        if not deduped:
            from .orders import OrderBook
            book = OrderBook(root / "orders.jsonl")
            params = {"source": "cli", "goal": plan.goal, "fingerprint": fp,
                      "plan": plan.to_dict()}
            oid = book.create(plan.goal, params, note=f"ask: {goal}",
                              origin="human")
            if thread_id is None:
                thread_id = f"cli:{oid}"
            autonomy = "hold" if hold else "auto-admit"
            if not hold:
                book.admit(oid, params)  # 参数冻结 = 合法迁移 drafted→admitted
            ph = book.orders[oid].get("params_hash") or book.param_hash(params)
            st.create_order(oid, thread_id=thread_id, params_hash=ph,
                            autonomy_mode=autonomy,
                            status="admitted" if not hold else "drafted")
            st.bind_thread(thread_id, oid, worker_id="-")
            st.record_trigger(source="cli", thread_id=thread_id, kind="ask",
                              payload=payload)
    finally:
        st.close()
    return {"order_id": oid, "thread_id": thread_id, "fingerprint": fp,
            "deduped": deduped,
            "autonomy": autonomy,
            "state": "drafted" if hold else "admitted",
            "workers": len(roles.DEFAULT_ROLES),
            "slots": evoloop.DEFAULT_MAX_SLOTS,
            "roles": [ROLE_DISPLAY.get(r, r) for r in roles.DEFAULT_ROLES],
            "notes": plan.notes}


def ask(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog=f"{PROGRAM} ask")
    ap.add_argument("goal", help="一句话研究想法")
    ap.add_argument("--root", default="work")
    ap.add_argument("--db", default=None, help="store 路径（默认 <root>/qsa.db）")
    ap.add_argument("--thread", default=None,
                    help="显式 thread_id（默认 cli:<order_id>；同 goal 同 thread "
                         "重放幂等，不产生重复单）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--now", action="store_true",
                    help="前台同步跑完（demo/冒烟用；默认秒回，异步执行）")
    ap.add_argument("--hold", action="store_true",
                    help="保守：停在 drafted，等拍板 admit（默认 auto-admit，"
                         "forkask 关键分叉仍拍板）")
    ap.add_argument("--thresh", type=float, default=None)
    ap.add_argument("--min-months", type=int, default=None)
    ap.add_argument("--universe", default=None)
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--snapshot", default=None,
                    help="--now 的数据面：快照目录（缺省无面板，仅受理）")
    a = ap.parse_args(argv)

    receipt = ask_core(a.root, a.goal, thresh=a.thresh,
                       min_months=a.min_months, universe=a.universe,
                       thread=a.thread, hold=a.hold, db=a.db)
    deduped = receipt.pop("deduped")
    oid = receipt["order_id"]
    thread_id = receipt["thread_id"]
    fp = receipt["fingerprint"]
    autonomy = receipt["autonomy"]

    if deduped:
        if a.json:
            print(json.dumps({"order_id": oid, "thread_id": thread_id,
                              "fingerprint": fp, "deduped": True},
                             ensure_ascii=False))
        else:
            print(f"order {oid} 已在案（幂等重放，零重复单）")
        return 0

    if a.json:
        print(json.dumps({
            "order_id": oid, "thread_id": thread_id, "fingerprint": fp,
            "autonomy": autonomy, "state": receipt["state"],
            "workers": receipt["workers"], "slots": receipt["slots"],
            "roles": receipt["roles"], "notes": receipt["notes"],
            "next": {"progress": "qsa watch", "result": f"qsa open {oid}"}},
            ensure_ascii=False, indent=1))
        code = 0
    else:
        print(f"order {oid} 已受理（{autonomy}，计划树指纹 {fp}）")
        print(f"工作组：{_role_line()}")
        print("进度：qsa watch   （或 qsa board --port 8787 挂副屏）")
        print(f"成果：完成后 qsa open {oid}")
        code = 0
    if a.now:
        from . import worker
        res = worker.run_order(Path(a.root), oid, max_rounds=a.max_rounds,
                               snapshot_dir=a.snapshot)
        verdict = (res.get("results") or {}).get("verdict") or res["status"]
        print(f"[now] {oid}: {verdict}"
              + (f" → {res.get('brief')}" if res.get("brief") else ""))
        code = 0 if res["status"] in ("settled", "already_settled") else 1
    return code


# ------------------------------------------------------------------- ls
def ls(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog=f"{PROGRAM} ls")
    ap.add_argument("--root", default="work")
    ap.add_argument("--db", default=None)
    ap.add_argument("--state", default=None,
                    help="按状态过滤（drafted/admitted/queued/running/"
                         "settled/refused）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)
    book_p = root / "orders.jsonl"
    if not book_p.exists():
        if a.json:
            print(json.dumps({"orders": []}, ensure_ascii=False))
        else:
            print("（无订单账本——qsa ask \"<一句话>\" 开一张）")
        return 0
    from .orders import OrderBook
    book = OrderBook(book_p)
    db = Path(a.db) if a.db else root / "qsa.db"
    st = store_mod.Store(db) if db.exists() else None
    rows = []
    try:
        for oid in sorted(book.orders):
            o = book.orders[oid]
            if a.state and o["state"] != a.state:
                continue
            summ, best, slots_alive = {}, None, None
            if st is not None:
                row = st.get_order(oid)
                if row and row.get("summary_json"):
                    try:
                        summ = json.loads(row["summary_json"])
                    except json.JSONDecodeError:
                        summ = {}
                slots = summ.get("slots") or []
                slots_alive = sum(1 for s in slots
                                  if s.get("status") in ("alive", "forked"))
                best = summ.get("best_score")
            if best is None and o.get("results"):
                best = (o["results"] or {}).get("oos_ic")
            rounds = summ.get("round")
            rows.append({"order_id": oid, "state": o["state"],
                         "round": rounds, "slots_alive": slots_alive,
                         "best": best,
                         "goal": (o.get("hypothesis") or "")[:40]})
    finally:
        if st is not None:
            st.close()
    if a.json:
        print(json.dumps({"orders": rows}, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        print("（无订单）")
        return 0
    for r in rows:
        prog = ("-" if r["round"] is None else f"r{r['round']}"
                + (f"/{r['slots_alive']}槽" if r["slots_alive"] is not None
                   else ""))
        bestl = "-" if r["best"] is None else format(r["best"], ".4g")
        print(f"{r['order_id']} | {r['state']:<8} | {prog:<8} | "
              f"{bestl:<8} | {r['goal']}")
    return 0


# ---------------------------------------------------------------- watch
def watch(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog=f"{PROGRAM} watch",
        description="liveboard 实时 TUI（trigger bus 的正名是 "
                    "python -m qsa.watch，本面别名 qsa triggers）")
    ap.add_argument("--root", default="work")
    ap.add_argument("--once", action="store_true",
                    help="打印一帧快照退出（非交互面）")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--no-color", action="store_true")
    a = ap.parse_args(argv)
    from . import liveboard
    color = not a.no_color and sys.stdout.isatty()
    if a.once or not sys.stdout.isatty():
        print(liveboard.render_ansi(liveboard.snapshot(Path(a.root)),
                                    color=color))
        return 0
    try:
        while True:
            print("\x1b[2J\x1b[H", end="")       # clear + home (ANSI only)
            print(liveboard.render_ansi(liveboard.snapshot(Path(a.root)),
                                        color=color))
            time.sleep(a.interval)
    except KeyboardInterrupt:
        return 0


# ---------------------------------------------------------------- board
def board(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog=f"{PROGRAM} board",
        description="--port 给出 → liveboard SSE Web；否则静态全景直通")
    ap.add_argument("--root", default="work")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--once", action="store_true",
                    help="python -m qsa.board 静态全景直通")
    ap.add_argument("--poll-s", type=float, default=1.0)
    a = ap.parse_args(argv)
    if a.once or a.port is None:
        from . import board as board_mod
        return board_mod.main(["--root", a.root])
    from . import liveboard
    liveboard.serve(Path(a.root), port=a.port, poll_s=a.poll_s)
    return 0


# ----------------------------------------------------------------- open
def locate_brief(root: Path, order_id: str) -> "Path | None":
    """deliver/<oid>/brief.html — the Phase 3 fifth deliverable file."""
    p = Path(root) / "deliver" / order_id / "brief.html"
    return p if p.exists() else None


def open_order(argv: list[str], opener=None) -> int:
    ap = argparse.ArgumentParser(prog=f"{PROGRAM} open")
    ap.add_argument("order_id")
    ap.add_argument("--root", default="work")
    ap.add_argument("--print", dest="print_only", action="store_true",
                    help="只打印路径，不调用浏览器")
    a = ap.parse_args(argv)
    path = locate_brief(Path(a.root), a.order_id)
    if path is None:
        print(f"[open] {a.order_id}: 暂无 deliver/{a.order_id}/brief.html — "
              f"先结算：qsa worker --order {a.order_id} --root {a.root}，"
              f"或 python -m qsa.deliver --root {a.root} "
              f"--order {a.order_id}", file=sys.stderr)
        return 1
    if a.print_only:
        print(str(path))
        return 0
    import webbrowser
    (opener or webbrowser.open)(str(path))
    return 0


# ------------------------------------------------------- thin passthrough
def explain(argv: list[str]) -> int:
    from . import watchdog
    return watchdog.main(["explain"] + list(argv))


def triggers(argv: list[str]) -> int:
    from . import watch
    return watch.main(list(argv))


def worker_cmd(argv: list[str]) -> int:
    from . import worker
    return worker.main(list(argv))


def team(argv: list[str]) -> int:
    if not argv or argv[0] != "demo":
        print("usage: qsa team demo [--keep-root]\n"
              "（team demo = 多订单零 Key 团队剧本；forge 单单生命周期是 "
              "python -m qsa.demo，两者并存不互替）", file=sys.stderr)
        return 2
    from . import teamdemo
    return teamdemo.main(argv[1:])


# ------------------------------------------------------------------ main
def main(argv: "list[str] | None" = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(
        prog=PROGRAM, description="quant-super-agent unified console "
        "(v0.3.0 Phase 3; research-only, 非实盘)",
        epilog=MAPPING,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("ask", help="一句话→研究订单（秒回，异步执行）")
    sub.add_parser("team", help="team demo：零 Key 多订单团队剧本")
    sub.add_parser("ls", help="订单列表短格式（只读）")
    sub.add_parser("watch", help="liveboard 实时 TUI（trigger bus 用 qsa triggers）")
    sub.add_parser("board", help="静态全景直通；--port N 起 liveboard SSE Web")
    sub.add_parser("open", help="打开交付简报 deliver/<oid>/brief.html")
    sub.add_parser("explain", help="直通 watchdog explain")
    sub.add_parser("triggers", help="直通 python -m qsa.watch（trigger bus）")
    sub.add_parser("worker", help="薄 runner：租约→EvolutionLoop→结算→简报")
    # each subcommand parses its own argv (thin delegation); the top
    # level only routes the first token.
    if not argv or argv[0] in ("-h", "--help"):
        ap.print_help()
        return 0
    cmd, rest = argv[0], argv[1:]
    routes = {"ask": ask, "team": team, "ls": ls, "watch": watch,
              "board": board, "open": open_order, "explain": explain,
              "triggers": triggers, "worker": worker_cmd}
    if cmd not in routes:
        ap.print_help()
        print(f"\n[{PROGRAM}] 未知命令 {cmd!r} — 见上方命令表", file=sys.stderr)
        return 2
    return routes[cmd](rest)


if __name__ == "__main__":
    raise SystemExit(main())
