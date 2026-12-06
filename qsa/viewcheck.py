"""Whitelisted time-series evaluator for the viewcheck scenario (B).

The scenario's index/northbound views are evaluated by THIS module only: the
card carries no factor code (a code-on-card would be a second, unpinned
implementation of the same claim). Every number a time-series E card reports
lives in ``E.timeseries_block`` and is recomputed by the verify gate from the
pinned snapshot series plus the hypothesis card's pre-registered spec — so a
phantom or rescaled block metric, or a verdict computed at a lag that was
never registered, cannot survive the gate.

Metric keys are the engine's keys (``rankic_mean`` / ``rankic_tstat`` /
``n_dates`` / ``coverage``) so admission, deflation and the gate's OOS branch
work unchanged:

- ``rankic_mean``  = mean of the monthly block-corr series;
- ``rankic_tstat`` = mean / (sd / sqrt(n)) over the same series;
- ``n_dates``      = number of monthly blocks in the evaluation window;
- ``coverage``     = share of the window's trading days where the
  (signal_{t-k}, target_t) pair is complete (both series present).

Spec grammar (strict whitelist; anything else is a hard error, never a guess
— a view whose spec does not fit is out of scope by the selection protocol,
it does not get a bespoke parser):

- signal:  ``<base>_z<W>(t-<K>)``  with base in {index_vol, north_money};
- target:  ``index_(fwd_)ret_<H>d(t)`` — the index close's return over the
  past <H> trading days realized at t: close_t / close_{t-H} - 1.

- Label routing (the feasibility label is a data-plane contract, not prose):
``TS-INDEX`` must signal from index volume (``series/index_daily.csv``);
``TS-NORTHBOUND`` must signal from northbound flow
(``series/northbound_daily.csv``). A label that does not match the parsed
data plane is a gate error.

Transforms (the only two, pinned here):

- z-score:   z_i = (v_i - mean(v[i-W:i])) / pstdev(v[i-W:i]) over the W
  values strictly before i; 0.0 when that window is constant; defined from
  position W on (warmup may reach before the evaluation window);
- forward return: r_t = close_t / close_{t-H} - 1 over trading positions.

Block convention: monthly. Inside a month, every trading day t with a
complete pair (signal z at the date lag positions earlier, target at t)
contributes one (x, y) pair; the block correlation is the Pearson
correlation of those pairs, computed twice (implementation A hand-rolled,
implementation B ``statistics.correlation``) and refused unless the two
agree to 1e-12. Months with fewer than two complete pairs are skipped (the
gap shows up in ``coverage``, never in a silent zero).
"""
from __future__ import annotations

import math
import re
from datetime import date
from pathlib import Path
from statistics import StatisticsError, correlation, fmean, pstdev
from typing import Any

from . import admission, engine, replication
from .snapshot import canonical_json, fingerprint, sha256_bytes

EVAL_ID = "qsa-viewcheck-eval-1.0.0"

#: the whitelisted evaluator for the CROSS-side spec paths (R2 factor spec,
#: R3 target spec, conditioned subsample). The series-plane evaluator keeps
#: :data:`EVAL_ID`; each E card pins exactly one evaluator id.
CROSS_EVAL_ID = "qsa-viewcheck-cross-eval-1.0.0"

#: dual-implementation agreement tolerance for a block correlation
BLOCK_CORR_TOL = 1e-12

#: lags shown in the display-only lag curve (the verdict binds the
#: registered lag only — computing a verdict at any other lag is a gate
#: error, not an option)
LAG_CURVE_LAGS = tuple(range(0, 11))

#: a month needs at least this many complete pairs to carry a correlation
MIN_BLOCK_PAIRS = 2

_SIGNAL_RE = re.compile(r"^([a-z_]+)_z(\d+)\(t-(\d+)\)$")
_TARGET_RE = re.compile(r"^index_(?:fwd_)?ret_(\d+)d\(t\)$")
_WINDOW_RE = re.compile(r"^\d{8}:\d{8}$")

#: label -> the only signal base that label may read (data-plane contract;
#: base spellings are the registered card strings, verbatim)
_LABEL_SIGNAL_BASE = {"TS-INDEX": "index_vol",
                      "TS-NORTHBOUND": "north_money"}

#: signal base -> (series file stem, column) the base reads
_SIGNAL_BASE_SOURCE = {
    "index_vol": ("index_daily", "volume"),
    "north_money": ("northbound_daily", "north_money"),
}


class ViewcheckError(ValueError):
    """Raised for every refusal; the message is gate-report safe."""


# ---------------------------------------------------------------- spec


