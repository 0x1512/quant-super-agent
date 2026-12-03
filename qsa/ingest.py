"""User-data ingestion — turn your own price CSV into a legal snapshot.

Local-first by design: the file never leaves your machine; the tool only
adds the discipline (canonical format, strict validation, MANIFEST with
content hashes) that the snapshot fingerprint and the verify gate require.
Accepts a CSV with columns date, ticker, close (volume optional; ISO dates
or YYYYMMDD; extra columns are ignored). Everything the factory does on a
synthetic snapshot works unchanged on yours.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any

from .snapshot import SnapshotInfo, canonical_json, fingerprint, sha256_file


def _norm_date(raw: str, where: str) -> str:
    s = raw.strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            from datetime import datetime
            return datetime.strptime(s, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError(f"{where}: date {raw!r} is neither YYYY-MM-DD nor YYYYMMDD")


def _num(raw: str, where: str) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{where}: {raw!r} is not numeric") from None


def ingest_csv(csv_path: Path, out_dir: Path, *, snapshot_id: str | None = None,
               date_col: str = "date", ticker_col: str = "ticker",
               close_col: str = "close", volume_col: str | None = None,
               open_col: str | None = None,
               high_col: str | None = None, low_col: str | None = None,
               amount_col: str | None = None, vwap_col: str | None = None,
               funding_rate_col: str | None = None,
               per_side_bps: float | None = None,
               fee_per_side_bps: float | None = None,
               slippage_per_side_bps: float | None = None,
               meta_dir: Path | None = None
               ) -> SnapshotInfo:
    """Validate a user price CSV and materialize a snapshot directory.

    ``meta_dir`` (v1.0 replication): optional directory of auxiliary CSVs
    (e.g. ``monthly_caps.csv``, ``industries.csv``) copied verbatim into
    ``<snapshot>/meta/`` and pinned by the manifest's content hashes — the
    replication gate recomputes neutralized metrics from them, so a meta
    swap breaks the fingerprint exactly like a price swap.

    offense line: high/low/amount/vwap are optional all-or-nothing
    panel columns, same semantics as open — present on every row or not
    requested at all. They unlock the range/liquidity factor families
    (qsa/factorlib.py) on snapshots that carry them; older snapshots
    load unchanged and those families simply don't build.

    v0.3.0 Phase 2 (dim 8), purely additive (red line 2):

    * ``funding_rate`` joins the all-or-nothing panel mechanism (perpetual
      funding, aggregated per day by the producer). It rides the manifest's
      ``files`` hash like every other column, so the SHA-256 PIT
      fingerprint covers it for free. Phase 2 pins the COLUMN ONLY — no
      funding-aware backtest consumes it yet (design OQ-6 default).
    * costs v2: ``fee_per_side_bps`` + ``slippage_per_side_bps`` land as
      SEPARATE manifest keys. The legacy single ``per_side_bps`` stays
      readable forever (see :func:`effective_per_side_bps`); giving the
      legacy key AND either v2 key is an ambiguity error, not a merge."""
    csv_path, out_dir = Path(csv_path), Path(out_dir)
    panels: list[tuple[str, str | None]] = [("high", high_col),
                                            ("low", low_col),
                                            ("amount", amount_col),
                                            ("vwap", vwap_col),
                                            ("funding_rate",
                                             funding_rate_col)]
    with csv_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        for need in (date_col, ticker_col, close_col):
            if need not in cols:
                raise ValueError(f"CSV must have a '{need}' column (found: {cols})")
        for name, col in panels:
            if col is not None and col not in cols:
                raise ValueError(f"CSV must have a {col!r} column for the "
                                 f"{name} panel (found: {cols})")
        rows: list[tuple[str, str, str, str, str, dict[str, str]]] = []
        seen: dict[tuple[str, str], int] = {}
        for n, row in enumerate(reader, start=2):
            where = f"row {n}"
            d = _norm_date(row[date_col], where)
            tk = (row[ticker_col] or "").strip()
            if not tk:
                raise ValueError(f"{where}: empty ticker")
            close = _num(row[close_col], where)
            key = (d, tk)
            if key in seen:
                raise ValueError(f"{where}: duplicate (date, ticker) {key}, "
                                 f"first seen on row {seen[key]}")
            seen[key] = n
            vol = ""
            if volume_col and volume_col in row and (row[volume_col] or "").strip():
                vol = str(int(_num(row[volume_col], where)))
            op = ""
            if open_col:
                if open_col not in row or not (row[open_col] or "").strip():
                    raise ValueError(f"{where}: open_col {open_col!r} missing/empty "
                                     "- opens must be present on every row or "
                                     "not requested at all")
                op = format(_num(row[open_col], where), ".10g")
            extra: dict[str, str] = {}
            for name, col in panels:
                if col is None:
                    continue
                if col not in row or not (row[col] or "").strip():
                    raise ValueError(f"{where}: {name} column {col!r} "
                                     "missing/empty - panel columns are "
                                     "all-or-nothing")
                extra[name] = format(_num(row[col], where), ".10g")
            rows.append((d, tk, format(close, ".10g"), vol, op, extra))
    if not rows:
        raise ValueError("CSV contains no data rows")
    rows.sort(key=lambda r: (r[0], r[1]))

    (out_dir / "daily").mkdir(parents=True, exist_ok=True)
    prices = out_dir / "daily" / "prices.csv"
    has_vol = any(r[3] for r in rows)
    has_open = any(r[4] for r in rows)
    if has_open and not all(r[4] for r in rows):
        raise ValueError("opens present on some rows but missing on others - "
                         "the open column is all-or-nothing (v3 factors need it)")
    panel_names = [name for name, _ in panels
                   if any(r[5].get(name) for r in rows)]
    for name in panel_names:
        if not all(r[5].get(name) for r in rows):
            raise ValueError(f"{name} present on some rows but missing on "
                             "others - panel columns are all-or-nothing")
    with prices.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        header = ["date", "ticker", "close"] \
            + (["open"] if has_open else []) + (["volume"] if has_vol else []) \
            + panel_names
        writer.writerow(header)
        for d, tk, close, vol, op, extra in rows:
            cells = [d, tk, close]
            if has_open:
                cells.append(op)
            if has_vol:
                cells.append(vol)
            for name in panel_names:
                cells.append(extra[name])
            writer.writerow(cells)

    dates = sorted({r[0] for r in rows})
    tickers = sorted({r[1] for r in rows})
    manifest: dict[str, Any] = {
        "format": 1,
        "snapshot_id": snapshot_id or "user-supplied",
        "generator": "qsa.ingest (user-supplied data; never leaves the machine)",
        "seed": None,
        "tickers": len(tickers),
        "days": len(dates),
        "start": dates[0],
        "as_of": dates[-1],
        "rows": len(rows),
        "files": {"daily/prices.csv": sha256_file(prices)},
    }
    if meta_dir is not None:
        meta_dir = Path(meta_dir)
        metas = sorted(p for p in meta_dir.glob("*.csv")) if meta_dir.is_dir() else []
        if not metas:
            raise ValueError(f"meta_dir {meta_dir}: no CSVs found — either "
                             "pass a directory with meta CSVs or omit meta_dir")
        (out_dir / "meta").mkdir(parents=True, exist_ok=True)
        for src in metas:
            dst = out_dir / "meta" / src.name
            dst.write_bytes(src.read_bytes())
            manifest["files"][f"meta/{src.name}"] = sha256_file(dst)
        manifest["meta"] = [m.name for m in metas]
    if per_side_bps is not None and (fee_per_side_bps is not None
                                     or slippage_per_side_bps is not None):
        # costs v1 and v2 together = two different answers to one
        # question. Refuse the ambiguity instead of merging silently.
        raise ValueError("pass EITHER legacy per_side_bps OR the v2 pair "
                         "(fee_per_side_bps + slippage_per_side_bps), "
                         "never both")
    if (fee_per_side_bps is not None) != (slippage_per_side_bps is not None):
        raise ValueError("costs v2 needs BOTH fee_per_side_bps AND "
                         "slippage_per_side_bps (a fee without its "
                         "slippage is a half answer)")
    if per_side_bps is not None:
        if isinstance(per_side_bps, bool) or not isinstance(per_side_bps, (int, float)) \
                or per_side_bps < 0:
            raise ValueError("per_side_bps must be a non-negative number")
        manifest["costs"] = {"per_side_bps": float(per_side_bps)}
    elif fee_per_side_bps is not None:
        for name, v in (("fee_per_side_bps", fee_per_side_bps),
                        ("slippage_per_side_bps", slippage_per_side_bps)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"{name} must be a non-negative number")
        manifest["costs"] = {"fee_per_side_bps": float(fee_per_side_bps),
                             "slippage_per_side_bps":
                                 float(slippage_per_side_bps)}
    (out_dir / "MANIFEST.json").write_bytes(canonical_json(manifest) + b"\n")
    return fingerprint(out_dir)


def ingest_series_csv(csv_path: Path, out_dir: Path, *, name: str,
                      value_cols: tuple[str, ...],
                      snapshot_id: str | None = None,
                      units: dict[str, str] | None = None,
                      note: str | None = None,
                      disclosure_breakpoint: str | None = None
                      ) -> SnapshotInfo:
    """Ingest a single-series CSV into ``<snapshot>/series/<name>.csv``.

    The viewcheck time-series plane (Scenario B): index/northbound daily
    files land INSIDE the panel snapshot's manifest, pinned by content hash
    exactly like meta files — the fingerprint reconciliation covers them,
    so a series swap breaks the snapshot hash like a price swap.

    The column face is written by design (``date`` + *value_cols*, nothing
    else); deviations are refused, not absorbed. ``units`` declares the
    series' units verbatim (never guessed); ``disclosure_breakpoint`` pins
    the disclosure-segment end date and must equal the series' last date —
    the builder criterion: the fetched series ENDS where the disclosure
    regime ends, and any contradiction fails the ingest instead of being
    silently patched.

    Merging into an existing snapshot updates the manifest in place (same
    canonical-JSON discipline); the fingerprint returned is the merged
    snapshot's."""
    csv_path, out_dir = Path(csv_path), Path(out_dir)
    if not value_cols:
        raise ValueError("value_cols must name at least one column")
    rows: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    with csv_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        expected = ["date", *value_cols]
        if cols != expected:
            raise ValueError(
                f"{csv_path}: column face must be exactly {expected} "
                f"(found: {cols}) — the series column face is written by "
                f"design and is not extended ad hoc")
        for n, row in enumerate(reader, start=2):
            where = f"{csv_path.name} row {n}"
            d = _norm_date(row["date"], where)
            if d in seen:
                raise ValueError(f"{where}: duplicate date {d}")
            seen.add(d)
            values = [format(_num(row[c], where), ".10g")
                      for c in value_cols]
            rows.append((d, values))
    if not rows:
        raise ValueError(f"{csv_path}: contains no data rows")
    rows.sort(key=lambda r: r[0])

    series_dir = out_dir / "series"
    series_dir.mkdir(parents=True, exist_ok=True)
    dst = series_dir / f"{name}.csv"
    with dst.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(expected)
        for d, values in rows:
            writer.writerow([d, *values])

    manifest_path = out_dir / "MANIFEST.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {"format": 1, "snapshot_id": snapshot_id or "user-supplied",
                    "generator": "qsa.ingest (user-supplied data; never "
                                 "leaves the machine)", "seed": None,
                    "start": rows[0][0], "as_of": rows[-1][0], "rows": 0,
                    "files": {}}
        if snapshot_id:
            manifest["snapshot_id"] = snapshot_id
    manifest["files"][f"series/{name}.csv"] = sha256_file(dst)
    series = manifest.setdefault("series", [])
    if name not in series:
        series.append(name)
    manifest["series"] = sorted(series)
    meta = manifest.setdefault("series_meta", {})
    entry: dict[str, Any] = {"columns": list(value_cols),
                             "start": rows[0][0], "as_of": rows[-1][0],
                             "rows": len(rows),
                             "sha256": manifest["files"][f"series/{name}.csv"]}
    if units:
        entry["units"] = dict(units)
    if note:
        entry["note"] = note
    if disclosure_breakpoint is not None:
        bp = _norm_date(str(disclosure_breakpoint), "disclosure_breakpoint")
        if bp != rows[-1][0]:
            raise ValueError(
                f"{name}: disclosure_breakpoint {bp} != the series' last "
                f"date {rows[-1][0]} — the builder criterion is that the "
                f"fetched series ENDS at the disclosure segment end; a "
                f"contradiction fails here, it is never silently patched")
        entry["disclosure_breakpoint"] = bp
    meta[name] = entry
    manifest["start"] = min(manifest.get("start", rows[0][0]),
                            *[m["start"] for m in meta.values()])
    manifest["as_of"] = max(manifest.get("as_of", rows[-1][0]),
                            *[m["as_of"] for m in meta.values()])
    if "daily/prices.csv" not in manifest["files"]:
        # series-only snapshot: rows counts series rows; a panel snapshot's
        # row count stays the panel's (this ingest adds files, not prices)
        manifest["rows"] = sum(m["rows"] for m in meta.values())
    (out_dir / "MANIFEST.json").write_bytes(canonical_json(manifest) + b"\n")
    return fingerprint(out_dir)


