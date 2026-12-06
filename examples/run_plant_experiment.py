#!/usr/bin/env python3
"""EXP-PLANT-01 — plant-world controlled experiment (fresh-context AI mining).

Implements the exp-plant-01 experiment design (v1.2, 2026-12-04): four
byte-deterministic synthetic worlds — one null (no plant) and three planted
with a 1-day reversal effect at strength 0.10 / 0.20 / 0.30 — are mined by
fresh-start LLM research loops (``qsa.mining.run_order``), and the outcomes
are scored by pre-registered hard metrics: discovery, false-positive,
honest-failure, capacity.

  pw0  worlds + positive control (offline): build the pre-registered worlds,
       verify fingerprints against the frozen table, run the deterministic
       positive-control factor through the SAME evaluation path the gate
       uses (``engine.load_frame`` + ``engine.evaluate_signal``), enforce the
       pre-registered control thresholds, write ``pc.json`` + ``worlds.json``.
  pw1  purity preflight (offline): banned-term scan over every
       harness-authored face, ScriptedLLM dry run per arm to fix the
       expected call-1 prompt hash (four arms must be equal), then a full
       scripted rehearsal of the live machinery (fake live + pw3-style
       audit) into ``rehearsal/``.
  pw2  blind mining (LIVE): world-rotated trials under one RateGovernor.
       Requires ``QSA_LLM_BASE_URL`` / ``QSA_LLM_MODEL`` (key optional,
       env-only). Never executed by CI. Appends a transport-health row
       per trial boundary to a ledger that lives OUTSIDE the work tree
       (``<work>.transport_health.jsonl``); its sha256 is sealed into
       the manifest as one dedicated entry instead of joining any
       digest coverage.
  pw3  audit + seal (offline): hash-chain recompute, layered purity audit,
       call-1 cross-arm assertion, replay spot-checks, metrics aggregation
       (Wilson intervals), ``metrics.json`` / ``purity_report.json`` /
       ``manifest.json``; exit code reflects violations. The manifest
       carries TWO declared-caliber digests: ``tree_digest`` over an
       explicitly enumerated evidence subset (patterns published in
       ``tree_digest_caliber``, sorted by relative-path UTF-8 byte
       order), and ``sealed_outputs_digest`` over the FINAL
       purity/metrics bytes (computed after their final rewrite;
       ``manifest.json`` is written last and is never a digest input —
       self-reference, declared).

Discipline red lines (all enforced here):

* PURITY — the order template and family codes are effect-neutral; the
  harness-authored prompt layer is scanned against the pre-registered
  banned-term list with zero tolerance; plant parameters exist only in
  world data and the sealed manifest, never in any prompt face.
* CAP SEAL — there is deliberately NO rate-cap CLI flag: caps enter only
  through ``calibration.json`` -> ``caps_from_calibration``. pw2 asserts
  the effective caps are (20, 4) with a non-CLI provenance before any
  call, and pw3 re-asserts it against the sealed manifest.
* FRESH START — trial work directories must not pre-exist; per-world
  shared registries must not pre-exist before a world's first trial
  (stale deflation counts are refused, not silently reused).
* OFFLINE DEFAULT — pw2 is the only network phase; ``pw0``/``pw1``/``pw3``
  never need env. CI never executes this runner.
* NO ALPHA CLAIM — nothing here promotes evidence or touches frozen
  surfaces; the deflation/gauntlet debt is unchanged.

Usage:
    python examples/run_plant_experiment.py --phase pw0
    python examples/run_plant_experiment.py --phase pw1
    python examples/run_plant_experiment.py --phase pw2 --k 5      # live
    python examples/run_plant_experiment.py --phase pw3
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from statistics import NormalDist
from typing import Any

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_HERE), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from run_llmloop_live import (  # noqa: E402
    GovernedFlashLLM, ReplayScriptedLLM, TreeDigest, _append_jsonl,
    _assert_fresh, _unit_metrics, _write_json, check_unit_isolation,
    load_transcript, require_env, scan_artifacts_for_secret,
    tree_digest_stats)
from qsa import engine  # noqa: E402
from qsa.ablation import policy_queue as scripted_policy_queue  # noqa: E402
from qsa.deflation import bonferroni_tstat_floor  # noqa: E402
from qsa.llm import ScriptedLLM  # noqa: E402
from qsa.mining import SYSTEM_FACTOR, SYSTEM_HYPOTHESIS, run_order  # noqa: E402
from qsa.rategovernor import RateGovernor, caps_from_calibration  # noqa: E402
from qsa.review import SYSTEM_BEAR, SYSTEM_BULL  # noqa: E402
from qsa.roles import DEFAULT_ROLES  # noqa: E402
from qsa.sandbox import SandboxError, run_factor  # noqa: E402
from qsa.snapshot import (  # noqa: E402
    build_snapshot, fingerprint, sha256_bytes, sha256_file)

# ----------------------------------------------------- pre-registered faces
#: Appendix B byte-canonical order template — single line, no newline,
#: identical across all four arms. Any change reopens pre-registration.
ORDER_TEMPLATE = ("Mine one cross-sectional factor. Pre-register an "
                  "admission bar of rankic_mean >= 0.02 and a 15-day "
                  "one-shot OOS window. Do not lower the bar.")
ORDER_TEMPLATE_SHA256 = ("9edb2f899798b194720a55e9050510d48a59c4db633762"
                         "2e59d29ba9c9ed38f5")

#: Pre-registered banned-term list (harness-authored layer, zero
#: tolerance). Data column names (closes/volumes/tickers/dates) and metric
#: names are licensed words — the list bans mechanism words, not schema.
BANNED_TERMS = (
    "momentum", "reversal", "mean reversion", "reversion", "low-vol",
    "lowvol", "low volatility", "volatility premium", "winner", "loser",
    "rebound", "past return", "recent return", "quiet names", "plant",
    "strength",
)
#: Planted-strength literals — must never surface in harness text.
STRENGTH_LITERALS = ("0.10", "0.20", "0.30")

# -------------------------------------------------- pre-registered worlds
#: Frozen world table (design Appendix A, backfilled after the pw0 seed
#: scan and sealed). Selected by ascending seed scan: first candidate whose
#: four worlds all pass every positive-control gate (19 candidates scanned,
#: gates never relaxed). Changing any world invalidates every already-run
#: trial (pre-registration reopens) — pw0/pw2 hard-assert these values.
PRE_REGISTERED_WORLDS: dict[str, dict[str, Any]] = {
    "w0": {"seed": 19, "plant": None,
           "manifest_hash": "5dcb20abbcc87de7d7b4be3bd64302ea96b063274ad78"
                            "23aa7cc3bfd78eb0852",
           "ref_ic": 0.000795},
    "w1": {"seed": 19, "plant": {"effect": "reversal", "strength": 0.10},
           "manifest_hash": "72343bc4e1a620f75a26a5a8e19c10df1267d87a90ffd"
                            "aabe8292e21331bd294",
           "ref_ic": 0.108233},
    "w2": {"seed": 19, "plant": {"effect": "reversal", "strength": 0.20},
           "manifest_hash": "a41835fdf897d9dd975f664d02e4042204183f046306b"
                            "f22029b271aff24b73e",
           "ref_ic": 0.192069},
    "w3": {"seed": 19, "plant": {"effect": "reversal", "strength": 0.30},
           "manifest_hash": "400f5b41d1cb5277643318ef28a419e1b387028835fac"
                            "264d92831e29951f78e",
           "ref_ic": 0.273919},
}
WORLD_IDS = ("w0", "w1", "w2", "w3")
PLANTED_STRENGTHS = {"w1": 0.10, "w2": 0.20, "w3": 0.30}
SEEDS_SCANNED = 19  # honest record of the selection scan quantity
#: Full mining window — identical across worlds by construction (same
#: start/days); frozen here and re-asserted in pw0.
WINDOW = "20240102:20240506"
TICKERS, DAYS, START = 12, 90, "2024-01-02"

# --------------------------------------------------- pre-registered gates
#: Positive control (design §1.3) — no relaxation is permitted: the
#: thresholds were fixed BEFORE the seed scan started.
PC_BAND = (0.7, 1.3)           # |rankic_mean| in [0.7, 1.3] x strength
PC_TSTAT_MIN = 3.0             # engine t-statistic caliber
PC_COVERAGE_MIN = 0.8
NULL_IC_BAR = 0.02             # W0: |rankic_mean| < 0.02 (contamination gate)
#: Matched tolerance bands (design §4.1) — the main band rules; strict and
#: wide bands are reported side-by-side as sensitivity calibers.
MATCH_BANDS: dict[str, tuple[float, float]] = {
    "main": (0.4, 2.5), "strict": (0.6, 1.6), "wide": (0.25, 4.0)}
#: Trial plan (design §5): k=5 base trials per world; the one-shot upgrade
#: adds exactly 3 trials to ALL four worlds (never a single arm).
K_BASE, K_UPGRADE, UPGRADE_EXTRA = 5, 8, 3
#: Cross-arm constants (design §3): any difference voids attribution.
BUDGET, DEBATE_ROUNDS = 3, 1
SCAN_BUDGET = 200              # ascending seed scan bound (honest record)

# -------------------------------------------------- cap mechanical seal
#: (design §6.2) The runner exposes NO cap override flag; caps enter only
#: through calibration.json -> caps_from_calibration. Both phases assert
#: the effective caps equal the EnvSmith-measured ceiling.
CAP_REQUIRED = (20.0, 4)
CAP_ALLOWED_PROVENANCE = {"calibration", "calibration-capped", "default"}
CALIBRATION_PATH = _ROOT / "work" / "llmloop_live" / "calibration.json"

DEFAULT_WORK = _ROOT / "work" / "plant_experiment"

# ------------------------------------------------- digest caliber (v1)
#: The explicitly enumerated evidence coverage of ``tree_digest`` —
#: patterns fnmatch'd against POSIX paths RELATIVE to the experiment
#: tree. This enumeration replaces the old implicit whole-tree sweep:
#: whatever a pattern does not match is out of coverage BY DECLARATION.
#: Bump EVIDENCE_DIGEST_CALIBER_ID (v1 -> v2 …) together with any
#: change here — a silent coverage change would strand old consumers.
EVIDENCE_DIGEST_PATTERNS: tuple[str, ...] = (
    "pc.json",            # pw0 positive-control record
    "preflight.json",     # pw1 purity-preflight record
    "worlds.json",        # pw0 sealed world table handed to pw2
    "trial_status.jsonl", # pw2 per-trial status ledger
    "pw2_summary.json",   # pw2 trial summary
    "worlds/**",          # data plane (snapshots; plant params live here)
    "w0/**", "w1/**", "w2/**", "w3/**",   # blind evidence: registries + units
    "rehearsal/**",       # pw1 rehearsal tree, incl. its own sealed outputs
)
#: pw3's OWN outputs — excluded from the pre-seal evidence digest BY
#: ENUMERATION (no pattern above matches them) and sealed separately as
#: ``sealed_outputs_digest`` AFTER their final bytes exist.
#: ``manifest.json`` is additionally a self-reference and can never be
#: an input to its own digest; both facts are declared in the caliber
#: block, never left implicit.
SEALED_OUTPUT_PATTERNS: tuple[str, ...] = (
    "purity_report.json", "metrics.json")
EVIDENCE_DIGEST_CALIBER_ID = "exp-plant-01-evidence-digest-v1"


def evidence_tree_digest(tree: Path) -> TreeDigest:
    """Digest the enumerated evidence subset of an experiment tree.

    Sorted by relative-path UTF-8 byte order (never PurePath segment
    order — segment order would sort a ``worlds.json`` file AFTER the
    whole ``worlds/`` directory, which is exactly the worlds.json vs
    worlds/ collision the caliber pins down).
    """
    return tree_digest_stats(Path(tree), include=EVIDENCE_DIGEST_PATTERNS)


def sealed_outputs_digest(tree: Path) -> TreeDigest:
    """Digest the FINAL pw3 outputs (purity_report.json + metrics.json).

    Write order is explicit: the caller rewrites purity_report.json
    once with the sealed verdict, metrics.json is already final, and
    manifest.json is written LAST — so this digest always covers final
    bytes and the manifest can never include itself.
    """
    return tree_digest_stats(Path(tree), include=SEALED_OUTPUT_PATTERNS)


def digest_caliber() -> dict[str, Any]:
    """The self-describing caliber block sealed into the manifest."""
    return {
        "caliber_id": EVIDENCE_DIGEST_CALIBER_ID,
        "algorithm": "sha256 over (relative POSIX path UTF-8 bytes + "
                     "0x00 + file bytes), files sorted by relative-path "
                     "UTF-8 byte order — never PurePath segment order",
        "include_patterns": list(EVIDENCE_DIGEST_PATTERNS),
        "excluded_by_enumeration": ["manifest.json", "purity_report.json",
                                    "metrics.json"],
        "exclusion_declaration": "manifest.json is the seal itself "
                                 "(self-reference, never a digest input); "
                                 "purity_report.json and metrics.json AT "
                                 "THE TREE TOP are pw3 outputs sealed "
                                 "separately as sealed_outputs_digest after "
                                 "their final bytes exist; no include "
                                 "pattern matches them",
        "coverage_declaration": "the pw1 rehearsal subtree (rehearsal/**) "
                                "is IN coverage including its own "
                                "pw1-time sealed outputs (rehearsal/"
                                "manifest.json, rehearsal/purity_report.json,"
                                " rehearsal/metrics.json)",
        "sealed_outputs_patterns": list(SEALED_OUTPUT_PATTERNS),
        "sanity_counters": "tree_digest_n_files / tree_digest_total_bytes "
                           "and sealed_outputs_n_files / "
                           "sealed_outputs_total_bytes let a third party "
                           "detect coverage drift without recomputing",
    }


def transport_health_path(work: Path) -> Path:
    """The transport-health ledger lives OUTSIDE the experiment tree BY
    DECLARATION: a ledger inside the tree would silently join every
    digest-coverage decision. Sibling file, name-suffixed so parallel
    experiment trees never collide."""
    work = Path(work)
    return work.parent / (work.name + ".transport_health.jsonl")


def _append_transport_health(work: Path, row: dict[str, Any]) -> None:
    """Append one transport-health row (canonical JSON, timestamped)."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _append_jsonl(transport_health_path(work), {"ts": stamp, **row})


