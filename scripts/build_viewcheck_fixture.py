#!/usr/bin/env python3
"""Build the Scenario B (viewcheck) time-series fixtures.

Two series CSVs, column faces written by design and never extended ad hoc:

* ``examples/data/viewcheck_series/index_daily.csv``      — date,close,volume
  (the index daily face; the pinned symbol is the SSE composite 000001.SH);
* ``examples/data/viewcheck_series/northbound_daily.csv`` — date,north_money
  (northbound flow, ending at the disclosure-segment end — the builder
  criterion: the fetched series ENDS where the disclosure regime ends).

Modes:

* default (synthetic, zero network, deterministic): seeded business-day
  series so CI and any fresh clone can rebuild the identical bytes. The
  synthetic convention is DECLARED in the manifest (business-day calendar,
  weekends skipped — real exchange holidays are not modeled; synthetic
  units, not fetched units). Nothing here pretends to be real data.
* ``--fetch`` (network, never in CI): requires TUSHARE_TOKEN in the
  environment (exits without it — tokens never live in the repo), fetches
  the index daily and northbound-flow faces from the same public interfaces
  the column faces are named after, and pins the disclosure breakpoint at
  the fetched series' last date. A fetched series that contradicts the
  breakpoint criterion FAILS the build — it is never silently patched.

Every mode writes ``manifest.json`` beside the CSVs with per-file sha256,
row counts, the seed (synthetic mode) and the pinned breakpoint, so the
pinning is auditable without reading the data.

Usage:
  python scripts/build_viewcheck_fixture.py            # synthetic, offline
  python scripts/build_viewcheck_fixture.py --check    # rebuild + byte-compare
  python scripts/build_viewcheck_fixture.py --fetch    # network, needs token
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "examples" / "data" / "viewcheck_series"

# Pinned domain (registered windows need exactly this coverage):
#   index  : 20210701..20260930 — the family's shared evaluation window,
#            V09's OOS slice (20260801:20260930) and V10's OOS slice end;
#   north  : 20210701..20240531 — the pre-break domain: in-sample
#            20210701:20231231, OOS 20240102:20240531, and the disclosure
#            breakpoint is the series' LAST date (2024-05-31 segment end).
INDEX_START, INDEX_END = date(2021, 7, 1), date(2026, 9, 30)
NORTH_START, NORTH_END = date(2021, 7, 1), date(2024, 5, 31)
DISCLOSURE_BREAKPOINT = "20240531"
SEED = 20261203
SYMBOL_PIN = "000001.SH"  # index leg pinned by the registered cards


def _business_days(start: date, end: date) -> list[str]:
    """Business-day calendar (weekends skipped) as YYYYMMDD strings.

    Deterministic and exchange-holiday-free — a declared synthetic
    convention, recorded in the manifest, never presented as real data."""
    out: list[str] = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            out.append(d.isoformat().replace("-", ""))
        d += timedelta(days=1)
    return out


def _synthetic_index(dates: list[str]) -> list[tuple[str, str, str]]:
    """Seeded close/volume walk. Deterministic given the seed and calendar."""
    rng = random.Random(SEED)
    close, rows = 3000.0, []
    for d in dates:
        close *= 1.0 + rng.uniform(-0.011, 0.012)
        vol = int(80_000_000 * (1.0 + rng.uniform(-0.35, 0.35)))
        rows.append((d, f"{close:.4f}", str(vol)))
    return rows


def _synthetic_north(dates: list[str]) -> list[tuple[str, str]]:
    """Seeded northbound-flow walk over the pre-break domain only."""
    rng = random.Random(SEED + 1)
    north, rows = 12_000.0, []
    for d in dates:
        north += rng.uniform(-900.0, 1_100.0)
        rows.append((d, f"{north:.2f}"))
    return rows


def _write_csv(path: Path, header: str, rows: list[tuple[str, ...]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [header, *(",".join(r) for r in rows)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_synthetic(out_dir: Path) -> dict:
    """Deterministic offline build; returns the manifest dict."""
    idx_dates = _business_days(INDEX_START, INDEX_END)
    nb_dates = _business_days(NORTH_START, NORTH_END)
    idx_rows = _synthetic_index(idx_dates)
    nb_rows = _synthetic_north(nb_dates)
    # builder criterion (c): the northbound series must END at the pinned
    # disclosure breakpoint; a contradiction fails the build, never patched.
    if nb_rows[-1][0] != DISCLOSURE_BREAKPOINT:
        raise SystemExit(
            f"builder FAIL: northbound last date {nb_rows[-1][0]} != pinned "
            f"disclosure breakpoint {DISCLOSURE_BREAKPOINT} — the fetched "
            f"series ends where the disclosure segment ends; a contradiction "
            f"is never silently patched")
    _write_csv(out_dir / "index_daily.csv", "date,close,volume", idx_rows)
    _write_csv(out_dir / "northbound_daily.csv", "date,north_money", nb_rows)
    return {
        "builder": "scripts/build_viewcheck_fixture.py (synthetic, offline)",
        "mode": "synthetic",
        "seed": SEED,
        "symbol_pin": {"index": SYMBOL_PIN,
                       "note": "synthetic seeded proxy series; the cards "
                               "pin the symbol in their convention blocks"},
        "calendar": "business days (weekends skipped; synthetic convention, "
                    "exchange holidays not modeled)",
        "disclosure_breakpoint": {
            "northbound_daily": DISCLOSURE_BREAKPOINT,
            "criterion": "the series' last date IS the disclosure-segment "
                         "end (builder criterion a); pre/post-break "
                         "incomparability is a declared convention gap",
        },
        "files": {
            "index_daily.csv": {
                "sha256": _sha256(out_dir / "index_daily.csv"),
                "rows": len(idx_rows),
                "start": idx_rows[0][0], "end": idx_rows[-1][0],
                "columns": ["date", "close", "volume"],
                "units": {"close": "index points (synthetic seeded series)",
                          "volume": "lots (synthetic seeded series)"},
            },
            "northbound_daily.csv": {
                "sha256": _sha256(out_dir / "northbound_daily.csv"),
                "rows": len(nb_rows),
                "start": nb_rows[0][0], "end": nb_rows[-1][0],
                "columns": ["date", "north_money"],
                "units": {"north_money":
                          "million CNY (synthetic seeded series)"},
            },
        },
    }


def fetch(out_dir: Path, cache_dir: Path) -> dict:
    """Network build (never in CI). Same column faces, real interfaces."""
    token = ""
    # token only ever comes from the environment; it is never printed
    import os
    token = os.environ.get("TUSHARE_TOKEN", "")
    if not token:
        raise SystemExit("set TUSHARE_TOKEN in the environment "
                         "(tokens never live in the repo)")
    try:
        import tushare  # type: ignore
    except ImportError:
        raise SystemExit("--fetch needs the tushare package (pip install "
                         "tushare); CI never takes this path")
    pro = tushare.pro_api(token)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / "viewcheck_fetch_cache.json"

    def _with_cache(name: str, fn) -> list[dict]:
        if cache.exists():
            data = json.loads(cache.read_text(encoding="utf-8"))
            if name in data:
                return data[name]
        data = json.loads(cache.read_text(encoding="utf-8")) \
            if cache.exists() else {}
        data[name] = fn()
        cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data[name]

    idx = _with_cache("index_daily", lambda: pro.index_daily(
        ts_code="000001.SH", start_date="20210701", end_date="20260930"))
    nb = _with_cache("moneyflow_hsgt", lambda: pro.moneyflow_hsgt(
        start_date="20210701", end_date=DISCLOSURE_BREAKPOINT))
    if not idx or not nb:
        raise SystemExit("fetch returned empty frames — builder FAIL")
    idx_rows = sorted((r["trade_date"], f"{float(r['close']):.4f}",
                       str(int(float(r["vol"])))) for r in idx)
    nb_rows = sorted((r["trade_date"], f"{float(r['north_money']):.2f}")
                     for r in nb)
    if nb_rows[-1][0] != DISCLOSURE_BREAKPOINT:
        raise SystemExit(
            f"builder FAIL: fetched northbound last date {nb_rows[-1][0]} != "
            f"the disclosure segment end {DISCLOSURE_BREAKPOINT} the builder "
            f"pins — the series and the breakpoint cognition contradict; "
            f"never silently patched")
    _write_csv(out_dir / "index_daily.csv", "date,close,volume", idx_rows)
    _write_csv(out_dir / "northbound_daily.csv", "date,north_money", nb_rows)
    return {
        "builder": "scripts/build_viewcheck_fixture.py (--fetch)",
        "mode": "fetch",
        "symbol_pin": {"index": SYMBOL_PIN},
        "disclosure_breakpoint": {
            "northbound_daily": nb_rows[-1][0],
            "criterion": "the fetched series' last date IS the "
                         "disclosure-segment end (builder criterion a)",
        },
        "files": {
            "index_daily.csv": {
                "sha256": _sha256(out_dir / "index_daily.csv"),
                "rows": len(idx_rows),
                "start": idx_rows[0][0], "end": idx_rows[-1][0],
                "columns": ["date", "close", "volume"],
                "units": {"close": "index points (as fetched)",
                          "volume": "lots (as fetched, interface-native)"},
            },
            "northbound_daily.csv": {
                "sha256": _sha256(out_dir / "northbound_daily.csv"),
                "rows": len(nb_rows),
                "start": nb_rows[0][0], "end": nb_rows[-1][0],
                "columns": ["date", "north_money"],
                "units": {"north_money":
                          "million CNY (as fetched, interface-native)"},
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--fetch", action="store_true",
                    help="network build (needs TUSHARE_TOKEN; never in CI)")
    ap.add_argument("--check", action="store_true",
                    help="rebuild the synthetic fixture in a temp dir and "
                         "verify the committed bytes + manifest hashes")
    ap.add_argument("--cache", default=str(Path("/tmp") /
                                           "viewcheck_fetch_cache.json"))
    args = ap.parse_args(argv)
    out_dir = Path(args.out)

    if args.check:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            man = build_synthetic(Path(td))
            committed = json.loads(
                (out_dir / "manifest.json").read_text(encoding="utf-8"))
            for name, entry in man["files"].items():
                disk = out_dir / name
                if _sha256(disk) != entry["sha256"]:
                    print(f"[check] FAIL {name}: disk bytes != rebuild")
                    return 1
                if committed.get("files", {}).get(name, {}).get("sha256") \
                        != entry["sha256"]:
                    print(f"[check] FAIL {name}: manifest sha256 stale")
                    return 1
            print("[check] OK: committed series are byte-identical to the "
                  "deterministic rebuild and the manifest hashes match")
            return 0

    man = fetch(out_dir, Path(args.cache)) if args.fetch \
        else build_synthetic(out_dir)
    (out_dir / "manifest.json").write_text(
        json.dumps(man, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8")
    for name, entry in man["files"].items():
        print(f"[build] {name}: {entry['rows']} rows, "
              f"sha256 {entry['sha256'][:12]}…")
    print(f"[build] breakpoint pinned: "
          f"{man['disclosure_breakpoint']['northbound_daily']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