def effective_per_side_bps(manifest: dict[str, Any]) -> float | None:
    """The one read-side entry point for a manifest's per-side cost.

    v2 manifests (``fee_per_side_bps`` + ``slippage_per_side_bps``)
    answer with the SUM — the tradeable-metrics layer consumes one
    number; the split stays in the manifest for audits. Legacy
    manifests (single ``per_side_bps``) answer unchanged. No costs key
    at all → None (the caller falls back to its own explicit default,
    e.g. backtest.DEFAULT_FEE_ONE_SIDE — never a silent convention)."""
    costs = manifest.get("costs") or {}
    if "fee_per_side_bps" in costs or "slippage_per_side_bps" in costs:
        fee = costs.get("fee_per_side_bps", 0.0)
        slip = costs.get("slippage_per_side_bps", 0.0)
        return float(fee) + float(slip)
    if "per_side_bps" in costs:
        return float(costs["per_side_bps"])
    return None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m qsa.ingest <prices.csv> <snapshot-dir>")
        return 2
    prices = Path(args[0])
    out_dir = Path(args[1])
    try:
        info = ingest_csv(prices, out_dir)
    except ValueError as exc:
        print(f"ingest rejected: {exc}")
        return 1
    print(f"snapshot ok: {info.manifest['rows']} rows, "
          f"{info.manifest['tickers']} tickers, sha256 {info.manifest_hash}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