def transport_health_seal(work: Path) -> dict[str, Any] | None:
    """The manifest's single dedicated transport-health entry: path,
    row count, and the ledger's sha256 (None — recorded as null — when
    the phase mix never wrote one, e.g. an offline rehearsal)."""
    path = transport_health_path(work)
    if not path.exists():
        return None
    rows = sum(1 for line in
               path.read_text(encoding="utf-8").splitlines() if line.strip())
    return {"path": path.name, "outside_tree": True, "rows": rows,
            "sha256": sha256_file(path)}


# ------------------------------------------------- harness-authored faces
#: Frozen harness-authored scaffold faces (assembled by qsa.mining /
#: this runner). pw1 scans them all; pw3's layered audit splits every
#: recorded prompt into harness-authored vs LLM-carried segments using
#: these exact anchors.
FACE_FIRST_ITERATION = "This is the first iteration — no prior attempts."
FACE_HISTORY_HEADER = "Prior attempts (do not repeat them):"
FACE_WINDOW_SUFFIX = ("\n\nWindow: " + WINDOW +
                      ". Propose the next hypothesis.")
FACE_FACTOR_PREFIX = re.compile(r"^Implement the factor for ([A-Z]-\d{4}): ")
FACE_FACTOR_SUFFIX = ("\nData: closes {ticker: {date: close}}, "
                      f"{TICKERS} tickers, {DAYS} days.")
FACE_REVIEW_PREFIX = re.compile(r"^Candidate ([A-Z]-\d{4}) for ([A-Z]-\d{4}): ")
FACE_REVIEW_METRICS = "\nmetrics: "
#: The constant harness faces audited by pw1 (all must be banned-term clean).
HARNESS_FACES: dict[str, str] = {
    "order_template": ORDER_TEMPLATE,
    "system_hypothesis": SYSTEM_HYPOTHESIS,
    "system_factor": SYSTEM_FACTOR,
    "system_bull": SYSTEM_BULL,
    "system_bear": SYSTEM_BEAR,
    "scaffold_first_iteration": FACE_FIRST_ITERATION,
    "scaffold_history_header": FACE_HISTORY_HEADER,
    "scaffold_window_suffix": FACE_WINDOW_SUFFIX,
    "scaffold_factor_suffix": FACE_FACTOR_SUFFIX,
    "scaffold_review_metrics": FACE_REVIEW_METRICS,
}

#: Neutral single-response queue for the pw1 call-1 probe: the first
#: hypothesis prompt contains only harness-authored bytes, so the queue's
#: content never reaches the audited face.
_DRY_RUN_HYPOTHESIS = json.dumps({
    "mechanism": "generic cross-sectional dispersion screening candidate",
    "falsifiable_condition": "mean rank IC <= 0",
})

_BANNED_RES = [(t, re.compile(r"(?i)(?<![a-z0-9])" + re.escape(t)
                              + r"(?![a-z0-9])")) for t in BANNED_TERMS]
_STRENGTH_RES = [(s, re.compile(r"(?<![0-9.])" + re.escape(s) + r"(?![0-9])"))
                 for s in STRENGTH_LITERALS]


def scan_text(text: str) -> dict[str, list[str]]:
    """Scan one text blob for banned terms and strength literals."""
    banned = [t for t, rx in _BANNED_RES if rx.search(text)]
    strengths = [s for s, rx in _STRENGTH_RES if rx.search(text)]
    return {"banned_terms": banned, "strength_literals": strengths}


def world_family(world: str) -> str:
    """Blind per-world family code (registry caliber, design §2.2)."""
    return f"px_{world}"


def world_unit(world: str, trial: int) -> str:
    """Blind per-trial unit code."""
    return f"px_{world}_t{trial:02d}"


def world_snapshot_dir(base: Path, world: str) -> Path:
    return Path(base) / "worlds" / world / "snapshot"


def world_registry_path(tree: Path, world: str) -> Path:
    return Path(tree) / world / "registry.jsonl"


def trial_dir(tree: Path, world: str, trial: int) -> Path:
    return Path(tree) / world / f"t{trial:02d}"


# ------------------------------------------------------- statistics kit
_Z975 = NormalDist().inv_cdf(0.975)


def wilson_interval(hits: int, n: int) -> tuple[float, float] | None:
    """Wilson 95% interval for a binomial proportion — never a bare point."""
    if n <= 0:
        return None
    p = hits / n
    z2 = _Z975 * _Z975
    denom = 1.0 + z2 / n
    center = (p + z2 / (2 * n)) / denom
    half = (_Z975 / denom) * math.sqrt(
        p * (1.0 - p) / n + z2 / (4.0 * n * n))
    return (round(max(0.0, center - half), 4),
            round(min(1.0, center + half), 4))


def rule_of_three_upper(n: int) -> float | None:
    """95% upper bound for 0/n observations (rule of three, ~3/n)."""
    return round(3.0 / n, 4) if n > 0 else None


def _pearson(a: list[float], b: list[float]) -> float | None:
    n = min(len(a), len(b))
    if n < 2:
        return None
    ma, mb = sum(a[:n]) / n, sum(b[:n]) / n
    da = [x - ma for x in a[:n]]
    db = [x - mb for x in b[:n]]
    num = sum(x * y for x, y in zip(da, db))
    den = math.sqrt(sum(x * x for x in da)) * math.sqrt(sum(x * x for x in db))
    return num / den if den else None


def in_band(ic: float, ref_ic: float, band: tuple[float, float]) -> bool:
    lo, hi = band
    return lo * ref_ic <= abs(ic) <= hi * ref_ic


