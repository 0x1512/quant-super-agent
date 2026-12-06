"""Scenario B dry-run: the ten frozen view cards through the mechanical chain.

This is a MECHANICAL CHAIN REHEARSAL, not a verdict report: no verdict prose,
no B9 document — the product is proof that the chain runs end to end offline
and that fabricated evidence cannot pass. Per card, in registration order:

  1. register-first assertion against the frozen registry copy (A8 discipline;
     the frozen registry itself is never mutated — experiments settle into a
     verbatim copy under work/viewcheck/dryrun/).
  2. evaluation through the card face's whitelisted route:
       H-001..003  sandbox factor_code -> engine harness (close-to-close)
       H-004       R2 factor-spec path: ln(cap_proxy) merge-as-of monthly meta
       H-005/006   conditioned subsample (turn-of-month k=5 / Monday) with
                   coverage and min_observations inside the subsample
                   (ruling #4)
       H-007       R2 factor-spec path: EXT breakout & volume surge, high
                   read from the pinned meta/extra_panel.csv
       H-008       R3 registered intraday target close/open-1 (v3 sandbox
                   factor; never a silent close-to-close downgrade)
       H-009/010   whitelisted lead-lag block corr on the pinned series
                   (index_daily / northbound_daily, phase-1 route)
  3. full verify gate recompute (the gate independently reruns the sandbox
     and rebuilds every block section from the pinned snapshot).
  4. settlement into the family: the Bonferroni floor the card faced is
     z_N with N = experiments already settled + 1; the tenth card faces the
     family's terminal N=10 floor (z = 2.8070).

Every verdict falls where the arithmetic puts it — the runner asserts only
that the chain is sound (gate PASS on honest evidence, gate REJECT on the
two mandated fabrications: a tampered R2 signal segment and a tampered R3
target segment).

Cost note: the sandbox's truncated-view defense is O(D^2 * N) — a factor
runs once on the E side and once inside the gate, so the dry-run takes
minutes. That cost is the lookahead defense working.

Usage: python examples/run_viewcheck.py
Offline and deterministic: a second run is byte-identical (fixed dates, no
timestamps, pure functions of the pinned fixtures).
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from qsa import deflation, engine, registry, snapshot, verify, viewcheck  # noqa: E402
from qsa.ingest import ingest_csv, ingest_series_csv  # noqa: E402
from qsa.sandbox import run_factor  # noqa: E402
from qsa.snapshot import sha256_bytes  # noqa: E402

FAMILY = "viewcheck"
CROSS_WINDOW_AS_OF = "2026-06-30"   # panel fixture as_of (deterministic)
SERIES_AS_OF = "2026-09-30"         # series fixture as_of (deterministic)

# ------------------------------------------------------------- factors ----
# Executable implementations of the frozen card faces (the H cards carry
# the registered pseudo-math; the E cards carry this code, the gate reruns
# it under the truncated-view sandbox). Each names its card.

VOL_CODE = '''def factor(closes, tickers, dates, i):
    out = {}
    lookback = 252  # H-001: stdev(daily_returns, lookback=252)
    for tk in tickers:
        row = closes.get(tk, {})
        vals = [row.get(d) for d in dates[-(lookback + 1):]]
        rets = []
        for a, b in zip(vals, vals[1:]):
            if a and b and a > 0:
                rets.append(b / a - 1.0)
        if len(rets) == lookback:
            m = sum(rets) / lookback
            out[tk] = (sum((r - m) ** 2 for r in rets) / lookback) ** 0.5
    return out
'''

MOM_CODE = '''def factor(closes, tickers, dates, i):
    out = {}
    lookback = 21  # H-002: rolling_sum(daily_returns, lookback=21)
    for tk in tickers:
        row = closes.get(tk, {})
        vals = [row.get(d) for d in dates[-(lookback + 1):]]
        rets = []
        for a, b in zip(vals, vals[1:]):
            if a and b and a > 0:
                rets.append(b / a - 1.0)
        if len(rets) == lookback:
            out[tk] = sum(rets)
    return out
'''

MOM121_CODE = '''def factor(closes, tickers, dates, i):
    out = {}
    long_lb, short_lb = 252, 21  # H-003: sum(ret,252) - sum(ret,21)
    for tk in tickers:
        row = closes.get(tk, {})
        vals = [row.get(d) for d in dates[-(long_lb + 1):]]
        rets = []
        for a, b in zip(vals, vals[1:]):
            if a and b and a > 0:
                rets.append(b / a - 1.0)
        if len(rets) == long_lb:
            out[tk] = sum(rets[:-short_lb]) - sum(rets[-short_lb:])
    return out
'''

TOM_PREM_CODE = '''def factor(closes, tickers, dates, i):
    out = {}
    k = 5          # H-005: is_last_k_trading_days_of_month(k=5)
    lookback = 252  # 12-month formation window (trading-day convention)
    past = dates[:i]
    if len(past) < lookback + 1:
        return {}
    win = past[-(lookback + 1):]
    groups = []
    cur = ""
    for pos, d in enumerate(win):
        m = d[:6]
        if m != cur:
            groups.append([pos])
            cur = m
        else:
            groups[-1].append(pos)
    is_tom = {}
    for grp in groups:
        start_pos = grp[0]
        if len(grp) > k:
            start_pos = grp[len(grp) - k]
        for pos in grp:
            if pos >= start_pos:
                is_tom[pos] = True
            else:
                is_tom[pos] = False
    for tk in tickers:
        row = closes.get(tk, {})
        tom_r, oth_r = [], []
        for pos in range(1, len(win)):
            a = row.get(win[pos - 1])
            b = row.get(win[pos])
            if a and b and a > 0:
                r = b / a - 1.0
                if is_tom[pos]:
                    tom_r.append(r)
                else:
                    oth_r.append(r)
        if len(tom_r) >= 10 and len(oth_r) >= 10:
            out[tk] = sum(tom_r) / len(tom_r) - sum(oth_r) / len(oth_r)
    return out
'''

MON_PREM_CODE = '''def factor(closes, tickers, dates, i):
    out = {}
    lookback = 252  # H-006: 52-week formation window (trading-day convention)
    past = dates[:i]
    if len(past) < lookback + 1:
        return {}
    win = past[-lookback:]
    is_mon = {}
    for pos, d in enumerate(win):
        y, m, q = int(d[:4]), int(d[4:6]), int(d[6:])
        if m < 3:
            m += 12
            y -= 1
        kk, jj = y % 100, y // 100
        h = (q + 13 * (m + 1) // 5 + kk + kk // 4 + jj // 4 + 5 * jj) % 7
        # Monday test, Zeller h (0=Sat, 1=Sun, 2=Mon, ...): Monday iff h==2,
        # i.e. (h+5)%7==0. Do NOT "fix" to (h+6)%7 — that selects h==1
        # (Sunday), which is empty on a Mon-Fri trading calendar and zeroes
        # out the Monday subsample (phase-2/3 interception, 2026-12).
        if (h + 5) % 7 == 0:  # one def per factor; gate side: date.weekday()==0
            is_mon[pos] = True
        else:
            is_mon[pos] = False
    for tk in tickers:
        row = closes.get(tk, {})
        mon_r, all_r = [], []
        for pos in range(1, len(win)):
            a = row.get(win[pos - 1])
            b = row.get(win[pos])
            if a and b and a > 0:
                r = b / a - 1.0
                all_r.append(r)
                if is_mon[pos]:
                    mon_r.append(r)
        if len(mon_r) >= 10 and len(all_r) >= 10:
            out[tk] = sum(mon_r) / len(mon_r) - sum(all_r) / len(all_r)
    return out
'''

OVERNIGHT_CODE = '''def factor(closes, opens, volumes, tickers, dates, i):
    out = {}
    lookback, lag = 21, 1  # H-008: rolling_mean(overnight, 21, lag=1)
    past = dates[:i]  # overnight realized strictly before today (lag=1)
    if len(past) < lookback + 1:
        return {}
    win = past[-(lookback + 1):]
    for tk in tickers:
        cl, op = closes.get(tk, {}), opens.get(tk, {})
        nights = []
        for pos in range(1, len(win)):
            c_prev = cl.get(win[pos - 1])
            o = op.get(win[pos])
            if c_prev and o and c_prev > 0:
                nights.append(o / c_prev - 1.0)
        if len(nights) == lookback:
            out[tk] = sum(nights) / lookback
    return out
'''

EXEC_FACTOR_CODES: dict[str, str] = {
    "H-001": VOL_CODE,
    "H-002": MOM_CODE,
    "H-003": MOM121_CODE,
    "H-005": TOM_PREM_CODE,
    "H-006": MON_PREM_CODE,
    "H-008": OVERNIGHT_CODE,
}
CROSS_CARDS = ("H-001", "H-002", "H-003", "H-004", "H-005", "H-006",
               "H-007", "H-008")
SERIES_CARDS = ("H-009", "H-010")


def _prepare(args: Any) -> tuple[Path, Path, Path, Path, Path, Path]:
    """Snapshots + registry copy + cards dir (idempotent, deterministic)."""
    data = Path(args.data)
    frozen = Path(args.frozen)
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)

    main_csv = data / "ashare_top300_main.csv"
    extra_csv = data / "ashare_top300_extra.csv"
    caps_csv = data / "replication_meta" / "monthly_caps.csv"
    index_csv = data / "viewcheck_series" / "index_daily.csv"
    north_csv = data / "viewcheck_series" / "northbound_daily.csv"
    for p in (main_csv, extra_csv, caps_csv, index_csv, north_csv):
        if not p.exists():
            print(f"missing fixture: {p}")
            raise SystemExit(2)

    # meta dir for the CROSS snapshot: monthly caps (V04 spec path) + the
    # extra panel verbatim (V07 EXT path) — both manifest-pinned, so a meta
    # swap breaks the snapshot hash exactly like a price swap (FIB-24/27).
    meta_dir = work / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(caps_csv, meta_dir / "monthly_caps.csv")
    shutil.copyfile(extra_csv, meta_dir / "extra_panel.csv")

    snap_cross = work / "snap_cross"
    if not (snap_cross / "MANIFEST.json").exists():
        dm0_path = data / "viewcheck_series" / "manifest.json"
        dm0 = (json.loads(dm0_path.read_text(encoding="utf-8"))
               if dm0_path.exists() else {})
        snap_id = dm0.get("snapshot_id", "viewcheck-cross-panel")
        ingest_csv(main_csv, snap_cross, volume_col="volume", open_col="open",
                   snapshot_id=snap_id, meta_dir=meta_dir)
    snap_series = work / "snap_series"
    if not (snap_series / "MANIFEST.json").exists():
        # real legs carry their own provenance manifest (units verbatim,
        # mechanical disclosure breakpoint = the fetched series' last date);
        # the synthetic fixture falls back to its registered annotations
        dm_path = data / "viewcheck_series" / "manifest.json"
        dm = (json.loads(dm_path.read_text(encoding="utf-8"))
              if dm_path.exists() else {})
        idx_f = dm.get("files", {}).get("index_daily.csv", {})
        nb_f = dm.get("files", {}).get("northbound_daily.csv", {})
        idx_units = idx_f.get("units") or {
            "close": "index points (synthetic seeded series)",
            "volume": "lots (synthetic seeded series)"}
        nb_units = nb_f.get("units") or {
            "north_money": "million CNY (synthetic seeded series)"}
        nb_bp = (nb_f.get("disclosure_breakpoint") or {}
                 ).get("northbound_daily") or "20240531"
        sid = dm.get("snapshot_id", "viewcheck-series")
        ingest_series_csv(index_csv, snap_series, name="index_daily",
                          value_cols=("close", "volume"),
                          snapshot_id=sid, units=idx_units)
        ingest_series_csv(north_csv, snap_series, name="northbound_daily",
                          value_cols=("north_money",),
                          snapshot_id=sid, units=nb_units,
                          disclosure_breakpoint=nb_bp)

    # the frozen registry is never mutated: experiments settle into a
    # verbatim copy, rebuilt fresh every run (rerunnable, deterministic)
    reg_path = work / "registry.jsonl"
    shutil.copyfile(frozen / "registry.jsonl", reg_path)

    cards_dir = work / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    return work, reg_path, cards_dir, snap_cross, snap_series, frozen / "cards"


def _evaluate_card(h: dict[str, Any], snap_cross: Path, snap_series: Path,
                   code: str | None, n_trials: int) -> tuple[dict[str, Any],
                                                             str]:
    """Mechanical evaluation through the card face's whitelisted route.
    Returns (E card, route label). The verdict is the family-deflated one
    the gate recomputes; the block verdicts stay standalone (n_trials=1),
    exactly like the phase-1 timeseries blocks."""
    if h["hyp_id"] in SERIES_CARDS:
        payload = viewcheck.evaluate_timeseries(snap_series, h)
        e = {
            "schema": "experiment_result",
            "exp_id": _exp_id(h["hyp_id"]),
            "hyp_id": h["hyp_id"],
            "window": h["window"],
            "oos_window": h.get("oos_window"),
            "snapshot_hash": snapshot.fingerprint(snap_series).manifest_hash,
            "engine": viewcheck.EVAL_ID,
            "metrics": payload["metrics"],
            "attribution": payload["attribution"],
            "timeseries_block": payload["timeseries_block"],
            "settled_at": SERIES_AS_OF,
        }
        e["verdict"], _ = deflation.deflated_evaluate(
            h["admission"], e["metrics"], n_trials)
        return e, "timeseries"
    spec = viewcheck.parse_cross_spec(h)
    if spec["factor_spec"] is not None:
        cb = viewcheck.cross_block(snap_cross, h)
        return _cross_card(h, snap_cross, cb, n_trials), \
            f"spec:{spec['factor_spec']['kind']}"
    if code is None:
        raise SystemExit(f"{h['hyp_id']}: no executable factor for the "
                         f"conditioned/target route")
    full = engine.load_frame(snap_cross)
    signal = run_factor(code, full.closes, full.tickers, full.dates,
                        full.volumes, full.opens)
    if spec["conditioning"] is None and spec["target"] is None:
        metrics = engine.evaluate_signal(
            engine.load_frame(snap_cross, h["window"]), signal)
        verdict, _ = deflation.deflated_evaluate(h["admission"], metrics,
                                                 n_trials)
        e = {
            "schema": "experiment_result",
            "exp_id": _exp_id(h["hyp_id"]),
            "hyp_id": h["hyp_id"],
            "window": h["window"],
            "oos_window": h.get("oos_window"),
            "snapshot_hash": snapshot.fingerprint(snap_cross).manifest_hash,
            "engine": engine.EVAL_ID,
            "factor_code": code,
            "factor_code_sha256": sha256_bytes(code.encode("utf-8")),
            "metrics": metrics,
            "verdict": verdict,
            "settled_at": CROSS_WINDOW_AS_OF,
        }
        return e, "engine"
    cb = viewcheck.cross_block(snap_cross, h, signal)
    return _cross_card(h, snap_cross, cb, n_trials, code=code), \
        ("conditioned:" + spec["conditioning"]["kind"]
         if spec["conditioning"] else "target:" + spec["target"]["kind"])


def _cross_card(h: dict[str, Any], snap: Path, cb: dict[str, Any],
                n_trials: int, code: str | None = None) -> dict[str, Any]:
    e: dict[str, Any] = {
        "schema": "experiment_result",
        "exp_id": _exp_id(h["hyp_id"]),
        "hyp_id": h["hyp_id"],
        "window": h["window"],
        "oos_window": h.get("oos_window"),
        "snapshot_hash": snapshot.fingerprint(snap).manifest_hash,
        "engine": viewcheck.CROSS_EVAL_ID,
        "metrics": dict(cb["summary"]),
        "cross_block": cb,
        "verdict": None,
        "settled_at": CROSS_WINDOW_AS_OF,
    }
    if code is not None:
        e["factor_code"] = code
        e["factor_code_sha256"] = sha256_bytes(code.encode("utf-8"))
    e["verdict"], _ = deflation.deflated_evaluate(h["admission"],
                                                  e["metrics"], n_trials)
    return e


def _exp_id(hyp_id: str) -> str:
    return "E-1" + hyp_id.split("-")[1]  # H-001 -> E-101


def main(argv: list[str]) -> int:
    ap = _argparse()
    args = ap.parse_args(argv)
    work, reg_path, cards_dir, snap_cross, snap_series, frozen_cards = \
        _prepare(args)
    reg = registry.Registry(reg_path)
    floor10 = deflation.bonferroni_tstat_floor(10)
    print(f"[family] {FAMILY}: terminal N=10 floor z={round(floor10, 4)} "
          f"{'(matches the registered N=10 bar)' if round(floor10, 4) == 2.807 else '(UNEXPECTED)'}")
    if round(floor10, 4) != 2.807:
        return 1

    results: list[dict[str, Any]] = []
    for n, hyp in enumerate(CROSS_CARDS + SERIES_CARDS, start=1):
        h = json.loads((frozen_cards / f"{hyp}.json").read_text(
            encoding="utf-8"))
        if not reg.has_hypothesis(hyp):
            print(f"[{hyp}] NOT registered — register-first violated")
            return 1
        n_trials = reg.n_trials(FAMILY) + 1
        e, route = _evaluate_card(h, snap_cross, snap_series,
                                  EXEC_FACTOR_CODES.get(hyp), n_trials)
        h_p = cards_dir / f"{hyp}.json"
        e_p = cards_dir / f"{e['exp_id']}.json"
        h_p.write_text(json.dumps(h, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        e_p.write_text(json.dumps(e, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        ok, errs = verify.gate(h_p, e_p,
                               snap_series if hyp in SERIES_CARDS
                               else snap_cross,
                               registry_path=reg_path)
        floor = deflation.bonferroni_tstat_floor(n_trials)
        if not ok:
            print(f"[{hyp}] gate FAILED on the honest card ({route}):")
            for line in errs[:5]:
                print(f"    - {line}")
            return 1
        trial = reg.settle_experiment(e, h)
        if trial != n_trials:
            print(f"[{hyp}] settlement trial {trial} != expected {n_trials}")
            return 1
        results.append({"hyp_id": hyp, "exp_id": e["exp_id"],
                        "route": route, "n_trials": n_trials,
                        "floor_z": round(floor, 4),
                        "verdict": e["verdict"]})
        print(f"[{hyp}] route={route} trials={n_trials} "
              f"floor_z={round(floor, 4)} gate=PASS "
              f"verdict={e['verdict']}")

    # --- mandated fabrications: the gate must reject both, by name --------
    failures = 0
    for hyp, section in (("H-004", "signal_segments"),
                         ("H-008", "target")):
        e = json.loads((cards_dir / f"{_exp_id(hyp)}.json")
                       .read_text(encoding="utf-8"))
        e["exp_id"] = "E-9" + hyp.split("-")[1]  # fresh ID: no settled clash
        seg = e["cross_block"][section]
        segs = seg["segments"] if section == "target" else seg
        flipped = list(segs[len(segs) // 2]["digest"])
        flipped[0] = "0" if flipped[0] != "0" else "1"
        segs[len(segs) // 2]["digest"] = "".join(flipped)
        bad_p = work / f"inj_{hyp}_{section}.json"
        bad_p.write_text(json.dumps(e, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")
        ok, errs = verify.gate(cards_dir / f"{hyp}.json", bad_p,
                               snap_cross, registry_path=reg_path)
        named = any(section in err for err in errs)
        caught = (not ok) and named
        print(f"[inject:{hyp}/{section}] gate "
              f"{'REJECTED' if caught else '*** PASSED ***'} — "
              f"{errs[0][:110] if errs else 'no error'}")
        if not caught:
            failures += 1

    print(f"[chain] {len(results)} cards settled into the family copy; "
          f"fabrication rejections: {2 - failures}/2")
    return 1 if failures else 0


def _argparse():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(REPO / "examples" / "data"))
    ap.add_argument("--frozen", default=str(REPO / "work" / "viewcheck"))
    ap.add_argument("--work", default=str(REPO / "work" / "viewcheck"
                                          / "dryrun"))
    return ap


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
