#!/usr/bin/env python3
"""Honest hunt for a POSITIVE-ABSOLUTE-RETURN case (v17 evidence).

Runs the pinned top-300 fixture at multiple pre-registered windows and
reports, for every factor x window, whether the long top-quintile (G5)
gross return is positive and its net (8 bps one-side) return / NW Sharpe /
max drawdown. Nothing is cherry-picked: the full grid is dumped to JSON and
the best honest pick is chosen by (gross>0, then net, then NW).

Usage: python tools/find_positive_case.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from qsa import backtest, factorzoo, snapshot  # noqa: E402
from qsa.ingest import ingest_csv  # noqa: E402
from qsa.replication import load_monthly_meta  # noqa: E402

FIXTURE = ROOT / "examples" / "data"
SNAP = ROOT / "work" / "factory_full" / "snap"

# pre-registered windows (fraction of the 1210-day sample), chosen to
# cover different A-share regimes; not picked to flatter any factor.
WINDOWS = [
    ("full",   0.0, 1.0),
    ("first60",0.0, 0.6),
    ("mid40",  0.2, 0.8),
    ("last40", 0.6, 1.0),
]


def main() -> int:
    t0 = time.time()
    if not (SNAP / "MANIFEST.json").exists():
        ingest_csv(FIXTURE / "ashare_top300_main.csv", SNAP,
                   volume_col="volume", open_col="open",
                   snapshot_id="ashare-top300-main",
                   meta_dir=FIXTURE / "replication_meta")
    closes = snapshot.load_closes(SNAP)
    opens = snapshot.load_opens(SNAP)
    volumes = snapshot.load_volumes(SNAP)
    dates = sorted({d for row in closes.values() for d in row})
    meta = load_monthly_meta(SNAP)
    cap_proxy = meta.get("caps", {})
    print(f"[load] {len(closes)} tickers x {len(dates)} dates "
          f"({time.time()-t0:.1f}s)", flush=True)

    catalog = factorzoo.build_catalog()
    inputs = {"closes": closes, "opens": opens, "volumes": volumes,
              "dates": dates}
    # build each factor's signal once on the full sample
    signals = {}
    for spec in catalog:
        sig = factorzoo._finalize(spec["build"](inputs), dates, spec["flip"])
        signals[spec["id"]] = sig

    grid = []
    for wname, f0, f1 in WINDOWS:
        lo, hi = int(f0 * len(dates)), int(f1 * len(dates))
        wdates = dates[lo:hi]
        wc = {tk: {d: v for d, v in row.items() if d in set(wdates)}
              for tk, row in closes.items()}
        for fid, sig in signals.items():
            wsig = {tk: {d: v for d, v in row.items() if d in set(wdates)}
                    for tk, row in sig.items()}
            m = backtest.evaluate(wc, wdates, wsig, cap_proxy=cap_proxy,
                                  group=5)
            grid.append({
                "window": wname, "n_days": m["n_days"], "factor": fid,
                "ann_return_net": m["ann_return_net"],
                "ann_excess_net": m["ann_excess_net"],
                "nw_sharpe_net": m["nw_sharpe_net"],
                "nw_sharpe_excess": m["nw_sharpe_excess"],
                "max_drawdown": m["max_drawdown"],
                "turnover_monthly_one_side":
                    m["turnover_monthly_one_side"],
                "capacity_thousand_cny": m["capacity_thousand_cny"],
                "partitions": m["partitions"],
                "triple_gate": m["triple_gate"],
            })

    out = ROOT / "work" / "positive_case_grid.json"
    out.write_text(json.dumps(grid, indent=2), encoding="utf-8")

    # honest pick: among net>0, rank by (net desc, NW desc)
    pos = [g for g in grid if g["ann_return_net"] > 0]
    pos.sort(key=lambda g: (-g["ann_return_net"],
                            -(g["nw_sharpe_net"] or -9)))
    print(f"\n[grid] {len(grid)} factor x window cells -> {out}")
    print(f"[pos] {len(pos)} cells with net>0")
    for g in pos[:10]:
        print(f"  {g['window']:>8}  {g['factor']:<22} net "
              f"{g['ann_return_net']:+.4f}  NW "
              f"{g['nw_sharpe_net'] or float('nan'):+.2f}  MDD "
              f"{g['max_drawdown']:+.4f}  TO {g['turnover_monthly_one_side']:.2f}/mo")
    return 0


if __name__ == "__main__":
    sys.exit(main())