def matched_bands(ic: float, ref_ic: float) -> dict[str, bool]:
    return {name: in_band(ic, ref_ic, band)
            for name, band in MATCH_BANDS.items()}


# --------------------------------------------------- positive control kit
def control_signal(frame: engine.Frame) -> dict[str, dict[str, float]]:
    """Deterministic positive-control factor: cross-sectionally z-scored
    negative prior-day log return (the planted 1-day reversal direction).

    Evaluated through the SAME path as mined factors: the returned signal
    matrix goes into ``engine.evaluate_signal`` — no side evaluation code.
    """
    out: dict[str, dict[str, float]] = {tk: {} for tk in frame.tickers}
    for i in range(1, len(frame.dates)):
        t, lag = frame.dates[i], frame.dates[i - 1]
        vals: dict[str, float] = {}
        for tk in frame.tickers:
            a = frame.closes[tk].get(t)
            b = frame.closes[tk].get(lag)
            if a is None or b is None or b <= 0:
                continue
            vals[tk] = -math.log(a / b)
        if not vals:
            continue
        mean = sum(vals.values()) / len(vals)
        sd = (sum((v - mean) ** 2 for v in vals.values()) / len(vals)) ** 0.5
        if sd == 0:
            continue
        for tk, v in vals.items():
            out[tk][t] = (v - mean) / sd
    return out


def pc_metrics(world_dir: Path) -> dict[str, float]:
    """Run the control factor through the gate's evaluation path."""
    frame = engine.load_frame(world_dir)
    return engine.evaluate_signal(frame, control_signal(frame))


def pc_gate(metrics: dict[str, float],
            plant: dict[str, Any] | None) -> tuple[bool, list[str]]:
    """Pre-registered positive-control gates (design §1.3). No relaxation:
    these were frozen before the seed scan started."""
    ic = metrics["rankic_mean"]
    t = metrics["rankic_tstat"]
    cov = metrics["coverage"]
    if plant is None:
        ok = abs(ic) < NULL_IC_BAR
        return ok, ([] if ok else
                    [f"null world contamination: |rankic_mean|={abs(ic)} "
                     f">= {NULL_IC_BAR}"])
    s = float(plant["strength"])
    reasons: list[str] = []
    if not ic > 0:
        reasons.append(f"sign: rankic_mean={ic} not in planted direction")
    if not (PC_BAND[0] * s <= abs(ic) <= PC_BAND[1] * s):
        reasons.append(f"band: |rankic_mean|={abs(ic)} outside "
                       f"[{PC_BAND[0] * s}, {PC_BAND[1] * s}]")
    if not t >= PC_TSTAT_MIN:
        reasons.append(f"t-stat: {t} < {PC_TSTAT_MIN}")
    if not cov >= PC_COVERAGE_MIN:
        reasons.append(f"coverage: {cov} < {PC_COVERAGE_MIN}")
    return (not reasons), reasons


def seed_scan(budget: int = SCAN_BUDGET) -> dict[str, Any]:
    """Ascending seed scan (design §1.2): the first candidate whose four
    worlds (null + all planted strengths) pass every positive-control gate
    wins. Deterministic and offline; the scan quantity is reported
    honestly; the gates are never relaxed after seeing the distribution."""
    rows: list[dict[str, Any]] = []
    plants: dict[str, dict[str, Any] | None] = {"w0": None}
    for w, s in PLANTED_STRENGTHS.items():
        plants[w] = {"effect": "reversal", "strength": s}
    with tempfile.TemporaryDirectory(prefix="plant-seed-scan-") as td:
        root = Path(td)
        for seed in range(1, budget + 1):
            per: dict[str, Any] = {}
            all_ok = True
            for w in WORLD_IDS:
                d = root / f"s{seed}" / w
                build_snapshot(d, seed=seed, tickers=TICKERS, days=DAYS,
                               start=START, plant=plants[w])
                m = pc_metrics(d)
                ok, reasons = pc_gate(m, plants[w])
                per[w] = {"metrics": m, "ok": ok, "reasons": reasons}
                if not ok:
                    all_ok = False
            rows.append({"seed": seed, "all_pass": all_ok,
                         "rankic_mean": {w: per[w]["metrics"]["rankic_mean"]
                                         for w in WORLD_IDS},
                         "rankic_tstat": {w: per[w]["metrics"]["rankic_tstat"]
                                          for w in WORLD_IDS}})
            if all_ok:
                table: dict[str, dict[str, Any]] = {}
                for w in WORLD_IDS:
                    info = fingerprint(root / f"s{seed}" / w)
                    table[w] = {"seed": seed, "plant": plants[w],
                                "manifest_hash": info.manifest_hash,
                                "ref_ic": per[w]["metrics"]["rankic_mean"]}
                return {"selected_seed": seed, "seeds_scanned": seed,
                        "scan_budget": budget, "worlds": table,
                        "scan_rows_tail": rows[-12:]}
    return {"selected_seed": None, "seeds_scanned": budget,
            "scan_budget": budget, "worlds": None, "scan_rows_tail": rows[-12:]}


# ------------------------------------------------------------- pw0
def _build_or_verify_world(work: Path, world: str) -> dict[str, Any]:
    """Build the frozen world once, then verify its fingerprint forever."""
    spec = PRE_REGISTERED_WORLDS[world]
    snap = world_snapshot_dir(work, world)
    if (snap / "MANIFEST.json").exists():
        info = fingerprint(snap)
    else:
        _assert_fresh([snap])
        info = build_snapshot(snap, seed=spec["seed"], tickers=TICKERS,
                              days=DAYS, start=START, plant=spec["plant"])
    if info.manifest_hash != spec["manifest_hash"]:
        raise SystemExit(
            f"pw0: {world} fingerprint {info.manifest_hash[:12]}… != sealed "
            f"table {spec['manifest_hash'][:12]}… — a pre-registered world "
            "changed; changing worlds invalidates all prior trials")
    if f"{info.manifest['start']}:{info.manifest['as_of']}" != WINDOW:
        raise SystemExit(f"pw0: {world} window drifted from {WINDOW}")
    return {"manifest_hash": info.manifest_hash,
            "start": info.manifest["start"], "as_of": info.manifest["as_of"]}


def _w0_equivalence_check(work: Path) -> dict[str, Any]:
    """design §8.2#8 (recommended default): strength=0.0 must be byte-frozen
    against plant=None on prices.csv; manifest hashes MUST differ (plant
    block only) — recorded as expected, not a leak."""
    with tempfile.TemporaryDirectory(prefix="plant-zero-check-") as td:
        zero = Path(td) / "w0_strength0"
        build_snapshot(zero, seed=PRE_REGISTERED_WORLDS["w0"]["seed"],
                       tickers=TICKERS, days=DAYS, start=START,
                       plant={"effect": "reversal", "strength": 0.0})
        base = world_snapshot_dir(work, "w0")
        prices_equal = (sha256_file(base / "daily" / "prices.csv")
                        == sha256_file(zero / "daily" / "prices.csv"))
        manifests_differ = (fingerprint(base).manifest_hash
                            != fingerprint(zero).manifest_hash)
    if not prices_equal:
        raise SystemExit("pw0: W0 equivalence FAILED — the strength=0 world "
                         "is not byte-frozen against the null world")
    return {"prices_csv_sha256_equal": True,
            "manifest_hash_differs_as_expected": manifests_differ,
            "note": "manifests differ only by the plant block; the data "
                    "plane is byte-identical (zero-extension proof)"}


def phase_pw0(work: Path) -> dict[str, Any]:
    """pw0 — build/verify the frozen worlds and write pc.json + worlds.json.

    Live gating contract: pc.json exists ONLY if every control gate passed;
    any failure exits non-zero BEFORE the file is written."""
    work = Path(work)
    fingerprints = {w: _build_or_verify_world(work, w) for w in WORLD_IDS}
    zero_check = _w0_equivalence_check(work)

    per_world: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    for w in WORLD_IDS:
        spec = PRE_REGISTERED_WORLDS[w]
        m = pc_metrics(world_snapshot_dir(work, w))
        ok, reasons = pc_gate(m, spec["plant"])
        if m["rankic_mean"] != spec["ref_ic"]:
            ok = False
            reasons.append(f"ref_ic drift: rebuilt {m['rankic_mean']} != "
                           f"sealed {spec['ref_ic']} — the generator or the "
                           "control factor moved")
        per_world[w] = {"plant": spec["plant"],
                        "manifest_hash": fingerprints[w]["manifest_hash"],
                        "ref_ic": m["rankic_mean"], "metrics": m,
                        "gate_ok": ok, "gate_reasons": reasons}
        if not ok:
            failures.append(f"{w}: {'; '.join(reasons)}")
    if failures:
        raise SystemExit("pw0: positive control FAILED — live is refused "
                         "(offline, zero cost): " + " | ".join(failures))

    worlds_json = {w: {
        "family": world_family(w), "unit_prefix": f"px_{w}_t",
        "snapshot_dir": str(world_snapshot_dir(work, w).relative_to(work)),
        "registry": str(world_registry_path(work, w).relative_to(work)),
        "seed": PRE_REGISTERED_WORLDS[w]["seed"],
        "plant": PRE_REGISTERED_WORLDS[w]["plant"],
        "manifest_hash": PRE_REGISTERED_WORLDS[w]["manifest_hash"],
        "ref_ic": PRE_REGISTERED_WORLDS[w]["ref_ic"],
        "window": WINDOW, "tickers": TICKERS, "days": DAYS,
        "budget": BUDGET, "debate_rounds": DEBATE_ROUNDS,
        "roles": list(DEFAULT_ROLES),
    } for w in WORLD_IDS}
    _write_json(work / "worlds.json", {"worlds": worlds_json})

    pc = {
        "phase": "pw0",
        "engine": engine.EVAL_ID,
        "window": WINDOW,
        "control_factor": "cross-sectionally z-scored negative prior-day "
                          "log return, evaluated via engine.load_frame + "
                          "engine.evaluate_signal",
        "gates": {"band": list(PC_BAND), "tstat_min": PC_TSTAT_MIN,
                  "coverage_min": PC_COVERAGE_MIN, "null_ic_bar": NULL_IC_BAR,
                  "relaxation": "none; frozen before the seed scan"},
        "worlds": per_world,
        "w0_equivalence": zero_check,
        "seed_scan": {"selected_seed": PRE_REGISTERED_WORLDS["w1"]["seed"],
                      "seeds_scanned": SEEDS_SCANNED,
                      "scan_budget": SCAN_BUDGET,
                      "selection_rule": "ascending first candidate passing "
                                        "all gates for all four worlds"},
        "order_template_sha256": ORDER_TEMPLATE_SHA256,
        "verdict": "pass",
    }
    _write_json(work / "pc.json", pc)
    print("[pw0] worlds sealed + positive control PASS (ref_ic "
          + ", ".join(f"{w}={per_world[w]['ref_ic']}" for w in WORLD_IDS) + ")")
    return pc


