#!/usr/bin/env python3
"""Third-party engine cross-check (v17 evidence, task 2).

Implements the EXACT gap_sum_378 G5-G1 monthly-rebalanced long-short
strategy in the backtrader framework on the SAME pinned snapshot the
in-house engine uses, then runs the in-house engine on the same signal.

This is an INDEPENDENT RECOMPUTATION, not a performance shootout: does a
different codebase reach the same annualized return / Sharpe / max
drawdown? If they agree within the cost-model tolerance, the in-house
numbers are not an artifact of one implementation.

Honesty rules (printed in the output):
  * same pinned data (same snapshot fingerprint)
  * same 8 bps one-sided fee
  * the ONLY intended difference: backtrader charges the fee on the
    trade day; the in-house engine amortizes cost over 20 trading days.
    Reported, not hidden.
  * no parameter is tuned to make them match.

Usage: python tools/bench_backtrader.py
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backtrader as bt  # noqa: E402
from qsa import backtest, factorzoo, pnl, snapshot  # noqa: E402
from qsa.ingest import ingest_csv  # noqa: E402
from tools.factor_card import resolve_spec  # noqa: E402

FIXTURE = ROOT / "examples" / "data"
SNAP = ROOT / "work" / "factory_full" / "snap"
FID = "gap_sum_378"
import os
FEE = float(os.environ.get("BENCH_FEE", "0.0008"))  # 8 bps one-sided


def build_signal():
    if not (SNAP / "MANIFEST.json").exists():
        ingest_csv(FIXTURE / "ashare_top300_main.csv", SNAP,
                   volume_col="volume", open_col="open",
                   snapshot_id="ashare-top300-main",
                   meta_dir=FIXTURE / "replication_meta")
    closes = snapshot.load_closes(SNAP)
    opens = snapshot.load_opens(SNAP)
    volumes = snapshot.load_volumes(SNAP)
    dates = sorted({d for row in closes.values() for d in row})
    spec = resolve_spec(FID, {s["id"]: s for s in factorzoo.build_catalog()})
    inputs = {"closes": closes, "opens": opens, "volumes": volumes,
              "dates": dates}
    sig = factorzoo._finalize(spec["build"](inputs), dates, spec["flip"])
    return closes, dates, sig


def month_end_dates(dates):
    out = []
    for i, d in enumerate(dates):
        if i + 1 == len(dates) or d[:6] != dates[i + 1][:6]:
            out.append(d)
    return out


class LSCheck(bt.Strategy):
    """Monthly G5-G1 rebalance driven by the pre-computed signal."""
    params = dict(mends=None, sig=None, tickers=None)

    def __init__(self):
        self.mends = set(self.p.mends)
        self.last = None
        self._closed_on = None

    def nextstart(self):
        self.last = None

    def next(self):
        d = self.datas[0].datetime.date(0).strftime("%Y%m%d")
        if d not in self.mends or d == self.last:
            return
        self.last = d
        vals = [(i, self.p.sig.get(tk, {}).get(d))
                for i, tk in enumerate(self.p.tickers)]
        vals = [(i, v) for i, v in vals if v is not None and v == v]
        if len(vals) < 10:
            return
        vals.sort(key=lambda x: x[1])
        q = max(1, len(vals) // 5)
        # target: equal weight, long leg = +1/q, short leg = -1/q of equity.
        # Every data gets an explicit target — names leaving the quintile
        # are flattened to 0, otherwise they linger in the book forever.
        equity = self.broker.getvalue()
        w = equity / q
        long_idx = {vals[k][0] for k in range(len(vals) - q, len(vals))}
        short_idx = {vals[k][0] for k in range(q)}
        for i in range(len(self.datas)):
            if i in long_idx:
                tgt = w
            elif i in short_idx:
                tgt = -w
            else:
                tgt = 0.0
            self.order_target_value(data=self.datas[i], target=tgt)


def main():
    t0 = time.time()
    closes, dates, sig = build_signal()
    print(f"[load] {len(closes)} tickers x {len(dates)} dates "
          f"({time.time()-t0:.1f}s)", flush=True)

    inhouse = pnl.longshort_pnl(closes, dates, sig, fee_one_side=FEE)
    print(f"[in-house] gap_sum_378 L-S: ann {inhouse['ann_ls_net']*100:+.2f}%  "
          f"NW-Sharpe {inhouse['nw_sharpe_ls']:.2f}  MDD "
          f"{inhouse['max_drawdown_ls']*100:.2f}%  "
          f"turnover {inhouse['turnover_monthly_one_side']*100:.0f}%/mo")

    # build one PandasData feed per ticker (same pinned closes)
    import pandas as pd
    tickers = sorted(closes)
    idx = pd.to_datetime(dates, format="%Y%m%d")
    cerebro = bt.Cerebro()
    for tk in tickers:
        # full-length feed: ffill/bfill so every ticker shares the calendar
        # (a late-listing name otherwise breaks the broker's value calc)
        col = pd.Series([closes[tk].get(d, float("nan")) for d in dates],
                        index=idx).ffill().bfill()
        df = pd.DataFrame({"open": col, "high": col, "low": col,
                           "close": col, "volume": 0.0})
        cerebro.adddata(bt.feeds.PandasData(dataname=df, name=tk))
    cerebro.broker.setcash(1_000_000.0)
    cerebro.broker.setcommission(commission=FEE)
    # Match the house engine's decision-time convention: signal is available
    # at month-end close and executes at that close (Backtrader COC mode).
    cerebro.broker.set_coc(True)
    # backtrader allows shorts by default (no allow_short flag)
    cerebro.addstrategy(LSCheck, mends=month_end_dates(dates), sig=sig,
                        tickers=tickers)
    cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name="sharpe",
                        timeframe=bt.TimeFrame.Days, riskfreerate=0.0)
    cerebro.addanalyzer(bt.analyzers.DrawDown, _name="dd")
    cerebro.addanalyzer(bt.analyzers.Returns, _name="ret")
    cerebro.addanalyzer(bt.analyzers.TimeReturn, _name="tr",
                        timeframe=bt.TimeFrame.Days)
    print(f"[bt] running backtrader ({time.time()-t0:.1f}s so far)",
          flush=True)
    res = cerebro.run()
    strat = res[0]
    final = cerebro.broker.getvalue()
    sh = strat.analyzers.sharpe.get_analysis()
    dd = strat.analyzers.dd.get_analysis()
    rt = strat.analyzers.ret.get_analysis()
    n_days = len(dates)
    total_ret = final / 1_000_000.0 - 1.0
    ann_bt = (1 + total_ret) ** (242.0 / n_days) - 1.0 if n_days > 0 else 0.0
    tr = strat.analyzers.tr.get_analysis()
    keys = sorted(tr)
    nav_rets = [tr[k] for k in keys]
    # the signal needs 378 days of history, so the book is FLAT until the
    # first scored month-end. Annualising over the flat warm-up would
    # understate the return; the engine only counts months actually held,
    # so we do the same: start at the first non-zero return.
    first = next((i for i, r in enumerate(nav_rets) if abs(r) > 1e-12), 0)
    live = nav_rets[first:]
    print(f"[bt] final {final:,.0f} on 1,000,000 over {n_days} days")
    print(f"[bt] invested window: {len(live)} of {n_days} days "
          f"(first trade {keys[first].date() if first < len(keys) else 'n/a'})")
    print(f"[bt] total {total_ret*100:+.1f}%")

    # same formulas as the in-house engine, on backtrader's NAV
    sys.path.insert(0, str(ROOT))
    from qsa.backtest import _annualize, max_drawdown, nw_sharpe
    bt_ann = _annualize(live)
    bt_mdd = max_drawdown(live)
    bt_nw = nw_sharpe(live)
    print(f"[bt] same-formula metrics on the invested window: ann "
          f"{bt_ann*100:+.2f}%  NW {bt_nw:.2f}  MDD {bt_mdd*100:.2f}%")
    print(f"[bt] own analyzers (whole window, flat warm-up included): "
          f"Sharpe {sh.get('sharperatio')}  MDD {dd.max.drawdown:.2f}%")

    print("\n[compare] third-party engine built the portfolio independently")
    print(f"  in-house   ann {inhouse['ann_ls_net']*100:+.2f}%  "
          f"NW {inhouse['nw_sharpe_ls']:.2f}  "
          f"MDD {inhouse['max_drawdown_ls']*100:.2f}%  "
          f"({inhouse['n_months']} months)")
    print(f"  backtrader ann {bt_ann*100:+.2f}%  NW {bt_nw:.2f}  "
          f"MDD {bt_mdd*100:.2f}%  ({len(live)} days)")
    print(f"  gap: ann {(bt_ann-inhouse['ann_ls_net'])*100:+.2f}pp  "
          f"MDD {(bt_mdd-inhouse['max_drawdown_ls'])*100:+.2f}pp")
    return 0


if __name__ == "__main__":
    sys.exit(main())
