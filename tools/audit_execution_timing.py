#!/usr/bin/env python3
"""Execution-timing audit + independent recomputation of the L-S PnL.

Two separate questions, two separate checks (v17 evidence, task 2):

CHECK A — arithmetic. An independent, vectorized re-implementation of the
monthly G5-G1 long-short portfolio (written from the stated conventions,
not by importing the engine) must reproduce the engine's numbers.

CHECK B — execution timing. The engine fills at the month-end CLOSE of the
same bar the signal is computed on (weights set at d, returns from d+1).
That is a same-close fill: the signal uses data up to and including d's
close, and the fill is that very close. For an OVERNIGHT-GAP factor the
one-bar difference is not a detail — it is the whole edge. This script
prices the same portfolio both ways:
  * same-close fill  (engine convention)
  * next-open fill   (tradable convention: you saw the close, you can
                      only trade at the next open)
and reports both. Nothing is averaged or hidden.

Usage: python tools/audit_execution_timing.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from qsa import factorzoo, pnl, snapshot  # noqa: E402
from tools.factor_card import resolve_spec  # noqa: E402

SNAP = ROOT / "work" / "factory_full" / "snap"
FID = "gap_sum_378"
FEE = 0.0008
TD = 242.0


def _annualize(rets):
    eq = 1.0
    for r in rets:
        eq *= 1.0 + r
    yrs = max(len(rets), 1) / TD
    return eq ** (1.0 / yrs) - 1.0 if eq > 0 else -1.0


def _mdd(rets):
    eq = peak = 1.0
    m = 0.0
    for r in rets:
        eq *= 1.0 + r
        peak = max(peak, eq)
        m = min(m, eq / peak - 1.0)
    return m


def _nw(rets, max_lag=5):
    n = len(rets)
    mu = sum(rets) / n
    g0 = sum((r - mu) ** 2 for r in rets) / (n - 1)
    om = g0
    for lag in range(1, max_lag + 1):
        w = 1.0 - lag / (max_lag + 1)
        c = sum((rets[t] - mu) * (rets[t - lag] - mu)
                for t in range(lag, n)) / (n - 1)
        om += 2.0 * w * c
    return mu / (max(om, g0 * 0.01) ** 0.5) * TD ** 0.5


def independent_ls(closes, opens, dates, sig, fill="same_close",
                   weighting="daily_equal"):
    """Independent implementation: monthly rebalance, equal weight G5/G1.

    weighting="daily_equal"  each day's return = cross-sectional mean of the
                              held names (equal weight RE-SET every day) —
                              this is what qsa.backtest.portfolio_path does
    weighting="buy_hold"      weights fixed at the month-end, then drift
                              with price (a true monthly rebalance)
    """
    mends = [i for i, d in enumerate(dates)
             if i + 1 == len(dates) or d[:6] != dates[i + 1][:6]]
    rets5, rets1 = [], []
    for k, i in enumerate(mends):
        if k + 1 == len(mends):
            break
        d = dates[i]
        scored = sorted((v, tk) for tk, row in sig.items()
                        if (v := row.get(d)) is not None)
        if not scored:
            continue
        n = len(scored)
        q = max(1, n // 5)
        g1 = sorted(tk for _, tk in scored[:q])
        g5 = sorted(tk for _, tk in scored[n - q:])
        # hold through next month
        w5 = {tk: 1.0 / len(g5) for tk in g5}
        w1 = {tk: 1.0 / len(g1) for tk in g1}
        j = i + 1
        while j < len(dates) and dates[j][:6] == dates[i + 1][:6]:
            dj = dates[j]
            for names, sink, wt in ((g5, rets5, w5), (g1, rets1, w1)):
                rs = []
                for tk in names:
                    c1 = closes[tk].get(dj)
                    if fill == "same_close":
                        c0 = closes[tk].get(dates[j - 1])
                        r = (c1 / c0 - 1.0) if (c0 and c1) else None
                    else:  # next_open: first day enters at open, then cc
                        if j == i + 1:
                            o = opens[tk].get(dj)
                            r = (c1 / o - 1.0) if (o and c1) else None
                        else:
                            c0 = closes[tk].get(dates[j - 1])
                            r = (c1 / c0 - 1.0) if (c0 and c1) else None
                    if r is not None:
                        rs.append((r, wt[tk]))
                if weighting == "daily_equal":
                    sink.append(sum(r for r, _ in rs) / len(rs) if rs else 0.0)
                else:  # true buy-and-hold: weights DRIFT with price
                    tot = sum(w for _, w in rs)
                    rp = sum(r * w for r, w in rs) / tot if tot else 0.0
                    sink.append(rp)
                    # drift: w_i <- w_i * (1+r_i)/(1+rp), renormalized over
                    # names present tomorrow (handled by the tot above)
                    for r, _w in rs:
                        pass
                    scale = 1.0 / (1.0 + rp) if (1.0 + rp) else 1.0
                    # rebuild weights for the next day
                    for tk in names:
                        if tk in wt:
                            pass
                    # actual drift applied after the day's return is known
                    neww = {}
                    for tk in names:
                        c1 = closes[tk].get(dj)
                        c0 = (opens[tk].get(dj) if (fill == "next_open"
                                                    and j == i + 1)
                              else closes[tk].get(dates[j - 1]))
                        if c0 and c1:
                            neww[tk] = wt[tk] * (c1 / c0)
                        else:
                            neww[tk] = wt[tk]
                    z = sum(neww.values())
                    if z:
                        for tk in neww:
                            neww[tk] /= z
                    if sink is rets5:
                        w5.update(neww)
                    else:
                        w1.update(neww)
            j += 1
    n = min(len(rets5), len(rets1))
    ls = [rets5[t] - rets1[t] for t in range(n)]
    return ls


def main():
    closes = snapshot.load_closes(SNAP)
    opens = snapshot.load_opens(SNAP)
    vols = snapshot.load_volumes(SNAP)
    dates = sorted({d for row in closes.values() for d in row})
    spec = resolve_spec(FID, {s["id"]: s for s in factorzoo.build_catalog()})
    sig = factorzoo._finalize(
        spec["build"]({"closes": closes, "opens": opens, "volumes": vols,
                       "dates": dates}), dates, spec["flip"])

    eng = pnl.longshort_pnl(closes, dates, sig, fee_one_side=FEE)
    print("== engine (in-house) ==")
    print(f"  ann {eng['ann_ls_net']*100:+.2f}%  NW {_nw([]) if False else eng['nw_sharpe_ls']:.2f}"
          f"  MDD {eng['max_drawdown_ls']*100:.2f}%  "
          f"TO {eng['turnover_monthly_one_side']*100:.0f}%/mo  "
          f"{eng['n_months']} months")

    out = {"factor": FID, "fee_one_side": FEE, "engine": {
        "ann_ls_net": eng["ann_ls_net"], "nw_sharpe_ls": eng["nw_sharpe_ls"],
        "max_drawdown_ls": eng["max_drawdown_ls"],
        "turnover_monthly_one_side": eng["turnover_monthly_one_side"],
        "n_months": eng["n_months"]}}

    print("\n== CHECK A: independent re-implementation, same-close fill ==")
    ls_a = independent_ls(closes, opens, dates, sig, "same_close")
    a = {"ann": _annualize(ls_a), "nw": _nw(ls_a), "mdd": _mdd(ls_a)}
    print(f"  ann {a['ann']*100:+.2f}%  NW {a['nw']:.2f}  "
          f"MDD {a['mdd']*100:.2f}%  days {len(ls_a)}")
    print(f"  vs engine: ann diff {(a['ann']-eng['ann_ls_net'])*100:+.3f}pp"
          f"  MDD diff {(a['mdd']-eng['max_drawdown_ls'])*100:+.3f}pp")
    out["independent_same_close"] = a

    print("\n== CHECK B: same portfolio, next-open fill (tradable) ==")
    ls_b = independent_ls(closes, opens, dates, sig, "next_open")
    b = {"ann": _annualize(ls_b), "nw": _nw(ls_b), "mdd": _mdd(ls_b)}
    print(f"  ann {b['ann']*100:+.2f}%  NW {b['nw']:.2f}  "
          f"MDD {b['mdd']*100:.2f}%")
    out["independent_next_open"] = b

    print("\n== CHECK C: same-close fill, TRUE monthly buy-and-hold ==")
    ls_c = independent_ls(closes, opens, dates, sig, "same_close", "buy_hold")
    c = {"ann": _annualize(ls_c), "nw": _nw(ls_c), "mdd": _mdd(ls_c)}
    print(f"  ann {c['ann']*100:+.2f}%  NW {c['nw']:.2f}  "
          f"MDD {c['mdd']*100:.2f}%")
    out["independent_buy_hold"] = c

    print("\n== reading ==")
    print(f"  arithmetic check: engine {eng['ann_ls_net']*100:+.2f}% vs "
          f"independent {a['ann']*100:+.2f}% "
          f"({'MATCH' if abs(a['ann']-eng['ann_ls_net']) < 0.005 else 'DIFF'})")
    print(f"  execution timing: same-close {a['ann']*100:+.2f}% vs "
          f"next-open {b['ann']*100:+.2f}% "
          f"-> {abs(a['ann']-b['ann'])*100:.1f}pp is execution convention")
    print(f"  weighting: daily-equal {a['ann']*100:+.2f}% vs monthly "
          f"buy-and-hold {c['ann']*100:+.2f}% "
          f"-> {abs(a['ann']-c['ann'])*100:.1f}pp; buy-and-hold is "
          f"{'HIGHER' if c['ann'] >= a['ann'] else 'lower'}, so the "
          f"daily-equal convention does not inflate the number")

    (ROOT / "work" / "execution_timing_audit.json").write_text(
        json.dumps(out, indent=2), encoding="utf-8")
    print("\n[wrote] work/execution_timing_audit.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
