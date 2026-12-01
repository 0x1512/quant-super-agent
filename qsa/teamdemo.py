"""Team demo — v0.3.0 Phase 3 (§1.3): the zero-key 30-second team script.

One command, four acts, all offline (red lines 1/3): the offline rule
engine + deterministic template generators, an injected clock, a fixed
seed — the same runner, the same verify gate and the same brief face as
a production order (演示也是证据: no demo-specific branch anywhere).

    qsa team demo            (console face, see qsa.cli)
    python -m qsa.teamdemo   (module face, same script)

Acts:

1. three research orders dispatched together (isolated tmp root, one
   hash-chained book + one store, three worktrees);
2. the four named roles charge in parallel (the evoloop's lockstep
   slots advance serially — the byte-identical replay contract is the
   "parallel" face, exactly as in production);
3. self-healing: order #2's first generation is deterministically bad
   (a runtime error), the bounded repair gradient fires ONCE and the
   repaired candidate scores — the script is fixed, nothing random;
4. settlement: two orders VERIFY, one lands an HONEST NEGATIVE (both
   badges of the gate, never a faked pass), each order's brief is
   written, and the liveboard prints a non-interactive ANSI snapshot.

Exit 0 = all four acts happened exactly as scripted.
"""
from __future__ import annotations

import random
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from . import evoloop, roles
from .orders import OrderBook
from .store import Store
from .worker import offline_generate, offline_repair, run_order

SEED = 7
N_MONTHS = 30                 # >= 24 monthly IC points: the gate's bar
DAYS_PER_MONTH = 20
N_TICKERS = 12
MAX_ROUNDS = 3                # budget squeezed for the 30s target

GOOD_MOMENTUM = offline_generate({}, "-")

BAD_RUNTIME = (
    "def factor(closes, tickers, dates, i):\n"
    "    return {\"T0\": 1 / 0}\n")

ROLE_DISPLAY = {"data": "DataEngineer", "factor": "FactorAnalyst",
                "risk": "RiskOfficer", "manager": "ResearchManager"}

GOALS = (
    "低波动股票什么时候跑赢高波动股票（宽门槛快跑）",
    "动量因子在剔除小盘后还剩多少（第一轮故意报错看自愈）",
    "短期反转与小盘组合的残差 IC（宽门槛快跑）",
)


# ------------------------------------------------------------- data plane
def planted_inputs(seed: int = SEED, *, planted: bool = True,
                   n_months: int = N_MONTHS,
                   n_tickers: int = N_TICKERS) -> dict[str, Any]:
    """A deterministic panel with a PLANTED monthly momentum structure:
    each (ticker, month) carries a cross-sectional alpha ``a``; the
    month's daily drift is ``0.012·a + noise`` (a persistent,
    strongly-spread monthly return) and the PREVIOUS month's last daily
    return is ``0.05·a + noise`` — exactly what the 1-day momentum
    template reads at the month-end. The template therefore earns a
    large, stable OOS IC ON MERIT: the verify gate is the production
    gate, never relaxed for the demo. ``planted=False`` is pure noise:
    the same template scores ~0 and the settle verdict is an honest
    negative through the SAME gate."""
    rng = random.Random(seed)
    months: list[list[str]] = []
    y, m = 2022, 1
    for _ in range(n_months):
        days = [f"{y:04d}{m:02d}{d:02d}" for d in range(1, DAYS_PER_MONTH + 1)]
        months.append(days)
        m += 1
        if m > 12:
            m, y = 1, y + 1
    tks = [f"T{i:02d}" for i in range(n_tickers)]
    alpha = {(tk, mi): rng.gauss(0.0, 1.0)
             for tk in tks for mi in range(n_months + 1)}
    closes: dict[str, dict[str, float]] = {}
    opens: dict[str, dict[str, float]] = {}
    volumes: dict[str, dict[str, float]] = {}
    for tk in tks:
        px = 10.0
        closes[tk], opens[tk], volumes[tk] = {}, {}, {}
        for mi, days in enumerate(months):
            for di, dt in enumerate(days):
                drift = 0.012 * alpha[(tk, mi)] + rng.gauss(0, 0.004)
                if di == len(days) - 1 and mi + 1 < n_months and planted:
                    # the month-end print IS the signal the template reads
                    drift = 0.05 * alpha[(tk, mi + 1)] + rng.gauss(0, 0.004)
                px *= 1 + drift
                closes[tk][dt] = round(px, 4)
                opens[tk][dt] = round(px * (1 + rng.gauss(0, 0.001)), 4)
                volumes[tk][dt] = round(1e6 * (1 + rng.expovariate(2)), 1)
    return {"closes": closes, "opens": opens, "volumes": volumes,
            "dates": [d for days in months for d in days]}


class _ScriptedGenerator:
    """Deterministic two-beat generator: beat 1 emits the bad candidate
    (exactly once), beat 2 onward the good template. A pure function of
    its call count — no RNG, no wall clock."""

    def __init__(self, bad_once: bool) -> None:
        self.bad_once = bad_once
        self.calls = 0

    def __call__(self, brief: dict[str, Any], family: str) -> str:
        self.calls += 1
        if self.bad_once and self.calls == 1:
            return BAD_RUNTIME
        return GOOD_MOMENTUM


