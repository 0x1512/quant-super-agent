#!/usr/bin/env python3
"""Fetch Binance USDⓈ-M perpetual public market data into a QSA snapshot.

RESEARCH DATA ONLY (red line 4): this script reads PUBLIC market-data
endpoints (klines, fundingRate) on Binance fapi — no authentication, no
SDK, no trading/broker/order interface exists here or anywhere it
calls. The output feeds the offline factor-research pipeline
(qsa.ingest), nothing else.

Why Binance perpetual (design OQ-4 default): the public fapi endpoints
are reachable with the standard library alone (red line 1: zero new
dependencies — no optional-dependencies extra is added in Phase 2; a
future SDK route would have to live behind ``[project.optional-dependencies]``
plus a lazy import with a clear install hint), which makes the
"1-minute to a fingerprinted snapshot" promise honest.

Structure (design §2.2): fetch and shape are SEPARATED so tests never
touch the network —

* ``fetch_klines`` / ``fetch_funding``  — the network face (paged,
  rate-limit sleep; deliberately NOT covered by tests: CI has zero
  outbound-network red line);
* ``klines_to_rows`` / ``funding_to_daily`` / ``write_csv`` — pure
  functions, deterministic given the same upstream window: rows are
  aggregated per UTC day (first open / max high / min low / last close /
  summed volume), sorted by date, formatted canonically (``.10g``), so
  the same upstream bytes re-run to a byte-identical CSV and the same
  snapshot SHA-256 fingerprint.

    python scripts/fetch_binance_perp.py --symbol BTCUSDT \
        --start 20240101 --end 20240601 --with-funding \
        --csv-out work/btcusdt.csv --snapshot-dir work/snap-btcusdt
"""
from __future__ import annotations

import argparse
import csv
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:      # run-from-anywhere: qsa stays importable
    sys.path.insert(0, str(REPO_ROOT))

FAPI_BASE = "https://fapi.binance.com"
PAGE_LIMIT = 1000                       # fapi klines page size
PAGE_SLEEP_S = 0.5                      # polite pacing between pages