def parse_spec(h: dict[str, Any]) -> dict[str, Any]:
    """Parse the pre-registered time-series spec from a hypothesis card.

    Reads ONLY registered fields (``view.feasibility.label``,
    ``view.direction.{sign,signal,target}``, ``window``) against the strict
    whitelist grammar. Any deviation raises — the gate treats a spec it
    cannot parse as an out-of-scope card, not as something to guess.
    """
    view = h.get("view")
    if not isinstance(view, dict):
        raise ViewcheckError(
            "H.view: missing view block — time-series evaluation is "
            "spec-driven and refuses to improvise one")
    feasibility = view.get("feasibility")
    label = feasibility.get("label") if isinstance(feasibility, dict) else None
    if label not in _LABEL_SIGNAL_BASE:
        raise ViewcheckError(
            f"H.view.feasibility.label {label!r} is not a time-series label "
            f"(expected one of {sorted(_LABEL_SIGNAL_BASE)})")
    direction = view.get("direction")
    if not isinstance(direction, dict):
        raise ViewcheckError("H.view.direction: must be an object "
                             "{sign, signal, target}")
    sign = direction.get("sign")
    if sign not in ("pos", "neg"):
        raise ViewcheckError(f"H.view.direction.sign {sign!r} is not "
                             f"'pos' or 'neg'")
    signal = direction.get("signal")
    m = _SIGNAL_RE.match(signal) if isinstance(signal, str) else None
    if m is None:
        raise ViewcheckError(
            f"H.view.direction.signal {signal!r} does not match the "
            f"whitelisted grammar '<base>_z<W>(t-<K>)' — spec not "
            f"expressible, the view is out of scope for the series plane")
    base, z_win, lag = m.group(1), int(m.group(2)), int(m.group(3))
    if base != _LABEL_SIGNAL_BASE[label]:
        raise ViewcheckError(
            f"label/data-plane mismatch: label {label} must signal from "
            f"{_LABEL_SIGNAL_BASE[label]}, card claims {base}")
    if z_win < 2:
        raise ViewcheckError(f"z window {z_win} is degenerate (< 2)")
    target = direction.get("target")
    t = _TARGET_RE.match(target) if isinstance(target, str) else None
    if t is None:
        raise ViewcheckError(
            f"H.view.direction.target {target!r} does not match the "
            f"whitelisted grammar 'index_(fwd_)ret_<H>d(t)'")
    horizon = int(t.group(1))
    window = h.get("window")
    if not isinstance(window, str) or not _WINDOW_RE.match(window):
        raise ViewcheckError(
            f"H.window {window!r} must be 'YYYYMMDD:YYYYMMDD'")
    return {"label": label, "sign": sign, "signal_base": base,
            "z_window": z_win, "lag": lag, "target_horizon": horizon,
            "window": window}


# -------------------------------------------------------------- series


def load_series(snapshot_dir: str | Path, stem: str) -> dict[str, dict[str, float]]:
    """Load a pinned series CSV (``series/<stem>.csv``) from the snapshot.

    The file must be listed in the manifest (content-hash pinned, so the
    fingerprint reconciliation covers it exactly like a price file). Returns
    {column: {date: value}} with dates as YYYYMMDD strings sorted by
    position in the file (the file is written sorted; the loader re-sorts
    and refuses duplicates anyway).
    """
    info = fingerprint(snapshot_dir)
    rel = f"series/{stem}.csv"
    if rel not in info.manifest.get("files", {}):
        raise ViewcheckError(
            f"snapshot does not pin {rel} — the time-series evaluation "
            f"reads only manifest-pinned series files")
    import csv
    path = Path(snapshot_dir) / rel
    cols: dict[str, dict[str, float]] = {}
    seen: set[str] = set()
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames or []
        if "date" not in header:
            raise ViewcheckError(f"{rel}: no 'date' column")
        for n, row in enumerate(reader, start=2):
            raw = (row.get("date") or "").strip()
            date = raw.replace("-", "")
            if len(date) != 8 or not date.isdigit():
                raise ViewcheckError(f"{rel} row {n}: bad date {raw!r}")
            if date in seen:
                raise ViewcheckError(f"{rel} row {n}: duplicate date {date}")
            seen.add(date)
            for col in header:
                if col == "date":
                    continue
                cell = (row.get(col) or "").strip()
                try:
                    value = float(cell)
                except ValueError:
                    raise ViewcheckError(
                        f"{rel} row {n}: {col}={cell!r} is not numeric") from None
                cols.setdefault(col, {})[date] = value
    if not cols:
        raise ViewcheckError(f"{rel}: no data rows")
    return cols


# ---------------------------------------------------------- transforms


def zscore_rolling(values: list[float], w: int) -> list[float | None]:
    """Rolling z-score against the W values strictly before each position.

    Defined from position W on (warmup uses pre-window data); a constant
    trailing window has no spread, so z is 0.0 there — pinned convention,
    shared by the card build and the gate recompute.
    """
    out: list[float | None] = [None] * len(values)
    for i in range(w, len(values)):
        win = values[i - w:i]
        sd = pstdev(win)
        out[i] = 0.0 if sd == 0 else (values[i] - fmean(win)) / sd
    return out


def forward_return(values: list[float], horizon: int) -> list[float | None]:
    """Return over the past *horizon* trading positions realized at t:
    values[t] / values[t - horizon] - 1."""
    out: list[float | None] = [None] * len(values)
    for i in range(horizon, len(values)):
        base = values[i - horizon]
        out[i] = None if base == 0 else values[i] / base - 1.0
    return out


# ------------------------------------------------------------ corr core


def _pearson_a(x: list[float], y: list[float]) -> float:
    """Implementation A: hand-rolled Pearson."""
    mx, my = fmean(x), fmean(y)
    dx = [a - mx for a in x]
    dy = [b - my for b in y]
    num = sum(a * b for a, b in zip(dx, dy))
    den = (sum(a * a for a in dx) ** 0.5) * (sum(b * b for b in dy) ** 0.5)
    return num / den if den else 0.0


def _pearson_b(x: list[float], y: list[float]) -> float:
    """Implementation B: the stdlib's correlation."""
    try:
        return correlation(x, y)
    except StatisticsError:
        return 0.0