# ------------------------------------------------------------------ script
def run(stdout: Any = None, *, root: "str | Path | None" = None,
        clock: Callable[[], float] | None = None,
        write_brief: Callable | None = None,
        notify: Callable | None = None,
        keep_root: bool = False) -> dict[str, Any]:
    """The four acts. Returns a machine-readable receipt; the console
    face prints it. ``write_brief``/``notify`` are the Phase 3 seams —
    None keeps the production defaults (the §4 brief lands at
    ``<root>/deliver/<oid>/brief.html`` via the worker's default face;
    the order_done notification rides the §3 default notifier). An
    injected callable replaces either; the script itself is final."""
    import sys
    stdout = stdout or sys.stdout
    tmp = Path(root) if root else Path(tempfile.mkdtemp(prefix="qsa-demo-"))
    tmp.mkdir(parents=True, exist_ok=True)
    own_tmp = root is None
    clock = clock or (lambda: 0.0)     # injected钟: receipts never lie
    store = Store(tmp / "qsa.db", clock=clock)
    book = OrderBook(tmp / "orders.jsonl")
    roles_line = "、".join(ROLE_DISPLAY[r] for r in roles.DEFAULT_ROLES)
    try:
        # ---- act 1: three orders dispatched together -------------------
        print("第一幕：同时派发 3 个研究单（隔离演练区，零 Key 零网络）",
              file=stdout)
        params = {"source": "teamdemo", "seed": SEED}
        oids = [book.create(g, params, note=f"teamdemo act1: 目标{i + 1}",
                            origin="machine") for i, g in enumerate(GOALS)]
        for oid in oids:
            book.admit(oid, params)
            store.create_order(oid, thread_id=f"teamdemo:{oid}",
                               params_hash=book.param_hash(params),
                               autonomy_mode="auto-admit", status="admitted")
            store.bind_thread(f"teamdemo:{oid}", oid, worker_id="-")
        print(f"  订单 {oids[0]} / {oids[1]} / {oids[2]} 已受理"
              f"（auto-admit）", file=stdout)

        # ---- act 2: the four named roles charge (lockstep slots) -------
        print(f"第二幕：4 角色并行冲锋（{roles_line}；评分面 lockstep，"
              f"逐字节一致契约原样）", file=stdout)

        # ---- act 3 + 4: run, repair once on #2, settle ------------------
        print("第三幕：第 2 单第 1 轮注入一次运行时错——修复梯度激发并回填成功",
              file=stdout)
        print("第四幕：结算与简报（verify 门原样，两种徽章同版式）",
              file=stdout)
        receipts: list[dict[str, Any]] = []
        for i, oid in enumerate(oids):
            gen = _ScriptedGenerator(bad_once=(i == 1))
            res = run_order(tmp, oid, store=store, worker_id=f"demo-w{i + 1}",
                            max_rounds=MAX_ROUNDS, clock=clock,
                            inputs=planted_inputs(planted=(i != 1)),
                            generate_fn=gen, repair_fn=offline_repair,
                            write_brief=write_brief, notify=notify,
                            worktree=tmp / "worktrees" / oid)
            receipts.append(res)
            r = res.get("results") or {}
            print(f"  {oid}: {r.get('verdict', res['status'])}"
                  f"（oos_ic={r.get('oos_ic')}，{r.get('rounds_used', 0)} 轮）",
                  file=stdout)
            if res.get("brief"):
                print(f"    简报：{res['brief']}", file=stdout)
        n_verified = sum(1 for r in receipts
                         if (r.get("results") or {}).get("verdict")
                         == "verified")
        n_negative = sum(1 for r in receipts
                         if (r.get("results") or {}).get("verdict")
                         == "honest-negative")

        # ---- the liveboard snapshot (non-interactive, one shot) ---------
        try:
            from . import liveboard
            print(liveboard.render_ansi(liveboard.snapshot(tmp),
                                        color=False), file=stdout)
        except ImportError:            # M2 lands the liveboard module
            pass

        print(f"回执：{n_verified} VERIFIED / {n_negative} HONEST NEGATIVE"
              f" · 修复事件见各 worktree results.tsv", file=stdout)
        print("进度：qsa watch   （或 qsa board --port 8787 挂副屏）",
              file=stdout)
        print("成果：qsa open <order_id> 查看研究简报", file=stdout)
        return {"root": str(tmp), "orders": oids, "receipts": receipts,
                "n_verified": n_verified, "n_negative": n_negative,
                "repair_events": _count_repairs(tmp, oids)}
    finally:
        store.close()
        if own_tmp and not keep_root:
            shutil.rmtree(tmp, ignore_errors=True)


def _count_repairs(root: Path, oids: list[str]) -> int:
    n = 0
    for oid in oids:
        tsv = root / "worktrees" / oid / "results.tsv"
        if not tsv.exists():
            continue
        for row in evoloop.ResultsLedger(tsv).raw_rows():
            if row.get("event") == "repair":
                n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="qsa team demo",
        description="zero-key deterministic multi-order team script (30s)")
    ap.add_argument("--keep-root", action="store_true",
                    help="keep the demo root (default: a tmp dir, removed)")
    a = ap.parse_args(argv)
    started = time.time()
    receipt = run(keep_root=a.keep_root)
    wall = time.time() - started
    ok = (receipt["n_verified"] == 2 and receipt["n_negative"] == 1
          and receipt["repair_events"] >= 1)
    print(f"[teamdemo] 四幕完成（真实墙钟 {wall:.1f}s，目标 30s 内）；"
          f"exit {0 if ok else 1}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