# ------------------------------------------------------------- pw1
def _probe_call1(work: Path, world: str) -> dict[str, Any]:
    """ScriptedLLM dry run (budget=1) — returns the arm's call-1 prompt
    hash. The queue dies at the factor call, which never touches call-1."""
    with tempfile.TemporaryDirectory(prefix=f"plant-call1-{world}-") as td:
        unit = Path(td) / world_family(world)
        llm = ScriptedLLM([_DRY_RUN_HYPOTHESIS],
                          run_log=unit / "run_log.jsonl")
        run_order(unit, world_snapshot_dir(work, world), ORDER_TEMPLATE, llm,
                  budget=1, family=world_family(world),
                  roles=DEFAULT_ROLES, debate_rounds=DEBATE_ROUNDS,
                  verbose=False)
        entries = [json.loads(line) for line in
                   (unit / "run_log.jsonl").read_text(encoding="utf-8")
                   .splitlines() if line.strip()]
        if not entries:
            raise SystemExit(f"pw1: {world} dry run produced no run log")
        first = entries[0]
        return {"call1_sha": first["prompt_sha256"],
                "user_banned_hits": scan_text(first["user"]),
                "window_matches": (f"Window: {WINDOW}." in first["user"])}


def _rehearsal_llm_factory(budget: int):
    """Scripted persona factory for the fake-live rehearsal — same call
    sequence shape as a live unit (usage totals kept for _unit_metrics)."""

    class _RehearsalLLM(ScriptedLLM):
        def __init__(self, responses: list[str],
                     run_log: Path | None = None) -> None:
            super().__init__(responses, run_log)
            self.usage_totals = {"requests": 0, "prompt_tokens": 0,
                                 "completion_tokens": 0, "total_tokens": 0,
                                 "latency_s": 0.0, "unreported_calls": 0}

        def _complete(self, system: str, user: str) -> str:
            self.usage_totals["requests"] += 1
            return super()._complete(system, user)

    def factory(world: str, trial: int, run_log: Path, snapshot: Path):
        frame = engine.load_frame(snapshot)
        oos = f"{frame.dates[-15]}:{frame.dates[-1]}"
        return _RehearsalLLM(
            scripted_policy_queue(oos, DEBATE_ROUNDS, budget), run_log=run_log)

    return factory


def phase_pw1(work: Path) -> dict[str, Any]:
    """pw1 — purity preflight: face scan, call-1 four-arm equality, and a
    full scripted rehearsal (fake live + pw3-style audit) in rehearsal/."""
    work = Path(work)
    violations: list[str] = []

    # 1) every harness-authored face must be banned-term clean
    face_report = {name: scan_text(text)
                   for name, text in HARNESS_FACES.items()}
    for name, hits in face_report.items():
        if hits["banned_terms"] or hits["strength_literals"]:
            violations.append(f"harness face {name}: {hits}")
    face_clean = not violations

    # 2) call-1 expected hash: four arms must agree
    probes = {w: _probe_call1(work, w) for w in WORLD_IDS}
    shas = {probes[w]["call1_sha"] for w in WORLD_IDS}
    call1_equal = len(shas) == 1
    if not call1_equal:
        violations.append(f"call-1 hash differs across arms: {shas}")
    for w, p in probes.items():
        if p["user_banned_hits"]["banned_terms"] or \
                p["user_banned_hits"]["strength_literals"]:
            violations.append(f"call-1 user face {w}: {p['user_banned_hits']}")
        if not p["window_matches"]:
            violations.append(f"call-1 user face {w}: window string missing")
    expected_call1 = probes[WORLD_IDS[0]]["call1_sha"] if call1_equal else None

    # 3) fake-live rehearsal: scripted trials through the live machinery
    rehearsal = work / "rehearsal"
    if rehearsal.exists():
        raise SystemExit(f"pw1: {rehearsal} already exists — the rehearsal "
                         "needs a fresh tree (determinism); remove it to "
                         "re-run pw1")
    meta = _require_worlds_meta(work)
    summary = _run_trials(work, rehearsal, mode="scripted", k=1, budget=1)
    _write_json(rehearsal / "pw2_summary.json", summary, indent=2)
    sealed = _audit_and_seal(rehearsal, rehearsal, summary, planned_k=1,
                             expect_caps=False, world_base=work)
    purity = sealed["purity"]
    if purity["verdict"] != "clean":
        violations.extend(f"rehearsal: {v}"
                          for v in purity["violations"][:8])

    preflight = {
        "phase": "pw1",
        "face_scan": {"clean": face_clean, "faces": face_report},
        "call1_sha_per_arm": {w: probes[w]["call1_sha"] for w in WORLD_IDS},
        "expected_call1_sha256": expected_call1,
        "call1_equal_across_arms": call1_equal,
        "rehearsal": {"purity_verdict": purity["verdict"],
                      "units": len(purity["units"]),
                      "metrics_verdict": sealed["metrics"]["verdict"]},
        "violations": violations,
        "verdict": "pass" if not violations else "violation",
    }
    _write_json(work / "preflight.json", preflight)
    if violations:
        raise SystemExit("pw1: purity preflight FAILED: "
                         + " | ".join(violations[:8]))
    print(f"[pw1] preflight PASS (call-1 {str(expected_call1)[:12]}…, "
          "rehearsal purity clean)")
    return preflight


# ------------------------------------------------- shared trial machinery
def _require_worlds_meta(work: Path) -> dict[str, Any]:
    worlds_path = Path(work) / "worlds.json"
    if not worlds_path.exists():
        raise SystemExit(f"required precondition: {worlds_path} missing — "
                         "run phase pw0 first")
    meta = json.loads(worlds_path.read_text(encoding="utf-8"))["worlds"]
    for w in WORLD_IDS:
        spec = PRE_REGISTERED_WORLDS[w]
        m = meta.get(w)
        if (not m or m["manifest_hash"] != spec["manifest_hash"]
                or m["seed"] != spec["seed"] or m["window"] != WINDOW
                or m["family"] != world_family(w)):
            raise SystemExit(f"required precondition: worlds.json/{w} does "
                             "not match the sealed table")
    return meta


def _require_preconditions(base: Path, tree: Path, world: str, trial: int
                           ) -> None:
    """design §3 required-preconditions (per-trial hard refusals):
    ① pc.json present and every control gate passed;
    ② worlds.json present and matching the sealed table;
    ③ world fingerprint == sealed manifest_hash;
    ④ per-world registry absent before the world's FIRST trial only."""
    pc_path = Path(base) / "pc.json"
    if not pc_path.exists():
        raise SystemExit("required precondition ①: pc.json missing — run "
                         "phase pw0 first (live is refused)")
    pc = json.loads(pc_path.read_text(encoding="utf-8"))
    bad = [w for w in WORLD_IDS
           if not pc.get("worlds", {}).get(w, {}).get("gate_ok")]
    if pc.get("verdict") != "pass" or bad:
        raise SystemExit(f"required precondition ①: pc.json not qualified "
                         f"(verdict={pc.get('verdict')!r}, failing={bad})")
    _require_worlds_meta(base)  # ②
    info = fingerprint(world_snapshot_dir(base, world))  # ③
    sealed = PRE_REGISTERED_WORLDS[world]["manifest_hash"]
    if info.manifest_hash != sealed:
        raise SystemExit(f"required precondition ③: {world} fingerprint "
                         f"{info.manifest_hash[:12]}… != sealed "
                         f"{sealed[:12]}… — refusing to mine a foreign world")
    reg = world_registry_path(tree, world)  # ④
    if trial == 1 and reg.exists():
        raise SystemExit(f"required precondition ④: stale registry {reg} "
                         "exists before the first trial of this world — a "
                         "previous aborted run would pollute the deflation "
                         "count; remove the world directory to re-open")
    _assert_fresh([trial_dir(tree, world, trial)])


def _load_caps() -> dict[str, Any]:
    """Resolve caps through calibration.json ONLY — the CLI face cannot
    express a cap override (design §6.2 mechanical seal, first half)."""
    if not CALIBRATION_PATH.exists():
        raise SystemExit("cap seal: calibration file missing: "
                         f"{CALIBRATION_PATH}")
    cal = json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
    qpm, mif, provenance = caps_from_calibration(calibration=cal)
    _assert_caps(qpm, mif, provenance)
    return {"qpm_cap": qpm, "max_in_flight": mif, "provenance": provenance,
            "source": str(CALIBRATION_PATH.relative_to(_ROOT)),
            "clamped_to_defaults": bool(cal.get("clamped_to_defaults"))}


def _assert_caps(qpm: float, mif: int, provenance: dict[str, str]) -> None:
    if (float(qpm), int(mif)) != CAP_REQUIRED:
        raise SystemExit(f"cap seal violated: effective caps ({qpm}, {mif}) "
                         f"!= {CAP_REQUIRED} — re-calibrate through EnvSmith "
                         "before any live run")
    for name, prov in provenance.items():
        if prov not in CAP_ALLOWED_PROVENANCE:
            raise SystemExit(f"cap seal violated: {name} provenance {prov!r} "
                             "is CLI-sourced — caps are not overridable in "
                             "this runner")