# ------------------------------------------------------------- network face
def _ms(yyyymmdd: str) -> int:
    """YYYYMMDD → epoch ms at UTC midnight (the panel's day boundary)."""
    dt = datetime.strptime(yyyymmdd, "%Y%m%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _get(path: str, params: dict[str, object]) -> object:
    url = FAPI_BASE + path + "?" + "&".join(
        f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(url, headers={"User-Agent": "qsa-research"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        import json
        return json.loads(resp.read())


def fetch_klines(symbol: str, interval: str, start_ms: int,
                 end_ms: int) -> list[list]:
    """All klines in [start, end], paging on the startTime cursor."""
    out: list[list] = []
    cursor = start_ms
    while cursor <= end_ms:
        page = _get("/fapi/v1/klines", {
            "symbol": symbol, "interval": interval, "startTime": cursor,
            "endTime": end_ms, "limit": PAGE_LIMIT})
        if not page:
            break
        out.extend(page)
        last_open = int(page[-1][0])
        if len(page) < PAGE_LIMIT or last_open >= end_ms:
            break
        cursor = last_open + 1          # next page resumes after the last
        time.sleep(PAGE_SLEEP_S)
    return out


def fetch_funding(symbol: str, start_ms: int, end_ms: int) -> list[dict]:
    """All funding-rate events in [start, end] (public, no auth)."""
    return _get("/fapi/v1/fundingRate", {
        "symbol": symbol, "startTime": start_ms, "endTime": end_ms,
        "limit": 1000})


# --------------------------------------------------------------- pure face
def _day(open_time_ms: int) -> str:
    return datetime.fromtimestamp(open_time_ms / 1000,
                                  tz=timezone.utc).strftime("%Y%m%d")


def klines_to_rows(payload: list[list], *, ticker: str) -> list[dict[str, str]]:
    """Canned fapi klines → canonical daily rows (pure, order-fixed).

    Sub-daily intervals aggregate per UTC day: first open, max high,
    min low, last close, summed volume. Output is sorted by date and
    formatted with the ingest convention (``.10g``) — the same payload
    always produces the same bytes."""
    ordered = sorted(payload, key=lambda k: int(k[0]))
    daily: dict[str, dict[str, float]] = {}
    for k in ordered:
        day = _day(int(k[0]))
        o, h, low, c, v = (float(k[1]), float(k[2]), float(k[3]),
                           float(k[4]), float(k[5]))
        cell = daily.get(day)
        if cell is None:
            daily[day] = {"open": o, "high": h, "low": low, "close": c,
                          "volume": v}
            continue
        cell["high"] = max(cell["high"], h)
        cell["low"] = min(cell["low"], low)
        cell["close"] = c               # last close wins (payload is sorted)
        cell["volume"] += v
    return [{"date": day, "ticker": ticker,
             "open": format(cell["open"], ".10g"),
             "high": format(cell["high"], ".10g"),
             "low": format(cell["low"], ".10g"),
             "close": format(cell["close"], ".10g"),
             "volume": format(cell["volume"], ".10g")}
            for day, cell in sorted(daily.items())]


def funding_to_daily(payload: list[dict]) -> dict[str, str]:
    """fundingRate events → summed daily funding per UTC day (pure).

    Funding accrues per interval; the day's total is what a daily panel
    carries. Same-shape determinism as the klines path."""
    daily: dict[str, float] = {}
    for ev in sorted(payload, key=lambda e: int(e.get("fundingTime", 0))):
        day = _day(int(ev["fundingTime"]))
        daily[day] = daily.get(day, 0.0) + float(ev["fundingRate"])
    return {day: format(v, ".10g") for day, v in sorted(daily.items())}


def write_csv(path: Path, rows: list[dict[str, str]],
              funding: dict[str, str] | None = None) -> None:
    """Canonical CSV (newline fixed, header fixed) — the ingest input."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = ["date", "ticker", "open", "high", "low", "close", "volume"]
    if funding is not None:
        header.append("funding_rate")
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            cells = [row["date"], row["ticker"], row["open"], row["high"],
                     row["low"], row["close"], row["volume"]]
            if funding is not None:
                # a day without a funding event is a gap, not a zero —
                # the all-or-nothing panel rule refuses partial columns,
                # so the funding column is written only when every row
                # has a value (caller drops short windows)
                cells.append(funding.get(row["date"], ""))
            writer.writerow(cells)


# ------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Binance perpetual public data → QSA snapshot "
                    "(research only; no trading interface)")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--start", required=True, help="YYYYMMDD (UTC)")
    ap.add_argument("--end", required=True, help="YYYYMMDD (UTC, inclusive)")
    ap.add_argument("--interval", default="1d",
                    help="fapi interval (default 1d; sub-daily aggregates)")
    ap.add_argument("--with-funding", action="store_true",
                    help="add the daily-aggregated funding_rate panel column")
    ap.add_argument("--csv-out", default="work/binance_perp.csv")
    ap.add_argument("--snapshot-dir", default="work/snapshot-binance-perp")
    ap.add_argument("--fee-per-side-bps", type=float, default=None)
    ap.add_argument("--slippage-per-side-bps", type=float, default=None)
    a = ap.parse_args(argv)

    from qsa import ingest                      # local import: offline core
    start_ms, end_ms = _ms(a.start), _ms(a.end)
    print(f"[fetch] {a.symbol} klines {a.start}..{a.end} "
          f"interval={a.interval}", flush=True)
    klines = fetch_klines(a.symbol, a.interval, start_ms, end_ms)
    rows = klines_to_rows(klines, ticker=f"{a.symbol}-PERP")
    funding = None
    if a.with_funding:
        print(f"[fetch] fundingRate events", flush=True)
        funding = funding_to_daily(fetch_funding(a.symbol, start_ms, end_ms))
        missing = [r["date"] for r in rows if r["date"] not in funding]
        if missing:
            # panel columns are all-or-nothing: a funding column that
            # skips days would poison the snapshot, so short coverage
            # refuses loudly instead of writing gaps
            raise SystemExit(
                f"funding coverage missing for {len(missing)} days "
                f"(first: {missing[0]}, last: {missing[-1]}); drop "
                f"--with-funding or narrow the window")
    write_csv(Path(a.csv_out), rows, funding)
    print(f"[fetch] {len(rows)} daily rows -> {a.csv_out}", flush=True)
    info = ingest.ingest_csv(
        Path(a.csv_out), Path(a.snapshot_dir), snapshot_id=a.symbol,
        volume_col="volume", open_col="open", high_col="high",
        low_col="low", funding_rate_col=("funding_rate"
                                         if funding is not None else None),
        fee_per_side_bps=a.fee_per_side_bps,
        slippage_per_side_bps=a.slippage_per_side_bps)
    print(f"[fetch] snapshot ok: {info.manifest['rows']} rows, "
          f"manifest_hash {info.manifest_hash} (cite this in the "
          f"experiment card's PIT chain)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