def leadlag_block_corr(signal: dict[str, float], target: dict[str, float],
                       dates: list[str], lag_k: int
                       ) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Monthly lead-lag block correlations (the whitelisted primitive).

    For each calendar date t in *dates* the pair is (signal at the date lag
    positions earlier on the signal series' own calendar, target at t).
    Pairs are grouped by month of t; each month with >= MIN_BLOCK_PAIRS
    complete pairs carries one Pearson correlation computed twice
    (implementations A and B must agree to BLOCK_CORR_TOL else the run
    refuses to emit a number).

    Returns (blocks, counters) where blocks = [{month, corr_a, corr_b, n}]
    in month order and counters = {"paired_days", "skipped_blocks"}.
    """
    sig_dates = sorted(signal)
    sig_pos = {d: i for i, d in enumerate(sig_dates)}
    by_month: dict[str, list[tuple[float, float]]] = {}
    paired = 0
    for t in dates:
        i = sig_pos.get(t)
        if i is None or i - lag_k < 0:
            continue
        x = signal.get(sig_dates[i - lag_k])
        y = target.get(t)
        if x is None or y is None:
            continue
        by_month.setdefault(t[:6], []).append((x, y))
        paired += 1
    blocks: list[dict[str, Any]] = []
    skipped = 0
    for month in sorted(by_month):
        pairs = by_month[month]
        if len(pairs) < MIN_BLOCK_PAIRS:
            skipped += 1
            continue
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        a = _pearson_a(xs, ys)
        b = _pearson_b(xs, ys)
        if abs(a - b) > BLOCK_CORR_TOL:
            raise ViewcheckError(
                f"block {month}: dual-implementation corr disagreement "
                f"({a!r} vs {b!r}) — refusing to emit a number")
        blocks.append({"month": month, "corr_a": a, "corr_b": b,
                       "n": len(pairs)})
    return blocks, {"paired_days": paired, "skipped_blocks": skipped}


def block_summary(blocks: list[dict[str, Any]], n_window_days: int
                  ) -> dict[str, float]:
    """Engine-aligned metric keys from the block-corr series."""
    if not blocks:
        return {"rankic_mean": 0.0, "rankic_tstat": 0.0, "n_dates": 0,
                "coverage": 0.0}
    corrs = [b["corr_a"] for b in blocks]
    mean = fmean(corrs)
    sd = pstdev(corrs) if len(corrs) > 1 else 0.0
    paired = sum(b["n"] for b in blocks)
    coverage = paired / n_window_days if n_window_days else 0.0
    return {
        "rankic_mean": round(mean, 6),
        "rankic_tstat": round(mean / (sd / len(corrs) ** 0.5), 6)
        if sd > 0 else 0.0,
        "n_dates": len(blocks),
        "coverage": round(coverage, 6),
    }


# ------------------------------------------------- registered family bar

#: the registered standalone significance bar spellings on the frozen card
#: faces (registration_record.bars_note: "standalone |rankic_tstat| >= 2.0
#: baseline (V06 stricter x5-corrected 2.5758 ...) + family Bonferroni floor
#: max(standalone, z_N)"). Two registered forms exist; anything else is a
#: two-stories refusal, never a guess.
_STANDALONE_BAR_RE = re.compile(
    r"\|rankic_tstat\|\s*>=\s*([0-9]+(?:\.[0-9]+)?)")
_STANDALONE_BAR_BASELINE_RE = re.compile(
    r"^baseline\s+([0-9]+(?:\.[0-9]+)?)\s+binds")


def parse_standalone_bar(h: dict[str, Any]) -> float | None:
    """Machine-read the registered standalone significance bar off a
    hypothesis card's ``view.significance.standalone_bar`` face line
    (U2 ruling 2026-12-06: the registered family bar is
    ``max(standalone, z_N)``, so this floor must enter the admission
    arithmetic at N=1 too, not only the Bonferroni floor at N>=2).

    Returns None for cards that register no significance block (all
    non-viewcheck scenarios keep their exact historical behavior); raises
    for a card that carries the block in an unregistered spelling."""
    view = h.get("view")
    if not isinstance(view, dict):
        return None
    sig = view.get("significance")
    if not isinstance(sig, dict):
        return None
    face = sig.get("standalone_bar")
    if not isinstance(face, str) or not face.strip():
        raise ViewcheckError(
            "H.view.significance.standalone_bar is present but not a "
            "registered bar string — two stories")
    m = _STANDALONE_BAR_RE.search(face) or _STANDALONE_BAR_BASELINE_RE.search(face)
    if m is None:
        raise ViewcheckError(
            f"H.view.significance.standalone_bar {face!r} matches no "
            f"registered bar spelling — the face must declare "
            f"'|rankic_tstat| >= <bar>' (or the N5 'baseline <bar> binds' "
            f"form) for the family bar to be mechanical")
    bar = float(m.group(1))
    if bar <= 0:
        raise ViewcheckError(
            f"standalone bar {bar} is degenerate (<= 0)")
    return bar


# ----------------------------------------------------------- evaluation


def _series_views(snapshot_dir: str | Path, spec: dict[str, Any]
                  ) -> tuple[dict[str, float], dict[str, float], list[str]]:
    """Load the pinned series the spec reads and build the transformed
    (signal z, target return) maps keyed by calendar date."""
    sig_stem, sig_col = _SIGNAL_BASE_SOURCE[spec["signal_base"]]
    sig_series = load_series(snapshot_dir, sig_stem)
    if sig_col not in sig_series:
        raise ViewcheckError(f"series/{sig_stem}.csv has no {sig_col!r} "
                             f"column")
    idx = load_series(snapshot_dir, "index_daily")
    if "close" not in idx:
        raise ViewcheckError("series/index_daily.csv has no 'close' column")
    w_start, _, w_end = spec["window"].partition(":")
    calendar = sorted(d for d in idx["close"] if w_start <= d <= w_end)
    if len(calendar) < 2:
        raise ViewcheckError(
            f"window {spec['window']} covers {len(calendar)} index trading "
            f"days — nothing to evaluate")
    sig_dates = sorted(sig_series[sig_col])
    z = zscore_rolling([sig_series[sig_col][d] for d in sig_dates],
                       spec["z_window"])
    signal = {d: z[i] for i, d in enumerate(sig_dates) if z[i] is not None}
    idx_dates = sorted(idx["close"])
    rets = forward_return([idx["close"][d] for d in idx_dates],
                          spec["target_horizon"])
    target = {d: rets[i] for i, d in enumerate(idx_dates)
              if rets[i] is not None}
    return signal, target, calendar


def compute_block(snapshot_dir: str | Path, spec: dict[str, Any]
                  ) -> dict[str, Any]:
    """The timeseries_block for *spec*: lag + block corrs + summary +
    verdict (verdict = the hypothesis's own admission bar at the registered
    lag, standalone n_trials=1 — the family-deflated verdict stays the
    gate's business on E.metrics)."""
    signal, target, calendar = _series_views(snapshot_dir, spec)
    blocks, counters = leadlag_block_corr(signal, target, calendar,
                                         spec["lag"])
    summary = block_summary(blocks, len(calendar))
    return {"lag": spec["lag"], "block_corrs": blocks,
            "summary": summary, "coverage_counters": counters}


def recompute_timeseries_block(snapshot_dir: str | Path,
                               h: dict[str, Any]) -> dict[str, Any]:
    """The gate-side recompute of E.timeseries_block from the pinned
    series + the card's registered spec (verdict included)."""
    spec = parse_spec(h)
    block = compute_block(snapshot_dir, spec)
    verdict, _ = admission.evaluate(h.get("admission", {}),
                                   block["summary"])
    return {"lag": block["lag"], "block_corrs": block["block_corrs"],
            "summary": block["summary"], "verdict": verdict}


def evaluate_timeseries(snapshot_dir: str | Path, h: dict[str, Any]
                        ) -> dict[str, Any]:
    """Full evaluation payload for a time-series view card:
    {"engine", "metrics", "attribution", "timeseries_block"}.

    ``attribution.lag_curve`` is display-only by design — the verdict binds
    the registered lag only, and the gate never compares the curve.
    """
    spec = parse_spec(h)
    block = compute_block(snapshot_dir, spec)
    verdict, _ = admission.evaluate(h.get("admission", {}),
                                   block["summary"])
    ts_block = {"lag": block["lag"], "block_corrs": block["block_corrs"],
                "summary": block["summary"], "verdict": verdict}
    curve = {str(k): compute_block(snapshot_dir, dict(spec, lag=k))
             ["summary"]["rankic_mean"] for k in LAG_CURVE_LAGS}
    return {"engine": EVAL_ID, "metrics": dict(block["summary"]),
            "attribution": {"lag_curve": curve},
            "timeseries_block": ts_block}


def diagnose_lag(snapshot_dir: str | Path, h: dict[str, Any],
                 shipped: dict[str, Any]) -> int | None:
    """If *shipped* (a timeseries_block) recomputes exactly at some lag
    other than the registered one, return that lag — the mechanical
    lag-swap diagnosis; None means the numbers match no lag (phantom)."""
    spec = parse_spec(h)
    for k in LAG_CURVE_LAGS:
        if k == spec["lag"]:
            continue
        trial = dict(spec, lag=k)
        block = compute_block(snapshot_dir, trial)
        verdict, _ = admission.evaluate(h.get("admission", {}),
                                       block["summary"])
        if (shipped.get("lag") == spec["lag"]
                and shipped.get("block_corrs") == block["block_corrs"]
                and shipped.get("summary") == block["summary"]
                and shipped.get("verdict") == verdict):
            return k
    return None


# ------------------------------------------------------------ B9 emitter


def b9_row(h: dict[str, Any], e: dict[str, Any],
           gate_errors: list[str] | None = None,
           n_trials: int = 1) -> dict[str, Any]:
    """One mechanical row of the 'circulated claim vs mechanical verdict'
    table (B9): verdict, evidence chain, and where the story broke.

    Every field is read off registered/produced artifacts — the row adds no
    opinion. ``story_break`` names the first mechanical reason the claim
    failed (or deflation), or is None when the claim survived every bar.
    """
    view = h.get("view") or {}
    metrics = e.get("metrics") or {}
    verdict, reasons = admission.evaluate(h.get("admission", {}), metrics)
    chain = {
        "snapshot_hash": e.get("snapshot_hash"),
        "engine": e.get("engine"),
        "evaluator": (view.get("feasibility") or {}).get("evaluator"),
        "window": h.get("window"),
        "n_trials": n_trials,
        "metrics": {k: metrics.get(k) for k in
                    ("rankic_mean", "rankic_tstat", "n_dates", "coverage")},
    }
    block = e.get("timeseries_block")
    if isinstance(block, dict):
        chain["timeseries_block_lag"] = block.get("lag")
    story_break = None
    if gate_errors:
        story_break = f"gate: {gate_errors[0]}"
    elif reasons and verdict != "pass":
        story_break = "; ".join(reasons)
    return {
        "view_id": view.get("view_id"),
        "hyp_id": h.get("hyp_id"),
        "claim_verbatim": view.get("claim_verbatim"),
        "source": view.get("source"),
        "label": (view.get("feasibility") or {}).get("label"),
        "verdict": e.get("verdict"),
        "mechanical_verdict": verdict,
        "evidence_chain": chain,
        "story_break": story_break,
    }


def honest_failure_rate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The failure rate as-is (B7): failed views are the product, the rate
    is reported, never tuned. Counts mechanical verdicts; 'inconclusive'
    (sample too thin) is reported separately and never folded into pass."""
    n = len(rows)
    fail = sum(1 for r in rows if r["mechanical_verdict"] == "fail")
    inconclusive = sum(1 for r in rows
                       if r["mechanical_verdict"] == "inconclusive")
    return {"n_views": n, "fail": fail, "inconclusive": inconclusive,
            "pass": n - fail - inconclusive,
            "failure_rate": round(fail / n, 6) if n else 0.0}


def render_b9_markdown(rows: list[dict[str, Any]]) -> str:
    """Render the B9 table (markdown). Claims are quoted verbatim and
    escaped only for pipe characters; long claims are truncated in the
    TABLE for readability while ``claim_verbatim`` on each row stays
    verbatim (the table is a view, the row is the record)."""
    lines = ["| view | verdict | mechanical | where the story broke |",
             "|---|---|---|---|"]
    for r in rows:
        claim = str(r.get("claim_verbatim") or "").replace("|", "\\|")
        if len(claim) > 60:
            claim = claim[:57] + "..."
        broke = str(r.get("story_break") or "unbroken (claim survived "
                                            "the mechanical bar)")
        broke = broke.replace("|", "\\|")
        if len(broke) > 120:
            broke = broke[:117] + "..."
        lines.append(f"| {r.get('view_id')} {claim} | {r.get('verdict')} | "
                     f"{r.get('mechanical_verdict')} | {broke} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CROSS-side whitelist paths (R2 factor spec / R3 target spec / ruling-#4
# conditioned subsample). The frozen card face carries the semantics as
# structured lines; this module is the only implementation, the gate
# recomputes from the pinned snapshot, and nothing else is trusted.
# ---------------------------------------------------------------------------

#: dual-implementation agreement tolerance for a daily rank IC
CROSS_IC_TOL = 1e-12

#: a scored day needs at least this many complete pairs (the engine's rule)
MIN_CROSS_NAMES = 5

_CONDITION_TOM_RE = re.compile(
    r"is_last_k_trading_days_of_month\(k=(\d+)\)")
_CONDITION_WEEKDAY_RE = re.compile(r"weekday==([A-Za-z]{3})")
_TARGET_INTRADAY_RE = re.compile(
    r"^\s*target\s*=\s*close_i\s*/\s*open_i\s*-\s*1\s*(?:#.*)?$", re.M)
_SPEC_CAP_RE = re.compile(
    r"^\s*factor_i\s*=\s*ln\(cap_proxy_month\(i\)\)\s*#\s*(.*)$", re.M)
_SPEC_EXT_BREAKOUT_RE = re.compile(
    r"breakout_i\s*=\s*close_i\s*>\s*rolling_max\(high_i\s*,\s*"
    r"lookback=(\d+)\)")
_SPEC_EXT_SURGE_RE = re.compile(
    r"vol_surge_i\s*=\s*volume_i\s*>=\s*2\s*\*\s*"
    r"rolling_mean\(volume_i\s*,\s*lookback=(\d+)\)")
_CAP_TRANSFORM = "ln(cap_proxy) merge-as-of monthly"

_WEEKDAY_INDEX = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4}


def parse_cross_spec(h: dict[str, Any]) -> dict[str, Any]:
    """Machine-read the whitelisted CROSS-path semantics off the frozen card
    face. Returns ``{"conditioning", "target", "factor_spec"}`` (each None or
    a spec dict). Non-CROSS cards (no ``view`` block, or a series-grammar
    direction object) parse to all-None; anything that declares one of these
    paths must do so consistently — a card that tells two stories is refused,
    never guessed."""
    empty = {"conditioning": None, "target": None, "factor_spec": None}
    view = h.get("view")
    if not isinstance(view, dict):
        return dict(empty)
    if isinstance(view.get("direction"), dict):
        return dict(empty)  # series-grammar card: the parse_spec route owns it
    if view.get("direction") not in ("pos", "neg"):
        raise ViewcheckError(
            f"H.view.direction {view.get('direction')!r} is not a "
            f"CROSS direction ('pos'/'neg')")
    code = h.get("factor_code")
    if not isinstance(code, str) or not code.strip():
        return dict(empty)
    conditioning = None
    m = _CONDITION_TOM_RE.search(code)
    wd = _CONDITION_WEEKDAY_RE.search(code)
    if m and wd:
        raise ViewcheckError(
            "H.factor_code declares two conditioning rules "
            "(turn-of-month and weekday) — the face must carry exactly one")
    if m:
        conditioning = {"kind": "tom", "k": int(m.group(1))}
        if conditioning["k"] < 1:
            raise ViewcheckError(
                f"conditioning k={conditioning['k']} is degenerate (< 1)")
    elif wd:
        day = wd.group(1)[:1].upper() + wd.group(1)[1:].lower()
        if day not in _WEEKDAY_INDEX:
            raise ViewcheckError(
                f"conditioning weekday {wd.group(1)!r} is not a trading day")
        conditioning = {"kind": "weekday", "day": day}
    evaluator = str((view.get("feasibility") or {}).get("evaluator") or "")
    declared = "conditioned subsample" in evaluator
    if (conditioning is None) != (not declared):
        if conditioning is None:
            raise ViewcheckError(
                "the card's evaluator declares a conditioned subsample but "
                "the face carries no conditioning rule — two stories")
        raise ViewcheckError(
            "the face carries a conditioning rule but the card's evaluator "
            "does not declare the conditioned subsample — two stories")
    target = None
    if _TARGET_INTRADAY_RE.search(code):
        target = {"kind": "intraday", "expr": "close/open-1"}
    factor_spec = None
    cap = _SPEC_CAP_RE.search(code)
    if cap:
        if "merge-as-of monthly" not in cap.group(1):
            raise ViewcheckError(
                "the cap-proxy face line must declare the merge-as-of "
                "monthly meta convention (Scenario A lineage) in its "
                "comment — it does not")
        factor_spec = {"kind": "engine_cap_proxy",
                       "transform": _CAP_TRANSFORM}
    else:
        bk = _SPEC_EXT_BREAKOUT_RE.search(code)
        sg = _SPEC_EXT_SURGE_RE.search(code)
        if bk or sg:
            if not (bk and sg) or "EXT: uses extra.high" not in code:
                raise ViewcheckError(
                    "the breakout/surge face is half-declared — the EXT "
                    "spec needs both lines and the extra.high marker")
            factor_spec = {
                "kind": "engine_ext_breakout",
                "transform": (f"close>rolling_max(high,{bk.group(1)}) & "
                              f"volume>=2*rolling_mean(volume,{sg.group(1)})"),
                "lookback": int(bk.group(1)),
                "volume_lookback": int(sg.group(1)),
            }
    return {"conditioning": conditioning, "target": target,
            "factor_spec": factor_spec}


# ------------------------------------------------------- spec-path signals


def load_extra_highs(snapshot_dir: str | Path) -> dict[str, dict[str, float]]:
    """Load the pinned extra panel's ``high`` column from
    ``meta/extra_panel.csv`` (verbatim copy of the derived extra fixture,
    pinned by the manifest like every meta file). The EXT spec path reads
    the high column ONLY — the card's declared verdict plane."""
    info = fingerprint(snapshot_dir)
    rel = "meta/extra_panel.csv"
    if rel not in info.manifest.get("files", {}):
        raise ViewcheckError(
            f"snapshot does not pin {rel} — the EXT spec path refuses to "
            f"read an unpinned panel")
    import csv
    highs: dict[str, dict[str, float]] = {}
    with (Path(snapshot_dir) / rel).open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames or []
        for need in ("date", "ticker", "high"):
            if need not in header:
                raise ViewcheckError(f"{rel}: no {need!r} column")
        for n, row in enumerate(reader, start=2):
            d = (row.get("date") or "").strip().replace("-", "")
            tk = (row.get("ticker") or "").strip()
            if len(d) != 8 or not d.isdigit() or not tk:
                raise ViewcheckError(f"{rel} row {n}: bad date/ticker")
            try:
                highs.setdefault(tk, {})[d] = float(row["high"])
            except (TypeError, ValueError):
                raise ViewcheckError(
                    f"{rel} row {n}: high is not numeric") from None
    if not highs:
        raise ViewcheckError(f"{rel}: no data rows")
    return highs


def _signal_digest(rows: dict[str, dict[str, float]]) -> str:
    """Byte-stable content digest of one segment of a matrix-valued series."""
    return sha256_bytes(canonical_json(
        {d: {tk: round(v, 8) for tk, v in row.items()}
         for d, row in sorted(rows.items())}))


def build_spec_signal(snapshot_dir: str | Path, spec: dict[str, Any],
                      frame: "engine.Frame"
                      ) -> tuple[dict[str, dict[str, float]], list[dict]]:
    """The whitelisted signal for a spec-path card, built from the pinned
    snapshot ONLY (the card ships no sandbox code). Returns the signal
    matrix plus per-month content-digest segments the gate compares —
    a signal nobody computed from the pinned meta cannot ship a matching
    segment, and a meta swap breaks the manifest hash first (FIB-24/27)."""
    dates, tickers = frame.dates, frame.tickers
    signal: dict[str, dict[str, float]] = {tk: {} for tk in tickers}
    by_month: dict[str, dict[str, dict[str, float]]] = {}
    if spec["kind"] == "engine_cap_proxy":
        # Scenario A lineage: the monthly caps meta, merged as-of the month
        # (every date of a month reads that month's caps row — the same
        # convention the replication gate recomputes neutralized metrics
        # from), transform ln() — the registered size proxy.
        meta = replication.load_monthly_meta(snapshot_dir)
        caps = meta.get("caps") or {}
        for d in dates:
            month_caps = caps.get(d[:6]) or {}
            for tk in tickers:
                cap = month_caps.get(tk)
                if cap is not None and cap > 0:
                    signal[tk][d] = math.log(cap)
                    by_month.setdefault(d[:6], {}).setdefault(
                        d, {})[tk] = math.log(cap)
    elif spec["kind"] == "engine_ext_breakout":
        highs = load_extra_highs(snapshot_dir)
        lb = spec["lookback"]
        vlb = spec["volume_lookback"]
        if lb < 2 or vlb < 2:
            raise ViewcheckError(
                "EXT spec lookbacks are degenerate (< 2)")
        for tk in tickers:
            hi, vol = highs.get(tk, {}), frame.volumes.get(tk, {})
            cl = frame.closes.get(tk, {})
            for i, d in enumerate(dates):
                if i < max(lb, vlb):
                    continue
                past = dates[i - lb:i]
                vpast = dates[i - vlb:i]
                window = [hi.get(p) for p in past]
                vwindow = [vol.get(p) for p in vpast]
                c = cl.get(d)
                v = vol.get(d)
                if (c is None or v is None
                        or any(w is None for w in window)
                        or any(w is None for w in vwindow)):
                    continue  # an unjudgeable day stays unnamed — coverage gap
                breakout = c > max(window)
                vmean = fmean(vwindow)
                surge = vmean > 0 and v >= 2.0 * vmean
                flag = 1.0 if (breakout and surge) else 0.0
                signal[tk][d] = flag
                by_month.setdefault(d[:6], {}).setdefault(d, {})[tk] = flag
    else:
        raise ViewcheckError(
            f"factor_spec kind {spec['kind']!r} is not on the whitelist — "
            f"the spec path refuses to improvise a signal")
    segments = [{"month": m, "digest": _signal_digest(rows),
                 "n_days": len(rows)}
                for m, rows in sorted(by_month.items())]
    return signal, segments


def recompute_spec_card(snapshot_dir: str | Path,
                        h: dict[str, Any]) -> dict[str, Any]:
    """Gate-side recompute for a spec-path card (R2): signal from the pinned
    meta/panel per the registered spec, metrics through the default engine
    harness (close-to-close, byte-invariant), standalone verdict at
    n_trials=1 — every section the E card ships, recomputed. Returns
    ``{"spec", "summary", "signal_segments", "verdict"}`` (the same section
    names the cross_block contract carries)."""
    spec = parse_cross_spec(h).get("factor_spec")
    if spec is None:
        raise ViewcheckError(
            "spec-path recompute: the frozen card face declares no "
            "whitelisted factor spec — the E card's spec matches no "
            "registered semantics")
    frame = engine.load_frame(snapshot_dir, h.get("window"))
    signal, segments = build_spec_signal(snapshot_dir, spec, frame)
    metrics = engine.evaluate_signal(frame, signal)
    verdict, _ = admission.evaluate(h.get("admission", {}), metrics)
    return {"spec": spec, "summary": metrics, "signal_segments": segments,
            "verdict": verdict}


# ------------------------------------------------- conditioned/target plane


def _condition_mask(dates: list[str],
                    rule: dict[str, Any] | None) -> set[str] | None:
    """The registered conditioning mask, mechanically derived from the date
    column (calendar arithmetic — no price data, no guessing)."""
    if rule is None:
        return None
    if rule["kind"] == "weekday":
        want = _WEEKDAY_INDEX[rule["day"]]
        return {d for d in dates
                if date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday() == want}
    if rule["kind"] == "tom":
        k = rule["k"]
        by_month: dict[str, list[str]] = {}
        for d in dates:
            by_month.setdefault(d[:6], []).append(d)
        mask: set[str] = set()
        for month, ds in by_month.items():
            if len(ds) < k:
                raise ViewcheckError(
                    f"month {month} has {len(ds)} trading days — fewer than "
                    f"the registered turn-of-month window k={k}")
            mask.update(ds[-k:])
        return mask
    raise ViewcheckError(
        f"conditioning kind {rule['kind']!r} is not on the whitelist — "
        f"the evaluator refuses to improvise a subsample")


def _spearman_b(xs: list[float], ys: list[float]) -> float | None:
    """Implementation B: stdlib correlation over the engine's average ranks.
    None = degenerate day (zero spread in the ranks) — not scored, exactly
    like the engine skips it."""
    try:
        return correlation(engine._ranks(xs), engine._ranks(ys))
    except StatisticsError:
        return None


def evaluate_cross(frame: "engine.Frame",
                   signal: dict[str, dict[str, float]],
                   spec: dict[str, Any]) -> dict[str, Any]:
    """Whitelisted CROSS evaluation with the registered target and
    conditioning semantics, engine-aligned metric keys:

    - target None            : next-day close-to-close (the engine's pairing);
    - target intraday (R3)   : same-day ``close/open - 1`` — the registered
      target, read off the card face, never a silent close-to-close
      downgrade;
    - conditioning (ruling 4): only the mask's days are scored, and
      ``n_dates`` / ``coverage`` live INSIDE the subsample.

    Each scored day's rank IC is computed twice (engine spearman vs stdlib
    correlation on the same average ranks) and refused on >1e-12
    disagreement. Returns ``{metrics, ic_segments, conditioning, target}``
    where ``conditioning``/``target`` carry the recompute-ready block
    sections (mask segments; per-month content digests of the intraday
    target series)."""
    dates, tickers = frame.dates, frame.tickers
    mask = _condition_mask(dates, spec.get("conditioning"))
    intraday = (spec.get("target") or {}).get("kind") == "intraday"
    ics: list[float] = []
    coverages: list[float] = []
    ic_by_month: dict[str, list[float]] = {}
    for i, d in enumerate(dates):
        if mask is not None and d not in mask:
            continue
        ids, xs, ys = [], [], []
        for tk in tickers:
            v = signal.get(tk, {}).get(d)
            if v is None:
                continue
            if intraday:
                o = frame.opens.get(tk, {}).get(d)
                c = frame.closes.get(tk, {}).get(d)
                if o is None or c is None or o <= 0:
                    continue
                y = c / o - 1.0
            else:
                if i + 1 >= len(dates):
                    continue
                c_now = frame.closes.get(tk, {}).get(d)
                c_fwd = frame.closes.get(tk, {}).get(dates[i + 1])
                if c_now is None or c_fwd is None or c_now <= 0:
                    continue
                y = c_fwd / c_now - 1.0
            ids.append(tk)
            xs.append(float(v))
            ys.append(y)
        if len(xs) < MIN_CROSS_NAMES:
            continue
        a = engine.spearman(xs, ys)
        b = _spearman_b(xs, ys)
        if a is None or b is None:
            continue  # degenerate day (no rank spread): not scored
        if abs(a - b) > CROSS_IC_TOL:
            raise ViewcheckError(
                f"daily rank IC dual-implementation disagreement on {d} "
                f"({a!r} vs {b!r}) — refusing to emit a number")
        ics.append(a)
        coverages.append(len(xs) / len(tickers))
        ic_by_month.setdefault(d[:6], []).append(a)
    if not ics:
        raise ViewcheckError(
            "no evaluation day produced an IC (signal too sparse for the "
            "registered window/mask)")
    mean = fmean(ics)
    sd = pstdev(ics) if len(ics) > 1 else 0.0
    metrics = {
        "rankic_mean": round(mean, 6),
        "rankic_tstat": round(mean / (sd / len(ics) ** 0.5), 6)
        if sd > 0 else 0.0,
        "n_dates": len(ics),
        "coverage": round(fmean(coverages), 6),
    }
    ic_segments = [{"month": m, "n_days": len(v),
                    "ic_mean": round(fmean(v), 6)}
                   for m, v in sorted(ic_by_month.items())]
    conditioning = None
    if mask is not None:
        by_month: dict[str, list[str]] = {}
        for d in sorted(mask):
            by_month.setdefault(d[:6], []).append(d)
        conditioning = dict(spec["conditioning"])
        conditioning["segments"] = [
            {"month": m, "n_days": len(ds), "first": ds[0], "last": ds[-1]}
            for m, ds in sorted(by_month.items())]
    target = None
    if intraday:
        tgt_by_month: dict[str, dict[str, dict[str, float]]] = {}
        for d in dates:
            row: dict[str, float] = {}
            for tk in tickers:
                o = frame.opens.get(tk, {}).get(d)
                c = frame.closes.get(tk, {}).get(d)
                if o is None or c is None or o <= 0:
                    continue
                row[tk] = round(c / o - 1.0, 8)
            if row:
                tgt_by_month.setdefault(d[:6], {})[d] = row
        target = dict(spec["target"])
        target["segments"] = [
            {"month": m, "n_days": len(rows),
             "digest": _signal_digest(rows)}
            for m, rows in sorted(tgt_by_month.items())]
    return {"metrics": metrics, "ic_segments": ic_segments,
            "conditioning": conditioning, "target": target}


def recompute_cross(snapshot_dir: str | Path, h: dict[str, Any],
                    signal: dict[str, dict[str, float]]) -> dict[str, Any]:
    """Gate-side recompute for a conditioned/target card: the sandbox signal
    (already recomputed from ``factor_code`` by the caller) is evaluated
    under the card face's registered semantics; every block section the E
    card ships is recomputed here."""
    spec = parse_cross_spec(h)
    if spec["conditioning"] is None and spec["target"] is None:
        raise ViewcheckError(
            "cross recompute: the frozen card face declares neither a "
            "conditioning rule nor a target spec — the default engine "
            "route owns this card, not the whitelist")
    ev = evaluate_cross(engine.load_frame(snapshot_dir, h.get("window")),
                        signal, spec)
    verdict, _ = admission.evaluate(h.get("admission", {}), ev["metrics"])
    return {"summary": ev["metrics"], "ic_segments": ev["ic_segments"],
            "conditioning": ev["conditioning"], "target": ev["target"],
            "verdict": verdict}


def cross_block(snapshot_dir: str | Path, h: dict[str, Any],
                signal: dict[str, dict[str, float]] | None = None
                ) -> dict[str, Any]:
    """The E card's ``cross_block`` — every section the gate compares,
    produced by exactly the functions the gate recomputes with."""
    spec = parse_cross_spec(h)
    if spec["factor_spec"] is not None:
        re = recompute_spec_card(snapshot_dir, h)
        return {"evaluator": engine.EVAL_ID, "spec": dict(re["spec"]),
                "signal_segments": re["signal_segments"],
                "summary": dict(re["summary"]), "verdict": re["verdict"]}
    if signal is None:
        raise ViewcheckError(
            "cross_block: the conditioned/target route needs the sandbox "
            "signal matrix")
    re = recompute_cross(snapshot_dir, h, signal)
    return {"evaluator": CROSS_EVAL_ID,
            "conditioning": re["conditioning"], "target": re["target"],
            "ic_segments": re["ic_segments"], "summary": dict(re["summary"]),
            "verdict": re["verdict"]}


def recompute_cross_block(snapshot_dir: str | Path, h: dict[str, Any],
                          signal: dict[str, dict[str, float]] | None = None
                          ) -> dict[str, Any]:
    """The gate-side recompute of ``cross_block`` (both routes)."""
    return cross_block(snapshot_dir, h, signal)


__all__ = ["EVAL_ID", "CROSS_EVAL_ID", "ViewcheckError", "parse_spec",
           "parse_cross_spec", "parse_standalone_bar", "load_series",
           "load_extra_highs", "zscore_rolling", "forward_return",
           "leadlag_block_corr", "block_summary", "compute_block",
           "recompute_timeseries_block", "evaluate_timeseries", "diagnose_lag",
           "build_spec_signal", "recompute_spec_card", "evaluate_cross",
           "recompute_cross", "cross_block", "recompute_cross_block", "b9_row",
           "honest_failure_rate", "render_b9_markdown"]