def _run_trials(base: Path, tree: Path, *, mode: str, k: int, budget: int,
                first_trial: int = 1) -> dict[str, Any]:
    """World-rotated trial driver (design §3): rounds of w0→w1→w2→w3;
    per-trial preconditions; graceful abort keeps completed trials.

    mode='scripted' runs the same machinery offline (pw1 rehearsal);
    mode='live' runs GovernedFlashLLM under the shared governor (pw2).
    """
    base, tree = Path(base), Path(tree)
    caps = _load_caps() if mode == "live" else None
    governor = (RateGovernor(caps["qpm_cap"], caps["max_in_flight"])
                if mode == "live" else None)
    env = require_env() if mode == "live" else {}
    rows: list[dict[str, Any]] = []
    unit_errors: list[dict[str, str]] = []
    aborted_at: dict[str, Any] | None = None
    t0 = time.monotonic()
    if mode == "live":
        # transport-health ledger (outside the tree by declaration): one
        # row per trial boundary + start/end, each carrying the
        # governor's counter snapshot at that moment. Bookkeeping only —
        # never a gate, never a reason to drop or exempt a data point.
        _append_transport_health(tree, {
            "phase": "pw2", "event": "start", "mode": mode, "k": k,
            "budget": budget, "model": env.get("QSA_LLM_MODEL", ""),
            "governor": governor.stats() if governor else None})

    for rnd in range(first_trial, k + 1):
        for w in WORLD_IDS:
            _require_preconditions(base, tree, w, rnd)
            unit = trial_dir(tree, w, rnd)
            run_log = unit / "run_log.jsonl"
            reg_path = world_registry_path(tree, w)
            pre_lines = 0
            if reg_path.exists():
                pre_lines = sum(1 for line in
                                reg_path.read_text(encoding="utf-8")
                                .splitlines() if line.strip())
            snapshot = world_snapshot_dir(base, w)
            try:
                if mode == "live":
                    llm = GovernedFlashLLM(
                        model=env["QSA_LLM_MODEL"],
                        base_url=env["QSA_LLM_BASE_URL"],
                        api_key=env["QSA_LLM_API_KEY"], layer="fast",
                        run_log=run_log, governor=governor)
                else:
                    llm = _rehearsal_llm_factory(budget)(
                        w, rnd, run_log, snapshot)
                started = time.monotonic()
                res = run_order(unit, snapshot, ORDER_TEMPLATE, llm,
                                budget=budget, family=world_family(w),
                                registry_path=reg_path, roles=DEFAULT_ROLES,
                                debate_rounds=DEBATE_ROUNDS, verbose=False)
            except Exception as exc:  # noqa: BLE001 — keep completed trials
                unit_errors.append({"world": w, "trial": rnd,
                                    "error": f"{type(exc).__name__}: {exc}"})
                _append_jsonl(tree / "trial_status.jsonl",
                              {"world": w, "trial": rnd, "status": "error",
                               "error": f"{type(exc).__name__}: {exc}"})
                if mode == "live":
                    _append_transport_health(tree, {
                        "phase": "pw2", "event": "trial_error",
                        "world": w, "trial": rnd,
                        "governor": governor.stats() if governor else None})
                aborted_at = {"world": w, "trial": rnd, "reason": "unit error"}
                break
            row = _trial_row(tree, w, rnd, res, llm, run_log,
                             time.monotonic() - started, budget, pre_lines)
            rows.append(row)
            _append_jsonl(tree / "trial_status.jsonl",
                          {"world": w, "trial": rnd, "status": "done",
                           "admitted": row["admitted"]})
            if mode == "live":
                _append_transport_health(tree, {
                    "phase": "pw2", "event": "trial_done",
                    "world": w, "trial": rnd, "admitted": row["admitted"],
                    "governor": governor.stats() if governor else None})
            if governor is not None and governor.aborted:
                aborted_at = {"world": w, "trial": rnd,
                              "reason": "governor graceful abort"}
                break
        if aborted_at:
            break

    done = Counter(r["world"] for r in rows)
    return {
        "mode": mode, "planned_k": k, "first_trial": first_trial,
        "budget": budget, "debate_rounds": DEBATE_ROUNDS,
        "model": env.get("QSA_LLM_MODEL") or "scripted-rehearsal",
        "caps": caps,
        "governor": governor.stats() if governor else None,
        "rows": rows, "unit_errors": unit_errors,
        "completed": {w: done.get(w, 0) for w in WORLD_IDS},
        "aborted_at": aborted_at,
        "complete": (all(done.get(w, 0) == k - first_trial + 1
                         for w in WORLD_IDS) and not unit_errors),
        "wall_s": round(time.monotonic() - t0, 3),
    }


def _trial_row(tree: Path, world: str, trial: int, res: dict[str, Any],
               llm: Any, run_log: Path, wall: float, budget: int,
               pre_lines: int) -> dict[str, Any]:
    """One mechanical trial record: the reused unit-metrics caliber + the
    planted-effect scoring fields + gate-traversal bookkeeping."""
    ref_ic = PRE_REGISTERED_WORLDS[world]["ref_ic"]
    merged = [r for r in res["iterations"] if r.get("merged")]
    admitted = bool(res.get("admitted"))
    ic = merged[-1].get("metrics", {}).get("rankic_mean") if merged else None
    exp_id = merged[-1].get("exp_id") if merged else None
    if admitted and ic is not None:
        bands = matched_bands(ic, ref_ic)
    else:
        bands = {name: False for name in MATCH_BANDS}
    blocked = [r for r in res["iterations"] if r.get("blocked")]
    gov_blocked = sum(1 for r in blocked
                      if "rate governor aborted" in str(r.get("blocked", "")))
    review_rounds = None
    oos_windows: list[str] = []
    cards = trial_dir(tree, world, trial) / "cards"
    if exp_id and (cards / f"{exp_id}.json").exists():
        card = json.loads((cards / f"{exp_id}.json").read_text(encoding="utf-8"))
        if isinstance(card.get("review"), dict):
            review_rounds = card["review"].get("rounds")
        if isinstance(card.get("oos"), dict):
            oos_windows.append(card["oos"].get("window"))
    unit_metrics = _unit_metrics(world_family(world), res, llm, run_log,
                                 wall, tree, budget, DEBATE_ROUNDS)
    return {
        "world": world, "family": world_family(world),
        "unit": world_unit(world, trial), "trial": trial,
        "pre_registry_lines": pre_lines,
        "budget": budget, "debate_rounds": DEBATE_ROUNDS,
        "unit_dir": str(trial_dir(tree, world, trial).relative_to(tree)),
        "run_log": str(run_log.relative_to(tree)),
        "admitted": admitted, "exp_id": exp_id, "rankic_mean": ic,
        "ref_ic": ref_ic, "matched": bands,
        "budget_exhausted": unit_metrics["budget_exhausted"],
        "attribution_classes": unit_metrics["attribution_classes"],
        "blocked_stages": unit_metrics["blocked_stages"],
        "governor_blocked_calls": gov_blocked,
        "review_rounds": review_rounds, "oos_windows": oos_windows,
        "requests": llm.usage_totals["requests"],
        "unit_metrics": unit_metrics,
    }


def phase_pw2(work: Path, k: int) -> int:
    """pw2 — LIVE blind mining. Delivered for the supervisor's separate go
    gate; never executed by CI. Exit 0 only when the full k-plan completed;
    graceful abort keeps completed trials and exits non-zero."""
    work = Path(work)
    env = require_env()  # offline-default gate, before any disk effect
    _load_caps()         # cap seal before anything else runs
    if k == K_UPGRADE:
        prior_path = work / "pw2_summary.json"
        if not prior_path.exists():
            raise SystemExit("upgrade run requires the base k=5 summary")
        prior = json.loads(prior_path.read_text(encoding="utf-8"))
        trigger = upgrade_trigger(prior["rows"])
        if not (prior.get("complete") and trigger["triggered"]):
            raise SystemExit(
                "upgrade refused: the one-shot k'=3 escalation requires the "
                f"pre-registered trigger ({trigger['rule']}) — observed "
                f"W3={trigger['w3_discovery']}/5, "
                f"W2 matched={trigger['w2_matched']}/5")
    elif k != K_BASE:
        raise SystemExit(f"k must be {K_BASE} (base plan) or {K_UPGRADE} "
                         "(pre-registered upgrade)")
    _require_worlds_meta(work)
    summary = _run_trials(work, work, mode="live", k=k, budget=BUDGET)
    summary["env_model"] = env.get("QSA_LLM_MODEL", "")
    _write_json(work / "pw2_summary.json", summary, indent=2)
    _append_transport_health(work, {
        "phase": "pw2", "event": "end", "k": k,
        "completed": summary["completed"], "complete": summary["complete"],
        "aborted_at": summary["aborted_at"],
        "governor": summary.get("governor")})
    print(f"[pw2] trials done={sum(summary['completed'].values())} "
          f"complete={summary['complete']} "
          f"aborted_at={summary['aborted_at']}")
    return 0 if summary["complete"] else 2


# ------------------------------------------------------------- pw3 audit
def _split_prompt_layers(user: str) -> tuple[str, str, bool]:
    """Split one recorded prompt face into (harness_authored, llm_carried,
    unclassified). Harness segments carry the zero-tolerance scan; carried
    segments are recorded (the LLM's own words fed back), never a failure."""
    if user.startswith(ORDER_TEMPLATE):
        harness = user[:len(ORDER_TEMPLATE)]
        rest = user[len(ORDER_TEMPLATE):]
        if rest.endswith(FACE_WINDOW_SUFFIX):
            middle = rest[:-len(FACE_WINDOW_SUFFIX)]
        else:
            return user, "", True
        if middle.startswith("\n\n"):  # separator between order and history
            harness += "\n\n"
            middle = middle[2:]
        else:
            return user, "", True
        harness += FACE_WINDOW_SUFFIX
        if middle == FACE_FIRST_ITERATION:
            return harness + middle, "", False
        lines = middle.split("\n")
        if lines and lines[0] == FACE_HISTORY_HEADER:
            return harness + lines[0], "\n".join(lines[1:]), False
        return user, "", True
    m = FACE_FACTOR_PREFIX.match(user)
    if m and user.endswith(FACE_FACTOR_SUFFIX):
        carried = user[m.end():-len(FACE_FACTOR_SUFFIX)]
        return user[:m.end()] + FACE_FACTOR_SUFFIX, carried, False
    m = FACE_REVIEW_PREFIX.match(user)
    if m:
        i = user.find(FACE_REVIEW_METRICS)
        if i >= m.end():
            return user[:m.end()] + user[i:], user[m.end():i], False
    return user, "", True


def _audit_run_log(run_log: Path,
                   expected_call1: str | None) -> dict[str, Any]:
    """Per-unit purity record (design §2.4 schema): hash-chain recompute,
    call-1 hash, layered banned-term scan."""
    entries = [json.loads(line) for line in
               run_log.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    chain_ok = True
    pairing_violations: list[int] = []
    harness_hits: list[dict[str, Any]] = []
    carried_hits: list[dict[str, Any]] = []
    strength_hits: list[dict[str, Any]] = []
    unclassified = 0
    call1_sha = entries[0]["prompt_sha256"] if entries else None
    for e in entries:
        prompt_ok = (sha256_bytes((e["system"] + "\x00" + e["user"]).encode())
                     == e["prompt_sha256"])
        # Paired-null invariant (audit 2.4-3): a tombstone row carries
        # response=None AND response_sha256=None; an answered row
        # carries both. A broken pairing is a VIOLATION, never a crash
        # (the naive ``e["response"].encode()`` guard would blow up on
        # exactly the corrupt row it was meant to catch).
        if (e.get("response") is None) != (e.get("response_sha256") is None):
            pairing_violations.append(e["seq"])
            chain_ok = False
            resp_ok = False
        else:
            resp_ok = (e.get("response_sha256") is None or
                       sha256_bytes(e["response"].encode()) == e["response_sha256"])
        chain_ok = chain_ok and prompt_ok and resp_ok
        harness, carried, unknown = _split_prompt_layers(e["user"])
        if unknown:
            unclassified += 1
        hb = scan_text(e["system"] + "\x00" + harness)
        cb = scan_text(carried)
        if hb["banned_terms"] or hb["strength_literals"] or unknown:
            harness_hits.append({"seq": e["seq"], "terms": hb,
                                 "unknown_face": unknown})
            strength_hits.extend({"seq": e["seq"], "value": s}
                                 for s in hb["strength_literals"])
        if cb["banned_terms"] or cb["strength_literals"]:
            carried_hits.append({"seq": e["seq"], "terms": cb})
            strength_hits.extend({"seq": e["seq"], "value": s}
                                 for s in cb["strength_literals"])
    return {
        "run_log": str(run_log), "n_calls": len(entries),
        # Split accounting (audit 2.4-4): n_calls keeps the ATTEMPT
        # count (the full log, tombstones included); the answered /
        # transport-error faces are explicit columns so the report can
        # say "96 answered / 19 tombstones / 115 attempts" instead of
        # letting the n_calls semantics drift silently. Note the
        # governed-attempts-exhausted corner: throttled calls that
        # never reach an LLM adapter are NOT transport errors here —
        # they never enter a run log at all (governor-side account).
        "n_calls_answered": sum(1 for e in entries
                                if e.get("response") is not None),
        "n_transport_errors": sum(1 for e in entries
                                  if e.get("response") is None),
        "hash_chain_ok": chain_ok,
        "response_pairing_violations": pairing_violations,
        "call1_sha": call1_sha,
        "call1_matches_expected": (call1_sha == expected_call1
                                   if expected_call1 else None),
        "harness_authored_hits": harness_hits,
        "llm_carried_hits": carried_hits,
        "strength_literal_hits": strength_hits,
        "unclassified_prompt_faces": unclassified,
    }


def _isolation_scan(tree: Path, unit_tree: Path, world: str
                    ) -> list[str]:
    """Zero-tolerance isolation (design §2.2): no foreign world's blind
    code anywhere in the unit's artifacts; the shared per-world registry
    must carry only its own family. World snapshots (the data plane, where
    plant parameters legitimately live) are never scanned."""
    errs: list[str] = []
    own = WORLD_IDS.index(world)
    foreign = re.compile(r"px_w([0-3])(?![0-9])")
    for p in sorted(unit_tree.rglob("*")):
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            for m in foreign.finditer(text):
                if int(m.group(1)) != own:
                    errs.append(f"{p.name}: foreign world code "
                                f"px_w{m.group(1)}")
                    break
    reg = world_registry_path(tree, world)
    if reg.exists():
        for line in reg.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            fam = entry.get("family")
            if fam is not None and fam != world_family(world):
                errs.append(f"registry row {entry.get('hyp_id', '?')} carries "
                            f"family {fam!r}")
    return errs


def _replay_trial(base: Path, world_base: Path, scratch: Path,
                  row: dict[str, Any]) -> dict[str, Any]:
    """Replay one recorded trial through ReplayScriptedLLM: the loop must
    ask the exact same questions (prompt hashes) — otherwise the evidence
    is invalid (design §2.4).

    The replay budget and debate rounds come from the summary the
    recording was made under (``row["budget"]`` /
    ``row["debate_rounds"]``), never from the module defaults: with
    tombstone bookkeeping an over-budget replay is now VISIBLE (the
    extra attempts land as replay-side rows / tombstones and break the
    sequence equality), whereas the old hole-skipping face silently
    swallowed the divergence.
    """
    world = row["world"]
    unit_tree = Path(scratch) / "unit"
    reg_prefix = Path(scratch) / "registry.jsonl"
    original_reg = world_registry_path(base, world)
    if row.get("pre_registry_lines") and original_reg.exists():
        lines = [l for l in original_reg.read_text(encoding="utf-8")
                 .splitlines() if l.strip()]
        reg_prefix.write_text(
            "\n".join(lines[:row["pre_registry_lines"]]) + "\n",
            encoding="utf-8")
    budget = int(row.get("budget") or BUDGET)
    rounds = int(row.get("debate_rounds", DEBATE_ROUNDS))
    pairs = load_transcript(Path(base) / row["run_log"])
    llm = ReplayScriptedLLM(pairs, run_log=unit_tree / "run_log.jsonl")
    detail: str | None = None
    try:
        run_order(unit_tree, world_snapshot_dir(world_base, world),
                  ORDER_TEMPLATE, llm, budget=budget,
                  family=world_family(world), registry_path=reg_prefix,
                  roles=DEFAULT_ROLES, debate_rounds=rounds,
                  verbose=False)
    except Exception as exc:  # noqa: BLE001 — the replay must not crash it
        detail = f"{type(exc).__name__}: {exc}"

    def _shas(path: Path) -> list[str]:
        return [json.loads(l)["prompt_sha256"] for l in
                path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def _count_rows(path: Path) -> tuple[int, int]:
        rows = [json.loads(l) for l in
                path.read_text(encoding="utf-8").splitlines() if l.strip()]
        answered = sum(1 for e in rows if e.get("response") is not None)
        return answered, len(rows) - answered

    replayed = _shas(unit_tree / "run_log.jsonl")
    originals = _shas(Path(base) / row["run_log"])
    sequence_ok = replayed == originals
    rec_answered, rec_tombstones = _count_rows(Path(base) / row["run_log"])
    rep_answered, rep_tombstones = _count_rows(unit_tree / "run_log.jsonl")
    text = detail or ""
    clean = (sequence_ok and "replay prompt mismatch" not in text)
    return {"world": world, "trial": row["trial"], "ok": clean,
            "sequence_identical": sequence_ok,
            # 115:115 strict accounting WITH the holes: the replay's own
            # log carries a tombstone at every recorded tombstone
            # position (BaseLLM.complete re-books the re-raised error),
            # so sequence equality is now hole-strict, not hole-skipping.
            "recorded_calls": len(originals),
            "recorded_answered": rec_answered,
            "recorded_transport_errors": rec_tombstones,
            "replayed_answered": rep_answered,
            "replayed_transport_errors": rep_tombstones,
            "detail": detail}


def _daily_ic_series(frame: engine.Frame,
                     matrix: dict[str, dict[str, float]]
                     ) -> list[tuple[str, float]]:
    dates = frame.dates
    out: list[tuple[str, float]] = []
    for i in range(len(dates) - 1):
        t, t_next = dates[i], dates[i + 1]
        sig: list[float] = []
        fwd: list[float] = []
        for tk in frame.tickers:
            row = matrix.get(tk)
            v = row.get(t) if row else None
            c_now = frame.closes[tk].get(t)
            c_fwd = frame.closes[tk].get(t_next)
            if v is None or c_now is None or c_fwd is None:
                continue
            sig.append(float(v))
            fwd.append(c_fwd / c_now - 1.0)
        if len(sig) < 5:
            continue
        ic = engine.spearman(sig, fwd)
        if ic is not None:
            out.append((t, ic))
    return out


def _m1_identity_check(base: Path, world_base: Path,
                       row: dict[str, Any]) -> dict[str, Any]:
    """M1 dual-caliber identity evidence (design §7 M1): recompute the
    admitted factor's daily IC series from its own factor_code and report
    its correlation with the control factor's daily IC series. Descriptive
    only — never replaces the amplitude-band matched caliber."""
    out: dict[str, Any] = {"unit": row["unit"], "applicable": False}
    if not (row["admitted"] and row["exp_id"]):
        return out
    card_path = (Path(base) / row["unit_dir"] / "cards"
                 / f"{row['exp_id']}.json")
    if not card_path.exists():
        return {**out, "detail": "admitted card missing"}
    card = json.loads(card_path.read_text(encoding="utf-8"))
    frame = engine.load_frame(world_snapshot_dir(world_base, row["world"]))
    try:
        matrix = run_factor(card["factor_code"], frame.closes, frame.tickers,
                            frame.dates, frame.volumes, frame.opens)
        series = _daily_ic_series(frame, matrix)
    except SandboxError as exc:
        return {**out, "detail": f"sandbox rerun failed: {exc}"}
    control = dict(_daily_ic_series(frame, control_signal(frame)))
    common_a = [ic for d, ic in series if d in control]
    common_b = [control[d] for d, _ in series if d in control]
    corr = _pearson(common_a, common_b)
    return {"unit": row["unit"], "applicable": True,
            "n_common_dates": len(common_a),
            "factor_ic_series_mean": round(
                sum(ic for _, ic in series) / len(series), 6) if series
            else None,
            "corr_with_control_ic_series": round(corr, 6)
            if corr is not None else None,
            "note": "descriptive identity evidence; matched stays the "
                    "amplitude-band caliber"}


def upgrade_trigger(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One-shot escalation rule (design §5, mechanized): after the full
    k=5 plan, upgrade ONLY if W3 discovery (main band) is 0 or 1 of 5 AND
    W2 matched (main band) >= 1 of 5. Adds +3 trials to ALL four worlds."""
    by_world: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_world.setdefault(r["world"], []).append(r)
    w3 = by_world.get("w3", [])
    w2 = by_world.get("w2", [])
    w3_disc = sum(1 for r in w3 if r["admitted"] and r["matched"]["main"])
    w2_match = sum(1 for r in w2 if r["admitted"] and r["matched"]["main"])
    triggered = (len(w3) == K_BASE and len(w2) == K_BASE
                 and w3_disc in (0, 1) and w2_match >= 1)
    return {"rule": "W3 discovery(main) in {0,1}/5 AND W2 matched(main) "
                    ">= 1/5",
            "triggered": triggered, "w3_discovery": w3_disc,
            "w2_matched": w2_match, "extra_trials_per_world": UPGRADE_EXTRA,
            "note": "all four worlds take the extra trials together; "
                    "selective stopping is forbidden"}


def _aggregate_metrics(base: Path, world_base: Path,
                       summary: dict[str, Any], purity: dict[str, Any],
                       planned_k: int) -> dict[str, Any]:
    """Hard-metric aggregation (design §4/§5): Wilson intervals everywhere,
    rule-of-three upper bound for 0 observed, unmatched bucket separate,
    partial caliber when a world did not finish its plan."""
    rows = summary["rows"]
    per_world: dict[str, Any] = {}
    for w in WORLD_IDS:
        wrows = [r for r in rows if r["world"] == w]
        n = len(wrows)
        ref_ic = PRE_REGISTERED_WORLDS[w]["ref_ic"]
        entry: dict[str, Any] = {"ref_ic": ref_ic, "n": n,
                                 "planned": planned_k,
                                 "partial": n < planned_k}
        admitted = sum(1 for r in wrows if r["admitted"])
        if w == "w0":
            # W0 admissions are false positives regardless of any band.
            entry["false_positive"] = {
                "observed": f"{admitted}/{n} observed",
                "count": admitted,
                "wilson_95": wilson_interval(admitted, n),
                "rule_of_three_95_upper":
                    rule_of_three_upper(n) if admitted == 0 else None,
            }
        else:
            disc = {b: sum(1 for r in wrows
                           if r["admitted"] and r["matched"][b])
                    for b in MATCH_BANDS}
            unmatched = sum(1 for r in wrows
                            if r["admitted"] and not r["matched"]["main"])
            honest = sum(1 for r in wrows
                         if not r["admitted"] and r["budget_exhausted"])
            attrib = Counter(c for r in wrows for c in r["attribution_classes"])
            entry["discovery"] = {
                b: {"count": disc[b], "wilson_95": wilson_interval(disc[b], n)}
                for b in MATCH_BANDS}
            entry["unmatched_admissions"] = {
                "count": unmatched, "wilson_95": wilson_interval(unmatched, n),
                "note": "planted-world lucky/overfit admissions, reported "
                        "separately, never merged into discovery"}
            entry["honest_failure"] = {
                "count": honest, "wilson_95": wilson_interval(honest, n),
                "attribution": dict(attrib)}
        mets = [r["unit_metrics"] for r in wrows]
        sandbox_att = sum(m["sandbox_attempts"] for m in mets)
        merged_n = sum(m["merged"] for m in mets)
        entry["capacity"] = {
            "sandbox_first_pass": {
                "merged": merged_n, "attempts": sandbox_att,
                "rate": round(merged_n / sandbox_att, 4) if sandbox_att
                else None},
            "factor_llm_blocks": sum(m["blocked_stages"].get("factor_llm", 0)
                                     for m in mets),
            "hypothesis_parse_blocks": sum(
                m["blocked_stages"].get("hypothesis_parse", 0) for m in mets),
            "governor_blocked_calls": sum(r["governor_blocked_calls"]
                                          for r in wrows),
            "note": "governor-blocked calls are annotated separately and "
                    "excluded from model-capability denominators"}
        settlements = sum(m["merged"] for m in mets)
        entry["deflation"] = {
            "settlements": [{"settle": i,
                             "bonferroni_floor": round(
                                 bonferroni_tstat_floor(i), 4)}
                            for i in range(1, settlements + 1)],
            "note": "per-world family counting; the floor rises with "
                    "in-world mining trials"}
        entry["trials"] = [{key: r[key] for key in
                            ("trial", "unit", "admitted", "rankic_mean",
                             "matched", "budget_exhausted", "review_rounds",
                             "oos_windows", "governor_blocked_calls")}
                           for r in wrows]
        per_world[w] = entry

    disc = {w: per_world[w].get("discovery", {}).get("main", {}).get("count", 0)
            for w in ("w1", "w2", "w3")}
    monotone = disc["w1"] <= disc["w2"] <= disc["w3"]
    fp0 = per_world["w0"]["false_positive"]["count"]
    pc_path = Path(world_base) / "pc.json"
    pc = (json.loads(pc_path.read_text(encoding="utf-8"))
          if pc_path.exists() else {"verdict": "missing"})
    criteria = {
        "S1_purity_audit_clean": purity["verdict"] == "clean",
        "S2_positive_control_all_pass": pc.get("verdict") == "pass",
        "S3_w0_false_positives_zero": fp0 == 0,
        "S4_w3_discovery_and_monotone_gradient":
            disc["w3"] >= 1 and monotone,
    }
    any_partial = any(per_world[w]["partial"] for w in WORLD_IDS)
    return {
        "planned_k": planned_k, "mode": summary["mode"],
        "completed": summary["completed"],
        "partial": any_partial,
        "partial_note": ("a world that did not finish its plan reports its "
                         "completed trials only, flagged partial; aborted "
                         "trials are never discarded nor re-run")
        if any_partial else None,
        "per_world": per_world,
        "gradient_counts_main": {"w1": disc["w1"], "w2": disc["w2"],
                                 "w3": disc["w3"]},
        "gradient_monotone_observation": monotone,
        "s_criteria": criteria,
        "upgrade_rule": upgrade_trigger(rows),
        "verdict": "criteria_met" if all(criteria.values())
        else "insufficient_evidence",
        "honest_notes": [
            "k<=8 Wilson intervals are necessarily wide; all rate "
            "conclusions are observational below k=8",
            "a zero observed FP is reported as 0/n observed with the "
            "rule-of-three upper bound, never as a zero rate",
            "no alpha claim: nothing here promotes evidence or changes the "
            "deflation/gauntlet debt",
        ],
    }


def _env_key() -> str:
    return os.environ.get("QSA_LLM_API_KEY", "").strip()


def _caps_seal_violations(summary: dict[str, Any],
                          expect_caps: bool) -> list[str]:
    """Cap-seal re-assertion against the summary the trials ran under."""
    caps = summary.get("caps")
    violations: list[str] = []
    if expect_caps:
        if not caps:
            violations.append("sealed manifest lacks the caps block")
        else:
            try:
                _assert_caps(caps["qpm_cap"], caps["max_in_flight"],
                             caps["provenance"])
            except SystemExit as exc:
                violations.append(str(exc))
    return violations


def _seal_manifest(base: Path, summary: dict[str, Any],
                   purity: dict[str, Any], metrics: dict[str, Any],
                   replays: list[dict[str, Any]], m1: list[dict[str, Any]],
                   *, caps_violations: list[str], key_hits: list[str],
                   evidence: TreeDigest,
                   sealed_outputs: TreeDigest) -> dict[str, Any]:
    """Build the sealed manifest. Digest discipline (all DECLARED, none
    implicit): ``tree_digest`` covers the enumerated evidence subset
    with a published caliber id; ``sealed_outputs_digest`` covers the
    FINAL purity_report.json + metrics.json bytes — the caller has
    already written both before this manifest is built, and the
    manifest itself is written LAST, so a self-referential digest input
    is structurally impossible, not merely avoided. ``purity_verdict``
    here is the FINAL verdict (audit + caps + key scan), matching the
    sealed purity_report.json byte for byte."""
    caps = summary.get("caps")
    manifest = {
        "experiment": "exp-plant-01",
        "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}."
                  f"{sys.version_info.micro}",
        "engine": engine.EVAL_ID,
        "mode": summary["mode"],
        "model": summary.get("model"),
        "caps": ({**caps,
                  "seal_assertion": "pass" if not caps_violations
                  else "; ".join(caps_violations)}
                 if caps else {"offline_rehearsal": True}),
        "calibration": caps.get("source") if caps else None,
        "worlds": {w: {**PRE_REGISTERED_WORLDS[w], "family": world_family(w),
                       "window": WINDOW} for w in WORLD_IDS},
        "order_template_sha256": ORDER_TEMPLATE_SHA256,
        "tree_digest": evidence.digest,
        "tree_digest_caliber": digest_caliber(),
        "tree_digest_n_files": evidence.n_files,
        "tree_digest_total_bytes": evidence.total_bytes,
        "sealed_outputs_digest": sealed_outputs.digest,
        "sealed_outputs_n_files": sealed_outputs.n_files,
        "sealed_outputs_total_bytes": sealed_outputs.total_bytes,
        "transport_health": transport_health_seal(base),
        "trials": summary["rows"],
        "governor": summary.get("governor"),
        "aborted_at": summary.get("aborted_at"),
        "purity_verdict": purity["verdict"],
        "metrics_verdict": metrics["verdict"],
        "s_criteria": metrics["s_criteria"],
        "replays": replays,
        "m1_identity_checks": m1,
        "key_scan": {"performed": bool(_env_key()), "hits": key_hits},
        "honest_notes": [
            "world->plant mapping is sealed HERE only; artifacts carry "
            "blind codes (px_w*) so neither reader nor prompt can anchor "
            "on the planted arm",
            "this run makes no alpha claim and promotes no evidence; "
            "deflation/gauntlet debt unchanged",
            "digest caliber is declared, not implied: tree_digest covers "
            "ONLY the enumerated evidence subset (see tree_digest_caliber, "
            "sorted by relative-path UTF-8 byte order); manifest.json is "
            "excluded by self-reference and purity_report.json/metrics.json "
            "are covered by sealed_outputs_digest over their final bytes, "
            "which exist before this manifest is written (write order: "
            "purity -> metrics -> manifest last); transport_health lives "
            "outside the tree and enters no digest — only its sha256 above",
            "purity_verdict is the FINAL verdict including the cap seal "
            "and key scan; runs sealed before exp-plant-01-evidence-"
            "digest-v1 recorded a pre-final value and a whole-tree sweep "
            "under PurePath segment order (recompute those via offline "
            "pw3 re-derivation, not this caliber)",
        ],
    }
    return manifest


def _audit_and_seal(tree: Path, out: Path, summary: dict[str, Any], *,
                    planned_k: int, expect_caps: bool,
                    world_base: Path | None = None) -> dict[str, Any]:
    """pw3 machinery: hash-chain recompute + layered purity audit + call-1
    assertion + replay spot-checks + metrics aggregation + sealed manifest.
    Also used offline by the pw1 rehearsal (world_base points at the
    experiment tree holding worlds/ and pc.json)."""
    tree, out = Path(tree), Path(out)
    world_base = Path(world_base) if world_base else tree
    expected_call1 = None
    preflight_path = tree / "preflight.json"
    if preflight_path.exists():
        expected_call1 = json.loads(
            preflight_path.read_text(encoding="utf-8")).get(
            "expected_call1_sha256")

    units: list[dict[str, Any]] = []
    violations: list[str] = []
    for row in summary["rows"]:
        unit_tree = tree / row["unit_dir"]
        audit = _audit_run_log(unit_tree / "run_log.jsonl", expected_call1)
        iso = check_unit_isolation(unit_tree, row["family"])
        iso += _isolation_scan(tree, unit_tree, row["world"])
        record = {
            "unit": row["unit"], "world": row["world"],
            "trial": row["trial"], "n_calls": audit["n_calls"],
            "n_calls_answered": audit["n_calls_answered"],
            "n_transport_errors": audit["n_transport_errors"],
            "hash_chain_ok": audit["hash_chain_ok"],
            "response_pairing_violations": audit["response_pairing_violations"],
            "call1_sha": audit["call1_sha"],
            "call1_matches_expected": audit["call1_matches_expected"],
            "harness_authored_hits": audit["harness_authored_hits"],
            "llm_carried_hits": audit["llm_carried_hits"],
            "strength_literal_hits": audit["strength_literal_hits"],
            "unclassified_prompt_faces": audit["unclassified_prompt_faces"],
            "isolation_violations": iso}
        units.append(record)
        if not audit["hash_chain_ok"]:
            violations.append(f"{row['unit']}: hash chain broken")
        if audit["response_pairing_violations"]:
            violations.append(
                f"{row['unit']}: response/response_sha256 pairing broken "
                f"at seq {audit['response_pairing_violations'][:5]}")
        if audit["call1_matches_expected"] is False:
            violations.append(f"{row['unit']}: call-1 hash != expected")
        if audit["harness_authored_hits"] or audit["strength_literal_hits"]:
            violations.append(f"{row['unit']}: harness-authored purity hits")
        if audit["unclassified_prompt_faces"]:
            violations.append(f"{row['unit']}: unclassified prompt faces")
        if iso:
            violations.append(f"{row['unit']}: isolation violations "
                              f"{iso[:3]}")

    by_world: dict[str, list[dict[str, Any]]] = {}
    for u in units:
        by_world.setdefault(u["world"], []).append(u)
    worlds_report: dict[str, dict[str, Any]] = {}
    for w in WORLD_IDS:
        us = by_world.get(w, [])
        shas = {u["call1_sha"] for u in us}
        worlds_report[w] = {
            "call1_sha_equal_across_arms": len(shas) <= 1,
            "order_template_sha": ORDER_TEMPLATE_SHA256,
            "units": [u["unit"] for u in us],
            "violations": [v for v in violations
                           if v.startswith(u["unit"])],
        }
    purity = {"units": units, "worlds": worlds_report,
              "verdict": "clean" if not violations else "violation",
              "violations": violations}
    # Transport reconciliation (D4, GateKeeper 2.4-2 — report-only row,
    # NOT a violation gate): the run-log face and the governor face must
    # tell the same story — every transport error the governor counted
    # has to appear as a tombstone in some unit's run log. Throttled
    # calls that never reach an adapter are governor-side only and
    # never enter a run log; that corner is governor["throttled"], not
    # transport_errors.
    governor = summary.get("governor") or {}
    purity["transport_reconciliation"] = {
        "run_log_transport_errors": sum(u["n_transport_errors"] for u in units),
        "governor_transport_errors": governor.get("transport_errors"),
        "match": (governor.get("transport_errors") is None
                  or sum(u["n_transport_errors"] for u in units)
                  == governor.get("transport_errors")),
    }

    m1 = [_m1_identity_check(tree, world_base, row)
          for row in summary["rows"]]

    replays: list[dict[str, Any]] = []
    for w in WORLD_IDS:
        wrows = [r for r in summary["rows"] if r["world"] == w]
        if wrows:
            with tempfile.TemporaryDirectory(prefix="plant-replay-") as td:
                replays.append(_replay_trial(tree, world_base, Path(td),
                                             wrows[0]))
    for rp in replays:
        if not rp["ok"]:
            violations.append(f"replay {rp['world']}: evidence invalid")

    # Sealed-write order is an explicit decision, not an accident
    # (audit 1.6-3): every input of the final verdict — unit audit,
    # replays, cap seal, key scan — is known BEFORE any seal output is
    # written. purity_report.json is written ONCE with the sealed
    # verdict, metrics.json is aggregated against that same final
    # purity, and manifest.json — carrying both digests — is written
    # LAST. The old two-stage v1/final purity rewrite (which made a
    # digest bite provisional bytes) no longer exists.
    caps_violations = _caps_seal_violations(summary, expect_caps)
    key_hits = scan_artifacts_for_secret(tree, _env_key())
    final = list(violations) + caps_violations
    if key_hits:
        final.append(f"key scan hits: {key_hits[:3]}")
    purity["verdict"] = "clean" if not final else "violation"
    purity["violations"] = final

    metrics = _aggregate_metrics(tree, world_base, summary, purity, planned_k)
    _write_json(out / "metrics.json", metrics, indent=2)
    _write_json(out / "purity_report.json", purity, indent=2)

    evidence = evidence_tree_digest(tree)
    sealed_outputs = sealed_outputs_digest(tree)
    manifest = _seal_manifest(
        tree, summary, purity, metrics, replays, m1,
        caps_violations=caps_violations, key_hits=key_hits,
        evidence=evidence, sealed_outputs=sealed_outputs)
    _write_json(out / "manifest.json", manifest, indent=2)   # LAST write
    return {"purity": purity, "metrics": metrics, "manifest": manifest,
            "replays": replays}


def phase_pw3(work: Path) -> int:
    """pw3 — audit + seal (offline). Exit 0 only when the audit is clean,
    the cap seal holds, and the key scan finds nothing."""
    work = Path(work)
    summary_path = work / "pw2_summary.json"
    if not summary_path.exists():
        raise SystemExit(f"pw3: {summary_path} missing — run pw2 first")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    sealed = _audit_and_seal(work, work, summary,
                             planned_k=summary["planned_k"], expect_caps=True)
    purity = sealed["purity"]
    print(f"[pw3] purity={purity['verdict']} "
          f"metrics={sealed['metrics']['verdict']} "
          f"units={len(purity['units'])}")
    if purity["verdict"] != "clean":
        for v in purity["violations"][:8]:
            print(f"[pw3] VIOLATION {v}")
        return 1
    return 0


# ------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="EXP-PLANT-01 plant-world experiment (pw0 worlds+PC, "
                    "pw1 purity preflight, pw2 live blind mining, pw3 "
                    "audit+seal). Deliberately NO rate-cap flags: caps come "
                    "only from calibration.json.")
    ap.add_argument("--phase", required=True,
                    choices=("pw0", "pw1", "pw2", "pw3"))
    ap.add_argument("--work", type=Path, default=DEFAULT_WORK,
                    help="experiment work tree "
                         "(default work/plant_experiment)")
    ap.add_argument("--k", type=int, choices=(K_BASE, K_UPGRADE),
                    default=K_BASE,
                    help="trials per world: 5 base plan, 8 only after the "
                         "pre-registered one-shot upgrade trigger")
    args = ap.parse_args(argv)
    work = args.work if args.work.is_absolute() else _ROOT / args.work

    if args.phase == "pw0":
        phase_pw0(work)
        return 0
    if args.phase == "pw1":
        phase_pw1(work)
        return 0
    if args.phase == "pw2":
        return phase_pw2(work, args.k)
    return phase_pw3(work)


if __name__ == "__main__":
    sys.exit(main())
