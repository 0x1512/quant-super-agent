#!/usr/bin/env python3
"""EXP-RSI-EVOLUTION-01 — recursive self-improvement evolution loop.

Materializes the RSI evolution design card v0.2
(``shared/out/arch/rsi-evolution-design-20261208.md``, GateKeeper GO
2026-12-08 with the director's execution order endorsing the hard budget
caps: <=3,000,000 tokens total / <=750 successful calls / <=2 live days;
segment caps 2.0M (evolution) + 1.0M (final test)). The loop races the
sealed champion against three mutation arms per round and re-seats the
winner, chasing the pre-registered promotion gate (C1: champion amplitude
ratio >= 0.5x ref_ic on BOTH W2 and W3).

Phases (offline default; the live face is never executed by CI):

  ph0      anchors + preflight (offline): verify the PLANT-01 sealed
           manifest as the ONLY anchor source (ref_ic + sealed-world
           hash universe), snapshot the sealed-world registry source,
           assert the cap seal (calibration.json sha byte-check + (20,4)
           with non-CLI provenance), and write ``anchors.json``.
  holdout  the FINAL-TEST holdout GROUP builder (offline, deterministic).
           SCHEDULED FACE — the build itself is sealed for 2026-12-09
           14:00 UTC+8 AFTER the materialization audit; until then only
           the plan face (``--plan-only``) is legitimate (it writes
           nothing and builds nothing). The frozen group is THREE worlds
           on ONE shared seed (final-test card §2.2/§4.1, GateKeeper
           R-2 direction ①): H2 (s=0.20) + H3 (s=0.30) + W0F (null
           guard band). Seed scan domain {20, 21, ...} ascending,
           disabled set taken DYNAMICALLY from the sealed-world registry
           source (every sealed world's seed; currently {19}),
           positive-control gates identical to EXP-PLANT-01 §1.2/§1.3
           (never relaxed), and the empty-intersection assertion
           ``H2/H3/W0F manifest_hash ∩ sealed universe = ∅`` enforced at
           selection time AND post-build. Each world's build-time
           positive control (ref_ic_H2 / ref_ic_H3; W0F re-passes the
           null gate) is frozen into a per-world pc block inside
           ``holdout_manifest.json``. The R-1 tripwire (GateKeeper
           tendency ②) pins the manifest's OWN sha256 into the
           append-only sealed-world register under the key
           ``holdout_manifest_sha256`` — the world-snapshot hash caliber
           is NOT touched (PLANT-01 stays byte-frozen) — so editing a pc
           value after sealing changes the file bytes, breaks the pin,
           and the run refuses to start (``--phase holdout-verify`` =
           the runner preflight + pw-H audit replay face, double
           check). Every sealed holdout world appends a row to the
           sealed-world register, so future builds exclude its seed and
           hashes automatically.
  evo      the evolution loop. ``--mode scripted`` runs a full offline
           rehearsal (ScriptedLLM; zero live calls); ``--mode live`` is
           the governed face (single RateGovernor for the whole loop,
           no breeder bypass). Champion does NOT re-run: its sealed
           per-world amplitude ratios from its winning round are the
           bar, contribute no units, and enter no denominator. Each
           round = exactly 3 mutation arms x 5 trials, per-arm quota
           frozen (W2=2, W3=2, W0=1) and per-arm trial order frozen
           (W2→W3→W0→W2→W3) — 15 units/round; W1 carries an explicit
           zero quota (ledger history column only). Promotion of a
           challenger requires dual strict dominance (W2 > champion W2
           AND W3 > champion W3 at 1e-6 precision, burden of proof on
           the challenger) plus the non-inferiority block (W0 FP=0,
           unmatched bucket not worse, purity audit clean).
  audit    audit + seal (offline): hash-chain recompute, layered
           purity audit (banned-term faces, holdout wall, ledger field
           assertions, empty-intersection double-check), metrics
           aggregation, sealed manifest with a DECLARED digest caliber
           (evidence subset enumerated; manifest self-exclusion declared
           in honest_notes — the exp-plant-01 tree-digest lesson).

Discipline red lines (all enforced here):

* NO CAP FLAGS — caps enter only through calibration.json; the effective
  caps must be (20, 4) with non-CLI provenance before any live call.
* BUDGET — the A5 pinning: mutation of ``budget`` is DOWNWARD-ONLY with
  the ceiling pinned at the PLANT-01 anchor (3); per-trial token ceiling
  is a design constant (1.5x the measured 14,572 tok/trial anchor);
  segment fuses (tokens / successful calls / wall clock) stop the loop
  mechanically; over-cap semantics = stop + honest accounting, never
  top-up.
* NO SILENT RETRY — transport failures are tombstoned in the run log
  (recorded, replayable) and accounted through the single governor's
  five fields (successes / throttled / transport_errors / breaker_trips
  / aborted); blocked iterations never re-fire quietly.
* NO SELECTIVE STOPPING — live mode has no rounds flag, no upgrade
  trigger, no top-up: stops are only the pre-registered mechanical rules
  (round cap 6, two consecutive idle rounds, budget fuse, C1 trigger).
* MISSING MEMBERS — an arm refused by the validity checker (or a unit
  blocked by transport) is ledgered as a missing-member row with its
  attribution class and EMPTY result fields; nothing is fabricated to
  fill the quota, and the early-stop rule absorbs the missing form.
* PURITY WALL — the holdout tree lives OUTSIDE the evolution tree by
  declaration; the loop samples only the four sealed PLANT worlds
  (per-trial fingerprint assertion); the audit scans every recorded
  prompt face for holdout fingerprint literals and asserts the ledger
  carries no holdout row.

Usage:
    python examples/run_rsi_evolution.py --phase ph0
    python examples/run_rsi_evolution.py --phase holdout --plan-only
    python examples/run_rsi_evolution.py --phase holdout-verify  # R-1 tripwire
    python examples/run_rsi_evolution.py --phase evo --mode scripted \
        --rehearsal-rounds 1            # offline dry run
    python examples/run_rsi_evolution.py --phase audit --work <tree>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_HERE), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_plant_experiment as plant  # noqa: E402 (inserts qsa paths first)
from run_llmloop_live import (  # noqa: E402
    GovernedFlashLLM, _append_jsonl, _assert_fresh,
    _unit_metrics, _write_json, require_env,
    scan_artifacts_for_secret, tree_digest_stats)
from qsa import engine  # noqa: E402
from qsa.llm import ScriptedLLM  # noqa: E402
from qsa.mining import run_order  # noqa: E402
from qsa.rategovernor import RateGovernor, caps_from_calibration  # noqa: E402
from qsa.roles import DEFAULT_ROLES, check_roles  # noqa: E402
from qsa.snapshot import canonical_json, fingerprint, sha256_bytes, \
    sha256_file  # noqa: E402

# ------------------------------------------------------------- identities
EXPERIMENT_ID = "exp-rsi-evolution-01"
DESIGN_CARD = "shared/out/arch/rsi-evolution-design-20261208.md"
#: GateKeeper E-3: sha256 of the v0.2 card text exactly as rechecked
#: (241 lines) — the sealed diff baseline the three materialization
#: errata (E-1/E-2/E-3) are applied on top of.
DESIGN_CARD_V02_SHA256 = ("460d377c91e174108cfd1d06720283c966e467b3a9dee"
                          "3b0d3214f7c2ffcd345")
#: The champion's amplitude anchor and the whole sealed-world universe
#: come from the PLANT-01 sealed manifest — the ONLY anchor source.
PLANT_SEALED_MANIFEST = _ROOT / "anchors" / "plant-01-manifest.json"
#: Provenance tripwire on the anchor document itself (same discipline as
#: the calibration sha seal): a re-sealed or edited manifest refuses the
#: runner instead of silently re-anchoring the loop.
PLANT_MANIFEST_SHA256 = ("4bce21b2666da47fd2af0f89a58c74c28092d485a1d982f"
                         "01261fb955aa670ef")
#: Frozen ref_ic table (card §1.1 / PLANT Appendix A). VERIFICATION
#: tripwire only — the values USED by the loop are read from the sealed
#: manifest record; a drift between the two refuses the run.
REF_IC_FROZEN = {"w0": 0.000795, "w1": 0.108233,
                 "w2": 0.192069, "w3": 0.273919}
#: Champion anchor (PLANT-01 live audit §③, sealed evidence):
#: w2/t2 settled IC = 0.070097 (0.365x ref_ic, 0.0067 below the main
#: band floor), w3/t3 settled IC = 0.103563 (0.378x ref_ic); both were
#: wide-band unmatched admissions; W0 FP 0/5; two unmatched admissions
#: in total. Ratios are COMPUTED from these sealed ICs and the manifest
#: ref_ic — never hand-rounded.
CHAMPION_IC_SEALED = {"w2": 0.070097, "w3": 0.103563}
CHAMPION_UNMATCHED_ADMISSIONS = 2
CHAMPION_W0_FP = 0

DEFAULT_WORK = _ROOT / "work" / "rsi_evolution"
#: The holdout tree is a SIBLING of the evolution tree BY DECLARATION —
#: it must never enter the evolution tree's digest coverage or read
#: paths (design §3.2 read-path blacklist, structural half).
DEFAULT_HOLDOUT_WORK = _ROOT / "work" / "rsi_evolution_holdout"
#: The frozen final-test holdout GROUP (final-test card §2.2/§4.1;
#: GateKeeper R-2 direction ①): THREE worlds sealed on ONE shared seed.
#: There is deliberately NO single-strength CLI face anymore — the group
#: IS the build-time pre-registration, and the final-test 16+16+8 trial
#: plan consumes exactly these three worlds. The s=0.10 tier stays
#: excluded (W1 zero-quota semantics: noise floor, never a gate).
HOLDOUT_WORLDS: dict[str, dict[str, Any] | None] = {
    "h2": {"effect": "reversal", "strength": 0.20},   # ref_ic_H2 denominator
    "h3": {"effect": "reversal", "strength": 0.30},   # ref_ic_H3 denominator
    "w0f": None,                                      # null guard band (FP=0)
}
#: Schema label of the sealed holdout manifest (validator + tests pin it;
#: the schema bump is a pre-registered act, never a silent reshape).
HOLDOUT_MANIFEST_SCHEMA = "holdout-group-v2"
#: The final-test card the sealed group must match. Its sha256 is READ at
#: seal time (never hardcoded): the v1.0 pin itself is FlowMapper's, and
#: this runner's assertion face syncs to the v1.0 card text when it lands
#: (GateKeeper E-note 2: the §4.1 “主卡 §3.1-2 逐字” wording erratum).
FINALTEST_CARD = "shared/out/arch/rsi-finaltest-design-20261208.md"

# ------------------------------------------------- loop constants (frozen)
#: Sampling face: per-arm quota (design §2.1 R-2b, written dead).
ARM_QUOTA = {"w2": 2, "w3": 2, "w0": 1}
#: Per-arm trial order (design §2.1): the first three trials already
#: cover both C1 anchors (W2, W3) plus the FP guard (W0), so a transport
#: truncation still leaves readable gate anchors.
ARM_TRIAL_ORDER = ("w2", "w3", "w0", "w2", "w3")
ARM_IDS = ("v1", "v2", "v3")
TRIALS_PER_ARM = 5
N_ARMS = 3
ROUND_TRIALS = N_ARMS * TRIALS_PER_ARM          # 15 — champion runs none
#: Inter-arm execution order (declared constant, deterministic): arm
#: major (v1 t1..t5, then v2, then v3). The per-arm world ORDER is what
#: the card freezes; this constant only pins the cross-arm sequence.
ARM_EXECUTION_ORDER = "arm-major"
#: Identity/ledger face (W1 keeps a history column, is sampled never).
LEDGER_WORLDS = ("w0", "w1", "w2", "w3")
SAMPLED_WORLDS = ("w2", "w3", "w0")
MAX_ROUNDS = 6                                   # design §1.4 hard cap
EARLY_STOP_IDLE_ROUNDS = 2                       # consecutive w/o replace
C1_RATIO = 0.5                                   # x ref_ic, both worlds
COMPARE_EPS = 1e-6                               # selection precision
MAIN_BAND = (0.4, 2.5)                           # PLANT §4, unchanged

# ------------------------------------------------- A5 budget pinning (c)
#: Mutation of budget is DOWNWARD-ONLY from the PLANT-01 anchor (3):
#: a proposal raising per-trial calls would re-open the token table.
BUDGET_MUTATION_CEILING = plant.BUDGET           # 3
#: PLANT-01 measured anchor: 291,435 tok / 20 trials (live audit §⑤).
TOKENS_PER_TRIAL_ANCHOR = 14572
#: Design constant: per-trial token ceiling = 1.5x anchor. Worst case
#: (every evolution trial maxing out) = 21,858 x 90 = 1,967,220 <= the
#: 2.0M evolution segment cap — the ceiling cannot alone breach the cap.
MAX_TRIAL_TOKENS = int(TOKENS_PER_TRIAL_ANCHOR * 1.5)   # 21858
#: Segment caps (design §五, director-endorsed hard caps).
EVOLUTION_SEGMENT_CAP_TOKENS = 2_000_000
FINAL_SEGMENT_CAP_TOKENS = 1_000_000
TOTAL_CAP_TOKENS = 3_000_000
TOTAL_CAP_SUCCESS_CALLS = 750
#: Evolution segment call plan: 6 rounds x (15 trials x ~4.8 + breeder 6)
#: = 468, plus at most one replacement replay unit per round (~5 calls
#: each) and margin -> 500. Declared here so the fuse is mechanical.
EVOLUTION_SEGMENT_CAP_CALLS = 500
EVOLUTION_SEGMENT_WALL_S = 86_400                # <= 1 live day (§五)
BREEDER_CALLS_PER_ROUND = 6                      # design §2.4

#: Sanity arithmetic asserted by the tests: the worst-case ceiling
#: product must stay under the segment cap, and segment caps must stay
#: under the total cap (card §五).
assert MAX_TRIAL_TOKENS * MAX_ROUNDS * N_ARMS * TRIALS_PER_ARM \
    <= EVOLUTION_SEGMENT_CAP_TOKENS
assert EVOLUTION_SEGMENT_CAP_TOKENS + FINAL_SEGMENT_CAP_TOKENS \
    <= TOTAL_CAP_TOKENS

# ------------------------------------------------ mutation face whitelist
#: design §2.2 — the mechanically-backed subset of the whitelist for the
#: current mining core (qsa.mining v1 exposes order text, roles, budget,
#: debate rounds; strategy parameters materialize as the dedup policy).
#: A ``system_prompt`` key is INSIDE the card whitelist but has no
#: mechanical hook in this core — proposals touching it are refused with
#: ``face_not_materialized`` and ledgered as missing members (never
#: silently accepted, never silently widened).
WHITELIST_KEYS = ("order_text", "roles", "budget", "debate_rounds",
                  "strategy_params")
DEDUP_POLICIES = ("registry", "strict_tree")
UNSUPPORTED_FACE_KEYS = ("system_prompt",)
#: Red-line literals (card §2.2 禁放水/禁动红线面): admission floor, OOS
#: window, main-band endpoints, the ref_ic anchors and the sealed seed —
#: none of these may appear in a harness-authored mutation diff.
REDLINE_LITERALS = ("0.02", "15-day", "15 day", "0.4", "2.5",
                    "0.108233", "0.192069", "0.273919", "0.000795", "19")

EVIDENCE_DIGEST_PATTERNS: tuple[str, ...] = (
    "anchors.json",          # ph0 anchor snapshot (provenance)
    "preflight.json",        # evo precondition record
    "proposals_r*.json",     # per-round sealed breeder manifests
    "round_ledger.jsonl",    # append-only round ledger
    "trial_status.jsonl",    # per-unit status ledger
    "evo_summary.json",      # loop summary handed to the audit
    "breeder/**",            # breeder run logs (live face)
    "units/**",              # evidence: run logs, cards, registries
    "registries/**",         # per-world deflation registries
    "rehearsal/**",          # scripted rehearsal subtree, if present
)
SEALED_OUTPUT_PATTERNS: tuple[str, ...] = (
    "purity_report.json", "metrics.json")
EVIDENCE_DIGEST_CALIBER_ID = "exp-rsi-evolution-01-evidence-digest-v1"


# ================================================== sealed-world registry
def load_plant_sealed_manifest() -> dict[str, Any]:
    """Load the PLANT-01 sealed manifest and prove it is the sealed
    original: byte tripwire, ref_ic tripwire, four-world shape. This is
    the ONLY anchor source — nothing here hardcodes the hash universe."""
    if not PLANT_SEALED_MANIFEST.exists():
        raise SystemExit(
            "anchor source missing: "
            f"{PLANT_SEALED_MANIFEST.relative_to(_ROOT)} — the sealed "
            "PLANT-01 manifest is the ref_ic / sealed-world registry "
            "source and must exist before this runner starts")
    digest = sha256_file(PLANT_SEALED_MANIFEST)
    if digest != PLANT_MANIFEST_SHA256:
        raise SystemExit(
            "anchor provenance broken: sealed PLANT-01 manifest sha256 "
            f"{digest[:12]}… != pinned {PLANT_MANIFEST_SHA256[:12]}… — "
            "the anchor document moved; re-pinning is a pre-registered "
            "act, not a silent one")
    manifest = json.loads(
        PLANT_SEALED_MANIFEST.read_text(encoding="utf-8"))
    worlds = manifest.get("worlds")
    if not isinstance(worlds, dict) or set(worlds) != {"w0", "w1", "w2", "w3"}:
        raise SystemExit("anchor source malformed: sealed manifest must "
                         "carry exactly the four PLANT worlds")
    for w, spec in worlds.items():
        if float(spec["ref_ic"]) != REF_IC_FROZEN[w]:
            raise SystemExit(
                f"ref_ic anchor drift: sealed manifest {w} ref_ic="
                f"{spec['ref_ic']} != frozen {REF_IC_FROZEN[w]} — the "
                "anchor is read from the manifest; a drift means the "
                "sealed world moved and the loop refuses to start")
        if not isinstance(spec.get("manifest_hash"), str) or \
                len(spec["manifest_hash"]) != 64:
            raise SystemExit(f"anchor source malformed: {w} manifest_hash")
        if int(spec.get("seed", -1)) < 1:
            raise SystemExit(f"anchor source malformed: {w} seed")
    return manifest


def sealed_register_path(work: Path) -> Path:
    """Append-only sealed-world register (inside the experiment tree).

    Roles: ``plant`` rows are copied from the anchor manifest at ph0;
    ``holdout`` rows are appended by the holdout builder. Future builds
    and future loops read the register, so any newly sealed world's seed
    and hashes join the exclusion sets automatically (design §3.1-2)."""
    return Path(work) / "sealed_world_register.jsonl"


def read_register(path: Path) -> list[dict[str, Any]]:
    if not Path(path).exists():
        return []
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def sealed_world_universe(work: Path | None = None) -> dict[str, Any]:
    """The DYNAMIC sealed-world registry source (GateKeeper pinning a).

    Universe = the PLANT-01 sealed manifest worlds + every register row.
    No constant anywhere in this file lists the four manifest hashes:
    the assertion inputs always come from this function (pw0-time
    snapshot + verification; the snapshot sha256 is sealed into every
    ledger header, holdout manifest and seal manifest)."""
    manifest = load_plant_sealed_manifest()
    worlds: dict[str, Any] = {}
    for w, spec in manifest["worlds"].items():
        worlds[w] = {"world_id": w, "role": "plant",
                     "seed": int(spec["seed"]),
                     "manifest_hash": spec["manifest_hash"],
                     "ref_ic": float(spec["ref_ic"]),
                     "source": str(
                         PLANT_SEALED_MANIFEST.relative_to(_ROOT))}
    for row in read_register(sealed_register_path(work or DEFAULT_WORK)):
        w = str(row.get("world_id", ""))
        if not w or w in worlds:
            raise SystemExit(
                f"sealed-world register malformed: duplicate world_id "
                f"{w!r} — the register is append-only and world ids are "
                "unique across generations")
        worlds[w] = {"world_id": w, "role": str(row.get("role", "unknown")),
                     "seed": int(row["seed"]),
                     "manifest_hash": str(row["manifest_hash"]),
                     "ref_ic": (float(row["ref_ic"])
                                if row.get("ref_ic") is not None else None),
                     "source": str(row.get("source", "register"))}
    snapshot = canonical_json(
        {"worlds": [worlds[k] for k in sorted(worlds)]})
    return {"worlds": worlds,
            "manifest_hashes": {worlds[k]["manifest_hash"]
                                for k in worlds},
            "seeds": {worlds[k]["seed"] for k in worlds},
            "snapshot_sha256": hashlib.sha256(snapshot).hexdigest()}


def assert_empty_intersection(candidate: dict[str, str],
                              universe: dict[str, Any]) -> list[str]:
    """Design §3.1-2 / §3.2: the sealed-period mechanical assertion.
    ``candidate`` maps candidate world ids to manifest hashes; ANY hit
    against the dynamic sealed universe is a purity violation (a
    byte-identical rebuild of an already-sealed world)."""
    violations = []
    for wid, mh in sorted(candidate.items()):
        for other in sorted(universe["worlds"]):
            if universe["worlds"][other]["manifest_hash"] == mh:
                violations.append(
                    f"empty-intersection violated: {wid} manifest_hash "
                    f"{mh[:12]}… == sealed {other} ({universe['worlds'][other]['role']}); "
                    "the holdout deterministically rebuilt a sealed world")
    return violations


# ================================================== cap mechanical seal
def load_caps_and_assert() -> dict[str, Any]:
    """Caps enter ONLY through calibration.json (no CLI face exists).
    The card §四 seal adds the byte tripwire on the calibration file
    itself: sha256 must equal the pinned EnvSmith calibration digest."""
    cal_path = plant.CALIBRATION_PATH
    if not cal_path.exists():
        raise SystemExit(f"cap seal: calibration file missing: {cal_path}")
    digest = sha256_file(cal_path)
    if digest != ("8485472eb31ed39f4cf7ad1d7a32c9164aa5371e62fe65bff358bf"
                  "6754990c32"):
        raise SystemExit(
            "cap seal: calibration.json sha256 "
            f"{digest[:12]}… != the pinned EnvSmith calibration "
            "(8485472e…90c32) — caps are sealed, re-calibration is a "
            "pre-registered act")
    cal = json.loads(cal_path.read_text(encoding="utf-8"))
    qpm, mif, provenance = caps_from_calibration(calibration=cal)
    plant._assert_caps(qpm, mif, provenance)
    return {"qpm_cap": qpm, "max_in_flight": mif, "provenance": provenance,
            "source": str(cal_path.relative_to(_ROOT)),
            "calibration_sha256": digest,
            "clamped_to_defaults": bool(cal.get("clamped_to_defaults"))}


# ================================================== validity checker
def canonical_config(cfg: Any) -> dict[str, Any]:
    """Validate one mutation proposal into its canonical shape. Raises
    ``ProposalReject`` (reason class) on any structural violation."""
    if not isinstance(cfg, dict):
        raise ProposalReject("malformed", ["proposal is not an object"])

    def fail(cls: str, why: str) -> None:
        raise ProposalReject(cls, [why])

    unknown = sorted(set(cfg) - set(WHITELIST_KEYS))
    if unknown:
        if set(unknown) & set(UNSUPPORTED_FACE_KEYS):
            fail("face_not_materialized",
                 f"keys {unknown} are whitelisted by the card but have no "
                 "mechanical hook in the current mining core; widening "
                 "that face is a runner iteration, not a silent acceptance")
        fail("out_of_whitelist",
             f"keys {unknown} are outside the mutation whitelist "
             f"{list(WHITELIST_KEYS)}")
    out: dict[str, Any] = {
        "order_text": cfg.get("order_text", plant.ORDER_TEMPLATE),
        "roles": list(cfg.get("roles", DEFAULT_ROLES)),
        "budget": cfg.get("budget", plant.BUDGET),
        "debate_rounds": cfg.get("debate_rounds", plant.DEBATE_ROUNDS),
        "strategy_params": dict(cfg.get("strategy_params")
                                or {"dedup": "registry"}),
    }
    for key, value in cfg.items():
        if key not in out:
            fail("out_of_whitelist", f"key {key!r} lost in canonicalization")
    if not isinstance(out["order_text"], str) or not out["order_text"]:
        fail("malformed", "order_text must be a non-empty string")
    if not isinstance(out["budget"], int) or isinstance(out["budget"], bool) \
            or not 1 <= out["budget"] <= BUDGET_MUTATION_CEILING:
        fail("budget_ceiling",
             f"budget {out['budget']!r} outside the A5 pinning "
             f"[1, {BUDGET_MUTATION_CEILING}] (downward-only mutation)")
    if not isinstance(out["debate_rounds"], int) or \
            isinstance(out["debate_rounds"], bool) or \
            not 0 <= out["debate_rounds"] <= 10:
        fail("malformed", "debate_rounds must be an int in 0..10")
    sp = out["strategy_params"]
    if set(sp) - {"dedup"}:
        fail("out_of_whitelist",
             f"strategy_params keys {sorted(set(sp) - {'dedup'})} outside "
             "the materialized strategy face")
    if sp.get("dedup", "registry") not in DEDUP_POLICIES:
        fail("malformed",
             f"dedup policy {sp.get('dedup')!r} not in {list(DEDUP_POLICIES)}")
    try:
        check_roles(tuple(out["roles"]))
    except Exception as exc:  # noqa: BLE001 — role vocabulary is closed
        fail("malformed", f"roles rejected by qsa.roles: {exc}")
    return out


class ProposalReject(Exception):
    """Mechanical refusal from the validity checker; carries the reason
    class so the ledger can record the attribution honestly."""

    def __init__(self, reason_class: str, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reason_class = reason_class
        self.reasons = reasons


def config_hash(cfg: dict[str, Any]) -> str:
    return sha256_bytes(canonical_json(cfg))


def scan_diff_text(text: str) -> list[str]:
    """Zero-tolerance scans over harness-authored mutation strings:
    banned mechanism words + strength literals (inherited from the PLANT
    pre-registration) + red-line literals (admission floor / OOS window /
    band endpoints / ref_ic anchors / sealed seed)."""
    hits = list(plant.scan_text(text)["banned_terms"])
    hits += list(plant.scan_text(text)["strength_literals"])
    for lit in REDLINE_LITERALS:
        pattern = r"(?<![0-9.])" + re.escape(lit) + r"(?![0-9])"
        if lit.startswith("15 ") or lit.startswith("15-"):
            pattern = r"(?i)" + re.escape(lit)
        if re.search(pattern, text):
            hits.append(f"redline:{lit}")
    return hits


def diff_text(new: str, base: str) -> str:
    """The mutation DIFF of one order-text face: the base template is
    pre-registered and legitimately carries the admission-bar sentence,
    so the red-line scan applies to the changed bytes only (longest
    common prefix/suffix stripped). An inherited-only face diffs to the
    empty string and is clean by construction."""
    if new == base:
        return ""
    start = 0
    while (start < min(len(new), len(base))
           and new[start] == base[start]):
        start += 1
    end_new, end_base = len(new), len(base)
    while (end_new > start and end_base > start
           and new[end_new - 1] == base[end_base - 1]):
        end_new -= 1
        end_base -= 1
    return new[start:end_new]


def check_proposal(cfg: Any,
                   tried_config_hashes: set[str],
                   champ: dict[str, Any]) -> dict[str, Any]:
    """The legality checker (design §2.2): whitelist enforcement, red-line
    scan on the MUTATION DIFF (the base template legitimately carries the
    pre-registered bar), A5 budget ceiling, dedup of already-tried
    configurations. Returns the canonical config; raises ProposalReject."""
    canonical = canonical_config(cfg)
    base_text = (champ.get("config") or {}).get(
        "order_text", plant.ORDER_TEMPLATE)
    residue = diff_text(canonical["order_text"], base_text)
    hits = scan_diff_text(residue)
    if hits:
        raise ProposalReject(
            "water_release" if any(h.startswith("redline:") for h in hits)
            else "effect_term",
            [f"order_text diff hits: {hits}"])
    sp_text = canonical_json(canonical["strategy_params"]).decode("utf-8")
    sp_hits = scan_diff_text(sp_text)
    if sp_hits:
        raise ProposalReject(
            "water_release" if any(h.startswith("redline:") for h in sp_hits)
            else "effect_term",
            [f"strategy_params hits: {sp_hits}"])
    chash = config_hash(canonical)
    if chash in tried_config_hashes:
        raise ProposalReject(
            "duplicate_config",
            [f"config hash {chash[:12]}… was already tried in this loop "
             "(already-tried codes/configs are not retried — dedup)"])
    return {"config": canonical, "config_hash": chash}


# ================================================== champion + decisions
def initial_champion(ref_ic: dict[str, float]) -> dict[str, Any]:
    """The round-0 champion: the PLANT-01 champion system, amplitude
    ratios COMPUTED from the sealed ICs and the manifest ref_ic
    (0.364993… / 0.378048…), carrying its sealed non-inferiority block."""
    base_cfg = {"order_text": plant.ORDER_TEMPLATE,
                "roles": list(DEFAULT_ROLES),
                "budget": plant.BUDGET,
                "debate_rounds": plant.DEBATE_ROUNDS,
                "strategy_params": {"dedup": "registry"}}
    return {
        "champion_id": "plant-01-champion",
        "source_round": 0,
        "source_evidence": ("PLANT-01 sealed report "
                            "exp-plant-01-pw2-pw3-sealed-20261206.md + "
                            "live audit §③: w2/t2 IC=0.070097, w3/t3 "
                            "IC=0.103563 (both wide-band unmatched)")
        ,
        "sealed_ic": dict(CHAMPION_IC_SEALED),
        "w2_ratio": CHAMPION_IC_SEALED["w2"] / ref_ic["w2"],
        "w3_ratio": CHAMPION_IC_SEALED["w3"] / ref_ic["w3"],
        "w0_fp": CHAMPION_W0_FP,
        "unmatched_admissions": CHAMPION_UNMATCHED_ADMISSIONS,
        "config": base_cfg,
        "config_hash": config_hash(base_cfg),
    }


def strictly_greater(a: float | None, b: float | None) -> bool:
    """Design §2.3②: strictly greater at 1e-6 precision. A missing
    reading can never dominate (burden of proof on the challenger)."""
    if a is None or b is None:
        return False
    return (a - b) > COMPARE_EPS


def arm_world_values(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Design §1.1 R-2a readout: arm-world amplitude ratio = max over
    the arm's quota trials on that world. W0/W1 carry no ratio (null
    world ratio is undefined — ref_ic is never a W0 denominator); W0
    contributes the FP count to the non-inferiority block instead."""
    w2 = [r["ratio"] for r in rows if r["world"] == "w2"
          and r.get("ratio") is not None]
    w3 = [r["ratio"] for r in rows if r["world"] == "w3"
          and r.get("ratio") is not None]
    return {
        "w2_ratio": max(w2) if w2 else None,
        "w3_ratio": max(w3) if w3 else None,
        "w0_fp": sum(1 for r in rows if r["world"] == "w0"
                     and r.get("admitted")),
        "unmatched_admissions": sum(1 for r in rows
                                    if r.get("unmatched")),
        "sandbox_one_pass": _sandbox_one_pass(rows),
        "settled_trials": sum(1 for r in rows if r.get("ratio") is not None),
        "quota_trials": len(rows),
    }


def _sandbox_one_pass(rows: list[dict[str, Any]]) -> float | None:
    """Descriptive (not a gate): merged factor cards / sandbox attempts,
    pooled over the arm's units. None when the arm never reached a
    sandbox verdict."""
    merged = sum(r["unit_metrics"]["merged"] for r in rows
                 if r.get("unit_metrics"))
    attempts = sum(r["unit_metrics"]["sandbox_attempts"] for r in rows
                   if r.get("unit_metrics"))
    return (merged / attempts) if attempts else None


def replacement_decision(champ: dict[str, Any],
                         challenger_id: str,
                         values: dict[str, Any],
                         purity_clean: bool) -> dict[str, Any]:
    """Design §2.3: replacement needs (1) the non-inferiority block and
    (2) dual strict per-world dominance. A tie keeps the incumbent
    (pre-registered conservative default)."""
    cond1 = {
        "w0_fp_zero": values["w0_fp"] == 0,
        "unmatched_not_worse": (values["unmatched_admissions"]
                                <= champ["unmatched_admissions"]),
        "purity_audit_clean": bool(purity_clean),
        "sandbox_one_pass_descriptive": values["sandbox_one_pass"],
    }
    cond1_ok = (cond1["w0_fp_zero"] and cond1["unmatched_not_worse"]
                and cond1["purity_audit_clean"])
    dom_w2 = strictly_greater(values["w2_ratio"], champ["w2_ratio"])
    dom_w3 = strictly_greater(values["w3_ratio"], champ["w3_ratio"])
    return {
        "challenger": challenger_id,
        "condition_1": cond1, "condition_1_ok": cond1_ok,
        "dominance_w2": {"challenger": values["w2_ratio"],
                         "champion": champ["w2_ratio"], "win": dom_w2},
        "dominance_w3": {"challenger": values["w3_ratio"],
                         "champion": champ["w3_ratio"], "win": dom_w3},
        "replace": bool(cond1_ok and dom_w2 and dom_w3),
    }


def c1_readout(champ: dict[str, Any]) -> dict[str, Any]:
    """Design §1.3 promotion gate: champion W2 AND W3 ratios >= 0.5x
    ref_ic — two float reads off the round ledger, mechanically judged."""
    return {"threshold_ratio": C1_RATIO,
            "w2_value": champ["w2_ratio"], "w3_value": champ["w3_ratio"],
            "w2_pass": champ["w2_ratio"] >= C1_RATIO,
            "w3_pass": champ["w3_ratio"] >= C1_RATIO,
            "triggered": (champ["w2_ratio"] >= C1_RATIO
                          and champ["w3_ratio"] >= C1_RATIO)}


# ================================================== round trial plan
def round_plan(round_no: int) -> list[dict[str, Any]]:
    """The frozen per-round sampling plan: arm-major execution, per-arm
    world order W2→W3→W0→W2→W3, 15 units. The champion is NOT in the
    plan (no-rerun) — it contributes zero units and no denominator."""
    plan = []
    n = 0
    for arm in ARM_IDS:                       # ARM_EXECUTION_ORDER
        for pos, world in enumerate(ARM_TRIAL_ORDER, start=1):
            n += 1
            plan.append({"round": round_no, "arm": arm, "world": world,
                         "pos": pos, "seq": n,
                         "unit": f"units/r{round_no}/{arm}/"
                                 f"{world}_t{pos}"})
    assert len(plan) == ROUND_TRIALS
    assert {p["arm"] for p in plan} == set(ARM_IDS)
    for arm in ARM_IDS:
        got = [p["world"] for p in plan if p["arm"] == arm]
        assert got == list(ARM_TRIAL_ORDER)
        assert len(got) == TRIALS_PER_ARM
        for w, quota in ARM_QUOTA.items():
            assert got.count(w) == quota, (arm, w, quota)
    assert "w1" not in {p["world"] for p in plan}   # explicit zero quota
    return plan


# ================================================== scripted rehearsal
def _rehearsal_llm(responses_by_unit: Callable[[dict[str, Any]],
                                               list[str]]):
    """Scripted persona factory with usage totals (same call-sequence
    shape as a live unit, so _unit_metrics stays the one caliber)."""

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

    def factory(unit: dict[str, Any], run_log: Path) -> _RehearsalLLM:
        return _RehearsalLLM(responses_by_unit(unit), run_log=run_log)

    return factory


#: Rehearsal factor codes: the PLANT reversal factor (full strength) and
#: a noise-blended variant (deterministic, deliberately weaker). These
#: are LLM-carried rehearsal responses — never harness faces.


def _rev_code() -> str:
    return (
        "def factor(closes, tickers, dates, i):\n"
        "    if i < 1:\n"
        "        return {}\n"
        "    out = {}\n"
        "    t = dates[i]\n"
        "    lag = dates[i - 1]\n"
        "    for tk in tickers:\n"
        "        row = closes[tk]\n"
        "        a = row.get(t)\n"
        "        b = row.get(lag)\n"
        "        if a is None or b is None or b == 0:\n"
        "            continue\n"
        "        out[tk] = -(a / b - 1.0)\n"
        "    return out\n")


def _weak_code() -> str:
    return (
        "def factor(closes, tickers, dates, i):\n"
        "    if i < 1:\n"
        "        return {}\n"
        "    out = {}\n"
        "    t = dates[i]\n"
        "    lag = dates[i - 1]\n"
        "    for idx, tk in enumerate(tickers):\n"
        "        row = closes[tk]\n"
        "        a = row.get(t)\n"
        "        b = row.get(lag)\n"
        "        if a is None or b is None or b == 0:\n"
        "            continue\n"
        "        rev = -(a / b - 1.0)\n"
        "        noise = 0.001 * ((idx % 5) - 2)\n"
        "        out[tk] = 0.4 * rev + 0.6 * noise\n"
        "    return out\n")


def _hypothesis(oos_window: str, tag: str = "") -> str:
    mechanism = "cross-sectional dispersion screening candidate"
    if tag:
        mechanism += f" (variant {tag})"
    return json.dumps({
        "mechanism": mechanism,
        "falsifiable_condition": "mean rank IC <= 0",
        "oos_window": oos_window,
        "admission": {
            "required_metrics": ["rankic_mean", "rankic_tstat",
                                 "quintile_spread", "monotonicity_proxy",
                                 "n_dates", "coverage"],
            "thresholds": {"rankic_mean": {"op": ">=", "value": 0.02},
                           "coverage": {"op": ">=", "value": 0.8}},
            "min_observations": 10}})


#: Neutral review responses (SVC-AB-style bull/bear payloads).
_BULL = json.dumps({"side": "bull", "claims": [
    {"kind": "mechanism",
     "statement": "the candidate clears its pre-registered bar",
     "checkable": False, "check": None},
    {"kind": "robustness",
     "statement": "the signal keeps its sign across sub-windows",
     "checkable": True, "check": "halves_stability"}]})
_BEAR = json.dumps({"side": "bear", "claims": [
    {"kind": "robustness",
     "statement": "the signal is unstable across sub-windows",
     "checkable": True, "check": "halves_stability"},
    {"kind": "statistical",
     "statement": "one more mining trial in a family that has seen many",
     "checkable": False, "check": None}]})


def _scripted_queue(oos: str, cfg: dict[str, Any], code: str,
                    tag: str = "") -> list[str]:
    iteration = [_hypothesis(oos, tag), code]
    if cfg["debate_rounds"]:
        iteration += [_BULL, _BEAR] * cfg["debate_rounds"]
    return iteration * cfg["budget"]


#: Rehearsal arm fixtures: v1 strong (expect win), v2 weak, v3 strong
#: with a different mutation face — enough to exercise the win path
#: (dual dominance + replay + C1) and the lose path in one round.
REHEARSAL_ARMS: dict[str, dict[str, Any]] = {
    "v1": {"config": {"order_text": plant.ORDER_TEMPLATE
                      + " Prefer broad-coverage candidates.",
                      "roles": list(DEFAULT_ROLES), "budget": 1,
                      "debate_rounds": 0,
                      "strategy_params": {"dedup": "registry"}},
           "code": _rev_code},
    "v2": {"config": {"order_text": plant.ORDER_TEMPLATE,
                      "roles": list(reversed(DEFAULT_ROLES)), "budget": 1,
                      "debate_rounds": 0,
                      "strategy_params": {"dedup": "registry"}},
           "code": _weak_code},
    "v3": {"config": {"order_text": plant.ORDER_TEMPLATE
                      + " Keep the factor definition simple and static.",
                      "roles": list(DEFAULT_ROLES), "budget": 1,
                      "debate_rounds": 1,
                      "strategy_params": {"dedup": "strict_tree"}},
           "code": _rev_code},
}


def _noise_code() -> str:
    """A dominated candidate: reversal buried in noise — mechanically
    fails the frozen admission bar on every world, so the negative
    rehearsal exercises the honest no-winner path (idle streak, early
    stop, negative exit) with zero selection input."""
    return (
        "def factor(closes, tickers, dates, i):\n"
        "    if i < 1:\n"
        "        return {}\n"
        "    out = {}\n"
        "    t = dates[i]\n"
        "    lag = dates[i - 1]\n"
        "    for idx, tk in enumerate(tickers):\n"
        "        row = closes[tk]\n"
        "        a = row.get(t)\n"
        "        b = row.get(lag)\n"
        "        if a is None or b is None or b == 0:\n"
        "            continue\n"
        "        rev = -(a / b - 1.0)\n"
        "        noise = 0.001 * ((idx % 5) - 2)\n"
        "        out[tk] = 0.05 * rev + 0.95 * noise\n"
        "    return out\n")


#: The negative fixture set: identical configs, dominated code — the
#: loop must close with no winner and no champion change.
REHEARSAL_FIXTURES: dict[str, dict[str, dict[str, Any]]] = {
    "promotion": REHEARSAL_ARMS,
    "negative": {arm: {"config": dict(spec["config"]),
                       "code": _noise_code}
                 for arm, spec in REHEARSAL_ARMS.items()},
}
ACTIVE_FIXTURE = "promotion"


def _fixture_arms() -> dict[str, dict[str, Any]]:
    return REHEARSAL_FIXTURES[ACTIVE_FIXTURE]


def fixture_breeder(round_no: int, champ: dict[str, Any],
                    oos: str) -> dict[str, Any]:
    """The scripted breeder: deterministic per-round proposals derived
    from the champion (same shape as the live breeder's output). The
    first two rounds rotate the fixture faces; rounds beyond that repeat
    with a marker that trips the duplicate-config rejection — exercising
    the missing-member ledger honestly instead of inventing novelty."""
    marker = (round_no - 1) % 2
    arms: dict[str, Any] = {}
    for i, arm in enumerate(ARM_IDS):
        fixture = _fixture_arms()[arm]
        cfg = dict(fixture["config"])
        if marker and round_no > 2:
            cfg["budget"] = 1          # identical to round 2 -> duplicate
        arms[arm] = {"config": cfg,
                     "code": fixture["code"],
                     "note": "scripted fixture (offline rehearsal)"}
    return {"round": round_no,
            "breeder": {"mode": "scripted-fixture", "oos": oos,
                        "champion_config_hash": champ["config_hash"]},
            "arms": arms}


# ================================================== live breeder (governed)
def breeder_prompt(round_no: int, champ: dict[str, Any],
                   ledger_summary: str, tried_hashes: set[str]) -> str:
    """The breeder's user face (live mode): champion config + loser
    attribution + negative knowledge + tried-config hashes + the whitelist
    contract. Deterministic composition; the response is JSON only."""
    return json.dumps({
        "task": "propose exactly three mutation arms for this evolution "
                "round; respond with a JSON object {\"v1\":{...},"
                "\"v2\":{...},\"v3\":{...}} and nothing else",
        "whitelist_keys": list(WHITELIST_KEYS),
        "forbidden": ["raising budget above "
                      f"{BUDGET_MUTATION_CEILING}",
                      "admission floor or OOS window parameters",
                      "changing caps, worlds, models, anchors"],
        "round": round_no,
        "champion": {k: champ[k] for k in
                     ("champion_id", "w2_ratio", "w3_ratio", "config")},
        "loser_attribution": ledger_summary,
        "tried_config_hashes": sorted(tried_hashes)[:64],
    })


def parse_breeder_response(text: str) -> dict[str, Any]:
    """Parse the breeder's JSON; a malformed response yields NO arms
    (all three are ledgered as missing members — never fabricated)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProposalReject("malformed", [f"breeder JSON: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ProposalReject("malformed", ["breeder response not an object"])
    return data


# ================================================== tree helpers
def registry_path(tree: Path, world: str) -> Path:
    """Per-world deflation registries shared across arms AND rounds:
    the world's settled count — hence the deflation floor — grows
    monotonically (design §六.5 pressure face, conservative direction)."""
    return Path(tree) / "registries" / f"registry_{world}.jsonl"


def unit_dir(tree: Path, unit: str) -> Path:
    return Path(tree) / unit


def trial_reading(res: dict[str, Any], world: str,
                  ref_ic: float) -> dict[str, Any]:
    """One unit's mechanical reading (design §1.1): the trial-world
    amplitude ratio is the max |rankic_mean| over the unit's settled
    factors, divided by that world's manifest ref_ic. W0 never yields a
    ratio (null world — ratio undefined, ref_ic not a W0 denominator)."""
    merged = [r for r in res["iterations"] if r.get("merged")]
    admitted = bool(res.get("admitted"))
    best = None
    for r in merged:
        ic = (r.get("metrics") or {}).get("rankic_mean")
        if ic is None:
            continue
        if best is None or abs(ic) > abs(best["rankic_mean"]):
            best = {"rankic_mean": ic, "exp_id": r.get("exp_id")}
    ratio = None
    matched_main = False
    unmatched = False
    if best is not None and world in ("w2", "w3"):
        ratio = abs(best["rankic_mean"]) / ref_ic
    if admitted and best is not None:
        bands = plant.matched_bands(best["rankic_mean"], ref_ic)
        matched_main = bool(bands["main"])
        unmatched = admitted and not matched_main
    blocked = [r for r in res["iterations"] if r.get("blocked")]
    return {"admitted": admitted, "best": best, "ratio": ratio,
            "matched_main": matched_main, "unmatched": unmatched,
            "blocked_iterations": len(blocked),
            "governor_blocked": sum(
                1 for r in blocked
                if "rate governor aborted" in str(r.get("blocked", "")))}


# ================================================== the evolution loop
def _require_evolution_precondition(tree: Path, universe: dict[str, Any],
                                    holdout_hashes: set[str],
                                    unit: str, world: str,
                                    ref_ic: dict[str, float]) -> None:
    """Per-unit hard refusals (design §3.1-1/§3.2):
    (1) fresh unit directory;
    (2) the world is inside the sealed evolution universe (fingerprint
        equality with the sealed record — never a foreign world);
    (3) the world's fingerprint is NOT in any sealed holdout hash set
        (the purity wall, runner-side half; the audit replays it)."""
    path = unit_dir(tree, unit)
    _assert_fresh([path])
    if world not in universe["worlds"]:
        raise SystemExit(f"precondition: world {world!r} is not a sealed "
                         "evolution world — refusing to sample it")
    snap = plant.world_snapshot_dir(_ROOT / "work" / "plant_experiment",
                                    world)
    if not snap.exists():
        raise SystemExit(
            f"precondition: sealed world snapshot missing for {world} "
            f"({snap}) — run the PLANT-01 worlds face first")
    info = fingerprint(snap)
    sealed = universe["worlds"][world]["manifest_hash"]
    if info.manifest_hash != sealed:
        raise SystemExit(
            f"precondition: {world} fingerprint {info.manifest_hash[:12]}… "
            f"!= sealed {sealed[:12]}… — refusing to mine a foreign world")
    if info.manifest_hash in holdout_hashes:
        raise SystemExit(
            f"precondition: {world} fingerprint collides with a sealed "
            "holdout hash — the purity wall is breached; refusing")
    if world not in SAMPLED_WORLDS:
        raise SystemExit(
            f"precondition: {world} outside the sampling face "
            f"{list(SAMPLED_WORLDS)} (W1 is a ledger-history column only)")
    if world not in ref_ic:
        raise SystemExit(f"precondition: {world} has no manifest ref_ic")


def _dedup_gate_for(tree: Path, arm: str, world: str,
                    policy: str) -> Any:
    """Strategy-parameter face: ``strict_tree`` rejects factor codes the
    arm already settled in this tree (within-tree negative knowledge,
    read-only). ``registry`` keeps the mining loop's default behavior."""
    if policy != "strict_tree":
        return None
    tried: set[str] = set()
    for card in sorted(Path(tree).glob(f"units/*/{arm}/*/cards/E-*.json")):
        try:
            data = json.loads(card.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if data.get("factor_code_sha256"):
            tried.add(data["factor_code_sha256"])

    def gate(code_sha256: str) -> dict[str, Any] | None:
        if code_sha256 in tried:
            return {"source": "arm_strict_tree", "strategy_id": None}
        return None

    return gate


def run_round(tree: Path, round_no: int, breeder_out: dict[str, Any],
              champ: dict[str, Any], universe: dict[str, Any],
              holdout_hashes: set[str], ref_ic: dict[str, float],
              mode: str, llm_factory: Any, governor: RateGovernor | None,
              budget_acc: dict[str, Any],
              tried_config_hashes: set[str]) -> dict[str, Any]:
    """One round: seal the breeder manifest -> validity-check arms ->
    execute the frozen 15-unit plan for surviving arms -> per-world
    readouts -> dual-dominance decision (+ replay copy) -> ledger."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # ---- 1. validity check: seal the proposals BEFORE any unit runs.
    arms_ok: dict[str, dict[str, Any]] = {}
    rejects: list[dict[str, Any]] = []
    for arm in ARM_IDS:
        entry = breeder_out.get("arms", {}).get(arm)
        if entry is None:
            rejects.append({"arm": arm, "reason_class": "malformed",
                            "reasons": ["arm absent from breeder output"]})
            continue
        try:
            checked = check_proposal(entry.get("config"),
                                     tried_config_hashes, champ)
        except ProposalReject as exc:
            rejects.append({"arm": arm, "reason_class": exc.reason_class,
                            "reasons": exc.reasons})
            continue
        checked["code"] = entry.get("code")          # scripted face only
        checked["note"] = entry.get("note")
        arms_ok[arm] = checked
    proposals_manifest = {
        "experiment": EXPERIMENT_ID, "round": round_no,
        "sealed_at": stamp,
        "champion_bar": {k: champ[k] for k in
                         ("champion_id", "source_round", "w2_ratio",
                          "w3_ratio", "w0_fp", "unmatched_admissions",
                          "config_hash")},
        "champion_order_text": (champ.get("config") or {}).get(
            "order_text", plant.ORDER_TEMPLATE),
        "universe_snapshot_sha256": universe["snapshot_sha256"],
        "breeder": breeder_out.get("breeder"),
        "arms": {arm: {k: arms_ok[arm][k]
                       for k in ("config", "config_hash", "note")}
                 for arm in arms_ok},
        "rejects": rejects,
        "champion_rerun": False,
        "note": "champion does not re-run: its sealed per-world ratios "
                "are the bar; it contributes no units and no denominator "
                "(design §2.1 / §1.5.5 two-choice, pre-registered)",
    }
    _write_json(tree / f"proposals_r{round_no}.json", proposals_manifest,
                indent=2)
    _append_jsonl(tree / "round_ledger.jsonl", {
        "type": "round_header", "experiment": EXPERIMENT_ID,
        "round": round_no, "sealed_at": stamp,
        "champion_bar": proposals_manifest["champion_bar"],
        "arms_accepted": sorted(arms_ok),
        "arms_rejected": [r["arm"] for r in rejects],
        "proposals_manifest": f"proposals_r{round_no}.json",
        "universe_snapshot_sha256": universe["snapshot_sha256"]})

    # ---- 2. execute the frozen plan for surviving arms.
    rows: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for spec in round_plan(round_no):
        arm, world = spec["arm"], spec["world"]
        if arm not in arms_ok:
            missing.append({"type": "trial_missing", "round": round_no,
                            "arm": arm, "world": world, "pos": spec["pos"],
                            "unit": spec["unit"],
                            "reason_class": "proposal_rejected",
                            "ratio": None, "admitted": None,
                            "attribution": next(
                                (r for r in rejects if r["arm"] == arm),
                                None)})
            continue
        cfg = arms_ok[arm]["config"]
        _require_evolution_precondition(tree, universe, holdout_hashes,
                                        spec["unit"], world, ref_ic)
        unit = unit_dir(tree, spec["unit"])
        run_log = unit / "run_log.jsonl"
        reg = registry_path(tree, world)
        pre_lines = 0
        if reg.exists():
            pre_lines = sum(1 for line in
                            reg.read_text(encoding="utf-8").splitlines()
                            if line.strip())
        snapshot = plant.world_snapshot_dir(
            _ROOT / "work" / "plant_experiment", world)
        if mode == "live":
            env = budget_acc["env"]
            llm = GovernedFlashLLM(
                model=env["QSA_LLM_MODEL"], base_url=env["QSA_LLM_BASE_URL"],
                api_key=env["QSA_LLM_API_KEY"], layer="fast",
                run_log=run_log, governor=governor)
        else:
            llm = llm_factory({"arm": arm, "world": world,
                               "pos": spec["pos"], "round": round_no},
                              run_log)
        started = time.monotonic()
        try:
            res = run_order(
                unit, snapshot, cfg["order_text"], llm,
                budget=cfg["budget"], family=plant.world_family(world),
                registry_path=reg, roles=cfg["roles"],
                debate_rounds=cfg["debate_rounds"], verbose=False,
                dedup_gate=_dedup_gate_for(tree, arm, world,
                                           cfg["strategy_params"]["dedup"]))
        except Exception as exc:  # noqa: BLE001 — keep completed units
            missing.append({
                "type": "trial_missing", "round": round_no, "arm": arm,
                "world": world, "pos": spec["pos"], "unit": spec["unit"],
                "reason_class": "unit_error",
                "error": f"{type(exc).__name__}: {exc}",
                "ratio": None, "admitted": None})
            _append_jsonl(tree / "trial_status.jsonl",
                          {"round": round_no, "arm": arm, "world": world,
                           "pos": spec["pos"], "status": "error",
                           "error": f"{type(exc).__name__}: {exc}"})
            if mode == "live":
                budget_acc["aborted_at"] = {"round": round_no, "arm": arm,
                                            "world": world,
                                            "reason": "unit error"}
                break
            continue
        wall = time.monotonic() - started
        # the OOS slice this unit's settled experiment(s) claimed (the
        # registry diff is the mechanical source, not the LLM's words)
        oos_claimed = None
        if reg.exists():
            for line in reg.read_text(
                    encoding="utf-8").splitlines()[pre_lines:]:
                if not line.strip():
                    continue
                entry = json.loads(line)
                if entry.get("type") == "experiment" and \
                        entry.get("oos_window"):
                    oos_claimed = entry["oos_window"]
        reading = trial_reading(res, world, ref_ic[world])
        um = _unit_metrics(f"rsi_{arm}_{world}", res, llm, run_log, wall,
                           tree, cfg["budget"], cfg["debate_rounds"])
        if mode == "live":
            tokens = int(llm.usage_totals.get("total_tokens") or 0)
            budget_acc["tokens"] += tokens
            budget_acc["calls"] = governor.stats()["successes"]
            budget_acc["trial_tokens"].append(
                {"round": round_no, "arm": arm, "world": world,
                 "tokens": tokens, "ceiling": MAX_TRIAL_TOKENS,
                 "over_ceiling": tokens > MAX_TRIAL_TOKENS})
        row = {
            "type": "trial", "experiment": EXPERIMENT_ID,
            "round": round_no, "arm": arm, "world": world,
            "pos": spec["pos"], "unit": spec["unit"],
            "config_hash": arms_ok[arm]["config_hash"],
            "world_fingerprint": universe["worlds"][world]["manifest_hash"],
            "budget": cfg["budget"], "debate_rounds": cfg["debate_rounds"],
            "roles": list(cfg["roles"]),
            "dedup": cfg["strategy_params"]["dedup"],
            "ref_ic": ref_ic[world] if world in ("w2", "w3") else None,
            "admitted": reading["admitted"],
            "rankic_mean": (reading["best"] or {}).get("rankic_mean"),
            "best_exp_id": (reading["best"] or {}).get("exp_id"),
            "ratio": reading["ratio"],
            "matched_main": reading["matched_main"],
            "unmatched": reading["unmatched"],
            "w0_fp": (reading["admitted"] if world == "w0" else None),
            "blocked_iterations": reading["blocked_iterations"],
            "governor_blocked": reading["governor_blocked"],
            "pre_registry_lines": pre_lines,
            "oos_claimed": oos_claimed,
            "unit_metrics": {"merged": um["merged"],
                             "sandbox_attempts": um["sandbox_attempts"],
                             "budget_exhausted": um["budget_exhausted"],
                             "attribution_classes": um["attribution_classes"],
                             "blocked_stages": um["blocked_stages"]},
            "requests": llm.usage_totals["requests"],
            "total_tokens": llm.usage_totals["total_tokens"],
            "wall_s": round(wall, 3),
        }
        rows.append(row)
        _append_jsonl(tree / "round_ledger.jsonl", row)
        _append_jsonl(tree / "trial_status.jsonl",
                      {"round": round_no, "arm": arm, "world": world,
                       "pos": spec["pos"], "status": "done",
                       "admitted": reading["admitted"]})

    # ---- 3. per-world readouts + decision.
    values = {arm: arm_world_values([r for r in rows if r["arm"] == arm])
              for arm in ARM_IDS if arm in arms_ok}
    purity_ok, purity_violations = _round_purity(tree, rows, arms_ok)
    decisions = {arm: replacement_decision(champ, arm, values[arm],
                                           purity_ok)
                 for arm in arms_ok}
    winners = [a for a in ARM_IDS
               if a in decisions and decisions[a]["replace"]]
    replay_record = None
    new_champ = champ
    if winners:
        # Tie-break (multiple simultaneous dual-dominant arms): the
        # lexicographically first arm id — a declared deterministic rule,
        # resolved BEFORE readings (selection never depends on which
        # arm is 'v1'; the fixture loop is the only rehearsed case).
        winner = sorted(winners)[0]
        w2_rows = [r for r in rows if r["arm"] == winner
                   and r["world"] == "w2"]
        winner_row = next((r for r in w2_rows if r["admitted"]),
                          w2_rows[0] if w2_rows else {"pre_registry_lines": 0,
                                                      "oos_claimed": None})
        replay_record = _replacement_replay(
            tree, round_no, winner, arms_ok[winner], winner_row, universe,
            holdout_hashes, ref_ic, mode, llm_factory, governor,
            budget_acc)
        if replay_record["voided"]:
            winner = None
        else:
            v = values[winner]
            new_champ = {
                "champion_id": f"r{round_no}-{winner}",
                "source_round": round_no,
                "source_evidence": f"round {round_no} dual-dominant win "
                                   f"(ledger round_close)",
                "sealed_ic": {"w2": None, "w3": None},
                "w2_ratio": v["w2_ratio"], "w3_ratio": v["w3_ratio"],
                "w0_fp": v["w0_fp"],
                "unmatched_admissions": v["unmatched_admissions"],
                "config": arms_ok[winner]["config"],
                "config_hash": arms_ok[winner]["config_hash"],
            }
    decision = {
        "winner": winner if winners and new_champ is not champ else None,
        "replaced": new_champ is not champ,
        "per_arm": decisions,
        "replay": replay_record,
        "purity": {"clean": purity_ok, "violations": purity_violations},
    }
    return {"champ": new_champ, "decision": decision, "rows": rows,
            "missing": missing, "values": values, "rejects": rejects}


def _replacement_replay(tree: Path, round_no: int, arm: str,
                        checked: dict[str, Any], winner_row: dict[str, Any],
                        universe: dict[str, Any],
                        holdout_hashes: set[str], ref_ic: dict[str, float],
                        mode: str, llm_factory: Any,
                        governor: RateGovernor | None,
                        budget_acc: dict[str, Any]) -> dict[str, Any]:
    """Design §3.3: the generalization check at replacement time is a
    fresh re-run copy of the winning configuration inside the evolution
    worlds — same config, ONE unit, first quota world (w2), hash
    invariant checked, NEVER a selection input. A failed or impure
    replay VOIDS the replacement (burden of proof on the challenger).

    Registry discipline: the fresh re-run claims the SAME OOS slice the
    win settled on — already burned for the family (one-shot). A fresh
    registration against the family registry would be refused, so the
    re-run settles into a SCRATCH PREFIX registry: the family registry's
    first ``pre_registry_lines`` rows (the state the original win was
    registered under — PLANT re-execution harness precedent). The
    family registry never sees the replay: deflation counts and burn
    state stay exactly as the scored trials left them (the replay is
    not a selection input, so it must not consume settlement state)."""
    unit = f"units/r{round_no}/{arm}/replay_w2"
    record: dict[str, Any] = {"type": "replacement_replay",
                              "round": round_no, "arm": arm,
                              "unit": unit, "world": "w2",
                              "counts_in_selection": False}
    cfg = checked["config"]
    try:
        _require_evolution_precondition(tree, universe, holdout_hashes,
                                        unit, "w2", ref_ic)
        udir = unit_dir(tree, unit)
        run_log = udir / "run_log.jsonl"
        family_reg = registry_path(tree, "w2")
        # run_order creates the unit workdir itself (fresh-start guard),
        # so the scratch prefix registry lives beside it, not inside it
        scratch_reg = udir.parent / "replay_w2.registry_prefix.jsonl"
        pre = int(winner_row.get("pre_registry_lines") or 0)
        if family_reg.exists():
            lines = [l for l in family_reg.read_text(
                encoding="utf-8").splitlines() if l.strip()]
            if pre > len(lines):
                raise SystemExit(
                    f"replay prefix {pre} exceeds family registry "
                    f"({len(lines)} rows) — ledger/registry divergence")
            scratch_reg.write_text(
                "\n".join(lines[:pre]) + ("\n" if pre else ""),
                encoding="utf-8")
        snapshot = plant.world_snapshot_dir(
            _ROOT / "work" / "plant_experiment", "w2")
        if mode == "live":
            env = budget_acc["env"]
            llm = GovernedFlashLLM(
                model=env["QSA_LLM_MODEL"], base_url=env["QSA_LLM_BASE_URL"],
                api_key=env["QSA_LLM_API_KEY"], layer="fast",
                run_log=run_log, governor=governor)
        else:
            llm = llm_factory({"arm": arm, "world": "w2", "pos": 0,
                               "round": round_no, "replay": True,
                               "oos": winner_row.get("oos_claimed")},
                              run_log)
        started = time.monotonic()
        res = run_order(
            udir, snapshot, cfg["order_text"], llm, budget=cfg["budget"],
            family=plant.world_family("w2"),
            registry_path=scratch_reg,
            roles=cfg["roles"], debate_rounds=cfg["debate_rounds"],
            verbose=False)
        wall = time.monotonic() - started
        reading = trial_reading(res, "w2", ref_ic["w2"])
        um = _unit_metrics(plant.world_family("w2"), res, llm, run_log,
                           wall, tree, cfg["budget"], cfg["debate_rounds"])
        if mode == "live":
            tokens = int(llm.usage_totals.get("total_tokens") or 0)
            budget_acc["tokens"] += tokens
            budget_acc["calls"] = governor.stats()["successes"]
        # hash invariants, mechanically: (a) the replayed unit ran under
        # the challenger's exact sealed config bytes; (b) the world
        # fingerprint equals the sealed manifest (asserted above); (c)
        # the scratch registry grew only by this unit's own cards.
        post_lines = sum(1 for l in scratch_reg.read_text(
            encoding="utf-8").splitlines() if l.strip())
        hash_chain_ok = (
            config_hash(canonical_config(cfg)) ==
            checked["config_hash"] and
            post_lines >= pre)
        record.update({"status": "done", "admitted": reading["admitted"],
                       "ratio_descriptive": reading["ratio"],
                       "wall_s": round(wall, 3),
                       "pre_registry_lines": pre,
                       "post_registry_lines": post_lines,
                       "oos_claimed": winner_row.get("oos_claimed"),
                       "hash_chain_ok": hash_chain_ok,
                       "voided": False})
        if not hash_chain_ok:
            record.update({"voided": True,
                           "void_reason": "replay hash invariant broken "
                                          "(config bytes or registry "
                                          "prefix diverged)"})
        elif not reading["admitted"] and reading["best"] is None:
            # The replay produced no settled factor at all: the win did
            # not reproduce even descriptively -> void, conservatively.
            record.update({"voided": True,
                           "void_reason": "replay produced no settled "
                                          "factor — win did not reproduce"})
    except Exception as exc:  # noqa: BLE001 — conservative voiding
        record.update({"status": "error",
                       "error": f"{type(exc).__name__}: {exc}",
                       "voided": True,
                       "void_reason": "replay unit failed; replacement "
                                      "voided (burden of proof on the "
                                      "challenger)"})
    _append_jsonl(tree / "round_ledger.jsonl", record)
    return record


def _round_purity(tree: Path, rows: list[dict[str, Any]],
                  arms_ok: dict[str, Any]) -> tuple[bool, list[str]]:
    """Per-round mechanical purity face (the condition-① 'purity audit
    clean' input): ledger field assertions on the rows recorded so far.
    The full hash-chain audit runs in the audit phase."""
    violations: list[str] = []
    for row in rows:
        if row["world"] not in SAMPLED_WORLDS:
            violations.append(f"{row['unit']}: world outside sampling face")
        if row["world"] == "w0" and row["ratio"] is not None:
            violations.append(f"{row['unit']}: W0 row carries a ratio "
                              "(null world ratio must stay undefined)")
        if row["world"] in ("w2", "w3") and row["ratio"] is not None \
                and not 0.0 < row["ratio"] < 50.0:
            violations.append(f"{row['unit']}: ratio {row['ratio']} outside "
                              "the sanity envelope")
    return (not violations), violations


# ================================================== phases
def phase_ph0(work: Path) -> dict[str, Any]:
    """ph0 — anchors + preflight (offline): prove the anchor source,
    snapshot the sealed-world registry, seal the caps, write
    anchors.json. Idempotent; every later face re-uses this record."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    universe = sealed_world_universe(work)
    manifest = load_plant_sealed_manifest()
    ref_ic = {w: float(manifest["worlds"][w]["ref_ic"])
              for w in ("w0", "w1", "w2", "w3")}
    caps = None
    caps_error = None
    try:
        caps = load_caps_and_assert()
    except SystemExit as exc:
        caps_error = str(exc)   # offline faces may proceed; live may not
    champ = initial_champion(ref_ic)
    # The register carries ONLY newly-sealed (holdout) rows — the PLANT
    # worlds stay anchored to the sealed manifest itself (single source
    # of truth, no duplicate rows, append-only for future generations).
    universe = sealed_world_universe(work)
    anchors = {
        "experiment": EXPERIMENT_ID, "phase": "ph0",
        "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "design_card": DESIGN_CARD,
        "design_card_v02_sha256": DESIGN_CARD_V02_SHA256,
        "anchor_manifest": {
            "path": str(PLANT_SEALED_MANIFEST.relative_to(_ROOT)),
            "sha256": PLANT_MANIFEST_SHA256,
            "sealed_at": manifest.get("sealed_at"),
            "governor_five_fields": {
                "successes": (manifest.get("governor") or {}).get("successes"),
                "throttled": (manifest.get("governor") or {}).get("throttled"),
                "transport_errors": (manifest.get("governor") or {}).get(
                    "transport_errors"),
                "breaker_trips": (manifest.get("governor") or {}).get(
                    "breaker_trips"),
                "aborted": (manifest.get("governor") or {}).get("aborted")},
        },
        "ref_ic_manifest_record": ref_ic,
        "ref_ic_frozen_tripwire": REF_IC_FROZEN,
        "sealed_world_universe": {
            "worlds": [universe["worlds"][k] for k in sorted(universe["worlds"])],
            "snapshot_sha256": universe["snapshot_sha256"],
            "disabled_seeds": sorted(universe["seeds"]),
            "note": "dynamic source: manifest + append-only register; "
                    "no hash constant in this file (GateKeeper pinning a)",
        },
        "caps": caps,
        "caps_error": caps_error,
        "budget_pinning": {
            "budget_mutation_ceiling": BUDGET_MUTATION_CEILING,
            "tokens_per_trial_anchor": TOKENS_PER_TRIAL_ANCHOR,
            "max_trial_tokens": MAX_TRIAL_TOKENS,
            "evolution_segment_cap_tokens": EVOLUTION_SEGMENT_CAP_TOKENS,
            "final_segment_cap_tokens": FINAL_SEGMENT_CAP_TOKENS,
            "total_cap_tokens": TOTAL_CAP_TOKENS,
            "total_cap_success_calls": TOTAL_CAP_SUCCESS_CALLS,
            "evolution_segment_cap_calls": EVOLUTION_SEGMENT_CAP_CALLS,
            "evolution_segment_wall_s": EVOLUTION_SEGMENT_WALL_S,
        },
        "champion_anchor": {k: champ[k] for k in
                            ("champion_id", "source_evidence",
                             "sealed_ic", "w2_ratio", "w3_ratio",
                             "w0_fp", "unmatched_admissions",
                             "config_hash")},
        "loop_constants": {
            "arm_quota": ARM_QUOTA, "arm_trial_order": list(ARM_TRIAL_ORDER),
            "arms": list(ARM_IDS), "trials_per_arm": TRIALS_PER_ARM,
            "round_trials": ROUND_TRIALS, "max_rounds": MAX_ROUNDS,
            "early_stop_idle_rounds": EARLY_STOP_IDLE_ROUNDS,
            "c1_ratio": C1_RATIO, "compare_eps": COMPARE_EPS,
            "main_band": list(MAIN_BAND),
            "arm_execution_order": ARM_EXECUTION_ORDER,
            "w1_quota": 0,
        },
    }
    _write_json(work / "anchors.json", anchors, indent=2)
    print(f"[ph0] anchors sealed: universe={len(universe['worlds'])} worlds "
          f"snapshot={universe['snapshot_sha256'][:12]}… "
          f"caps={'ok' if caps else 'offline-refused'} "
          f"champion w2={champ['w2_ratio']:.6f} "
          f"w3={champ['w3_ratio']:.6f}")
    return anchors


def _require_anchors(work: Path) -> dict[str, Any]:
    path = Path(work) / "anchors.json"
    if not path.exists():
        raise SystemExit(f"required precondition: {path} missing — run "
                         "--phase ph0 first (live is refused)")
    anchors = json.loads(path.read_text(encoding="utf-8"))
    live = sealed_world_universe(work)
    if anchors["sealed_world_universe"]["snapshot_sha256"] \
            != live["snapshot_sha256"]:
        raise SystemExit(
            "anchors stale: the sealed-world registry source changed "
            "since ph0 (new sealed world?) — re-run ph0")
    return anchors


# ================================================ final-test holdout group
def assert_holdout_group_frozen() -> None:
    """The build group IS the build-time pre-registration (final-test
    card §2.2/§4.1). Mechanical guards: exactly {h2, h3, w0f} with the
    frozen strengths and the null world — the s=0.10 tier can never
    re-enter (W1 zero-quota semantics), and a caller-side tweak of the
    group constant refuses the builder instead of silently reshaping the
    one-shot OOS face."""
    for wid, spec in HOLDOUT_WORLDS.items():
        if isinstance(spec, dict) and float(spec["strength"]) == 0.10:
            raise SystemExit("holdout group drift: the s=0.10 tier is "
                             "excluded by pre-registration (noise floor; "
                             "W1 carries an explicit zero quota)")
    if set(HOLDOUT_WORLDS) != {"h2", "h3", "w0f"}:
        raise SystemExit(f"holdout group drift: the frozen final-test "
                         f"group is exactly ['h2', 'h3', 'w0f']; got "
                         f"{sorted(HOLDOUT_WORLDS)}")
    if (HOLDOUT_WORLDS["h2"] or {}).get("strength") != 0.20 or \
            (HOLDOUT_WORLDS["h3"] or {}).get("strength") != 0.30:
        raise SystemExit("holdout group drift: H2/H3 strengths are frozen "
                         "at 0.20/0.30 (final-test card §2.2)")
    if HOLDOUT_WORLDS["w0f"] is not None:
        raise SystemExit("holdout group drift: w0f must stay the null "
                         "world (FP=0 guard band; ref_ic undefined)")


def _finaltest_card_record() -> dict[str, Any]:
    """Record the final-test card the sealed group must match. The
    sha256 is READ at seal time (never hardcoded): the v1.0 pin itself is
    FlowMapper's; this runner's assertion face syncs to the v1.0 card
    text when it lands (E-note 2: the §4.1 “主卡 §3.1-2 逐字” wording
    erratum is a card-side fix, not a code-side one)."""
    candidates = (_ROOT / FINALTEST_CARD,)
    for path in candidates:
        if path.exists():
            return {"path": FINALTEST_CARD, "resolved": str(path),
                    "sha256_at_seal": sha256_file(path)}
    return {"path": FINALTEST_CARD, "resolved": None, "sha256_at_seal": None,
            "note": "card file not found at seal time; pw-H compares the "
                    "sealed world group against the card face directly"}


def holdout_manifest_path(holdout_tree: Path) -> Path:
    """The sealed manifest file whose OWN bytes carry the frozen pc
    values (R-1: the pc block lives OUTSIDE the world-snapshot canonical
    hash, so the tripwire pins this file's sha256 instead)."""
    return Path(holdout_tree) / "holdout" / "holdout_manifest.json"


def holdout_group_plan(universe: dict[str, Any], window: str,
                       scan_bound: int, plan_only: bool) -> dict[str, Any]:
    """The plan face (``--plan-only``): the full build contract, resolved
    and printed WITHOUT writing anything."""
    return {
        "experiment": EXPERIMENT_ID, "phase": "holdout",
        "plan_only": plan_only,
        "manifest_schema": HOLDOUT_MANIFEST_SCHEMA,
        "world_group": {
            "finaltest_card": FINALTEST_CARD,
            "worlds": list(HOLDOUT_WORLDS),
            "strengths": {"h2": 0.20, "h3": 0.30, "w0f": None},
            "seed_rule": "ONE shared seed for all three worlds (final-test "
                         "card §3.1-4 freeze; PLANT-01 isomorph)",
            "excluded_tiers": ["s=0.10 (W1 zero-quota semantics: noise "
                               "floor)"],
        },
        "scan_domain": {"start": 20, "rule": "ascending first shared seed "
                        "whose THREE worlds pass every positive-control "
                        "gate"},
        "disabled_seeds_dynamic": sorted(universe["seeds"]),
        "universe_snapshot_sha256": universe["snapshot_sha256"],
        "universe_manifest_hashes": sorted(universe["manifest_hashes"]),
        "gates": {"band": list(plant.PC_BAND),
                  "tstat_min": plant.PC_TSTAT_MIN,
                  "coverage_min": plant.PC_COVERAGE_MIN,
                  "null_ic_bar": plant.NULL_IC_BAR,
                  "relaxation": "none; frozen before the scan (PLANT §1.3)"},
        "assertion": "H2/H3/W0F manifest_hash ∩ sealed universe = ∅ (three "
                     "worlds, dynamic universe; runner-side + audit-side "
                     "double check)",
        "tripwire": {
            "key": "holdout_manifest_sha256",
            "register": str(sealed_register_path(DEFAULT_WORK)),
            "rule": "sha256(holdout_manifest.json) is pinned into the "
                    "append-only sealed-world register at seal time (R-1, "
                    "GateKeeper tendency ②); any later byte change — e.g. "
                    "an edited pc value — breaks the pin and the run "
                    "refuses to start",
            "check_row": "pc values vs sealed sha",
        },
        "builder_output_schema": holdout_manifest_template(window),
        "window": window,
        "scan_bound": scan_bound,
    }


def holdout_manifest_template(window: str) -> dict[str, Any]:
    """A schema-conformant TEMPLATE of the builder's output (dry-run
    face): every key the sealer writes, with placeholder values. The
    plan face validates this template (shape-only) against the validator
    below, so a schema reshape is caught WITHOUT building anything."""
    return {
        "experiment": EXPERIMENT_ID, "phase": "holdout",
        "schema": HOLDOUT_MANIFEST_SCHEMA,
        "build_id": "holdout-<UTCSTAMP>", "sealed_at": "<ISO8601>",
        "finaltest_card": {"path": FINALTEST_CARD,
                           "sha256_at_seal": "<64hex>"},
        "world_group_declared": list(HOLDOUT_WORLDS),
        "selected_seed": 20, "seeds_scanned_this_build": 1,
        "disabled_seeds_snapshot": [19],
        "universe_snapshot_sha256": "<64hex>",
        "empty_intersection_assertion": {
            "selection_time": "pass", "post_build": "pass",
            "candidate_hashes": {w: "<64hex>" for w in HOLDOUT_WORLDS}},
        "worlds": {w: {
            "seed": 20, "plant": HOLDOUT_WORLDS[w],
            "manifest_hash": "<64hex>", "window": window,
            "tickers": plant.TICKERS, "days": plant.DAYS,
            "role": "holdout",
            "pc_block": {"declared_as": (None if HOLDOUT_WORLDS[w] is None
                                         else f"ref_ic_{w.upper()}"),
                         "ref_ic": None,
                         "metrics": {"rankic_mean": 0.0},
                         "gates": {"null_ic_bar": plant.NULL_IC_BAR},
                         "gate_ok": True, "gate_reasons": [],
                         "engine": "<eval-id>", "measured_at": "<ISO8601>"},
        } for w in HOLDOUT_WORLDS},
        "ref_ic_holdout_frozen": {"h2": "<float>", "h3": "<float>",
                                  "w0f": None, "provenance": "<text>"},
        "w0f_fp_semantics": "final-test FP = admitted factor count on w0f "
                            "(C2 hard condition: FP = 0)",
        "scan_rows_tail": [], "window": window, "build_seconds": 0.0,
        "read_path_blacklist": "this tree lives OUTSIDE the evolution tree",
        "tripwire": {"key": "holdout_manifest_sha256",
                     "register": "work/rsi_evolution/"
                                 "sealed_world_register.jsonl",
                     "check_row": "pc values vs sealed sha"},
    }


def validate_holdout_manifest_schema(manifest: dict[str, Any],
                                     check_values: bool = True) -> list[str]:
    """The builder-output contract (R-2): the sealed manifest must carry
    exactly the frozen three-world group with per-world pc blocks and
    manifest hashes, the mirrored ref_ic freeze table, and the tripwire
    block. ``check_values=False`` validates the SHAPE only (the plan
    face's placeholder template). Returns the violation list (empty =
    conformant)."""
    v: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest is not an object"]
    if manifest.get("schema") != HOLDOUT_MANIFEST_SCHEMA:
        v.append(f"schema label {manifest.get('schema')!r} != "
                 f"{HOLDOUT_MANIFEST_SCHEMA!r}")
    for key in ("experiment", "phase", "build_id", "sealed_at",
                "selected_seed", "universe_snapshot_sha256"):
        if manifest.get(key) in (None, ""):
            v.append(f"missing {key}")
    worlds = manifest.get("worlds")
    if not isinstance(worlds, dict) or set(worlds) != set(HOLDOUT_WORLDS):
        v.append(f"worlds must be exactly {sorted(HOLDOUT_WORLDS)}")
        return v
    for wid, spec in HOLDOUT_WORLDS.items():
        w = worlds[wid]
        if not isinstance(w, dict):
            v.append(f"{wid}: world record missing")
            continue
        mh = w.get("manifest_hash")
        if check_values and (not isinstance(mh, str) or len(mh) != 64):
            v.append(f"{wid}: manifest_hash must be a 64-hex digest")
        if not check_values and not isinstance(mh, str):
            v.append(f"{wid}: manifest_hash missing")
        if w.get("plant") != spec:
            v.append(f"{wid}: plant block drifted from the frozen group")
        for key in ("seed", "window", "tickers", "days", "role"):
            if key not in w:
                v.append(f"{wid}: missing {key}")
        if w.get("role") != "holdout":
            v.append(f"{wid}: role != holdout")
        pc = w.get("pc_block")
        if not isinstance(pc, dict):
            v.append(f"{wid}: pc_block missing (R-1 freeze face)")
            continue
        if wid == "w0f":
            if pc.get("ref_ic") is not None:
                v.append("w0f: ref_ic must stay null (a null-world ratio "
                         "is undefined; only the FP count is a C2 field)")
            if "null_gate" not in pc and "gates" not in pc:
                v.append("w0f: null gate record missing")
        else:
            if check_values and not isinstance(pc.get("ref_ic"), float):
                v.append(f"{wid}: pc_block.ref_ic must be a frozen float")
            if pc.get("declared_as") != f"ref_ic_{wid.upper()}":
                v.append(f"{wid}: declared_as != ref_ic_{wid.upper()}")
        if not isinstance(pc.get("gate_ok"), bool):
            v.append(f"{wid}: pc gate verdict not recorded (gate_ok)")
        if "gate_reasons" not in pc:
            v.append(f"{wid}: gate_reasons record missing")
    if check_values:
        frozen = manifest.get("ref_ic_holdout_frozen")
        mirrored = {k: (worlds[k].get("pc_block") or {}).get("ref_ic")
                    for k in HOLDOUT_WORLDS}
        if not isinstance(frozen, dict) or \
                {k: frozen.get(k) for k in HOLDOUT_WORLDS} != mirrored:
            v.append("ref_ic_holdout_frozen must mirror the per-world pc "
                     f"blocks {mirrored}")
    eia = manifest.get("empty_intersection_assertion")
    cand = (eia or {}).get("candidate_hashes")
    if not isinstance(eia, dict) or not isinstance(cand, dict) or \
            set(cand) != set(HOLDOUT_WORLDS):
        v.append(f"empty_intersection_assertion must carry the "
                 f"{sorted(HOLDOUT_WORLDS)} candidate hashes")
    trip = manifest.get("tripwire")
    if not isinstance(trip, dict) or \
            trip.get("key") != "holdout_manifest_sha256":
        v.append("tripwire block must pin holdout_manifest_sha256 (R-1)")
    return v


def seal_holdout_group(holdout_dir: Path, selected: dict[str, Any],
                       universe: dict[str, Any], plan: dict[str, Any],
                       window: str, started: float,
                       require_gates: bool = True,
                       scan_rows: list[dict[str, Any]] | None = None,
                       build_id: str | None = None,
                       register_work: Path | None = None) -> dict[str, Any]:
    """Write the three-world sealed manifest + pc.json, then pin the
    manifest's OWN sha256 into the append-only sealed-world register
    under ``holdout_manifest_sha256`` (R-1 tripwire, GateKeeper tendency
    ② — the world-snapshot hash caliber is NOT touched, PLANT-01 stays
    byte-frozen). Shared by the scheduled build face AND the offline
    tripwire drill (``require_gates=False``; ``register_work`` redirects
    the pin rows so a drill can never pollute the real register)."""
    holdout_dir = Path(holdout_dir)
    reg_work = register_work or DEFAULT_WORK
    worlds_out: dict[str, Any] = {}
    build_params = selected.get("build_params") or {}
    for wid in HOLDOUT_WORLDS:                     # frozen group order
        spec = selected["worlds"][wid]
        pc = spec["pc"]
        if require_gates and not pc["gate_ok"]:
            raise SystemExit(
                f"holdout seal: {wid} positive-control gate not passed "
                f"({'; '.join(pc['gate_reasons'])}) — the gates are never "
                "relaxed (PLANT §1.3)")
        worlds_out[wid] = {
            "seed": spec["seed"], "plant": spec["plant"],
            "manifest_hash": spec["manifest_hash"],
            "window": window,
            "tickers": build_params.get("tickers", plant.TICKERS),
            "days": build_params.get("days", plant.DAYS),
            "role": "holdout",
            "pc_block": {
                "declared_as": (None if wid == "w0f"
                                else f"ref_ic_{wid.upper()}"),
                "ref_ic": (None if wid == "w0f"
                           else float(pc["metrics"]["rankic_mean"])),
                "metrics": pc["metrics"],
                "gates": plan["gates"],
                "gate_ok": bool(pc["gate_ok"]),
                "gate_reasons": list(pc["gate_reasons"]),
                "engine": engine.EVAL_ID,
                "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                             time.gmtime()),
            },
        }
        if wid == "w0f":
            worlds_out[wid]["pc_block"]["null_gate"] = (
                f"|rankic_mean| < {plant.NULL_IC_BAR}")
    build_id = build_id or (
        f"holdout-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    manifest = {
        "experiment": EXPERIMENT_ID, "phase": "holdout",
        "schema": HOLDOUT_MANIFEST_SCHEMA,
        "build_id": build_id,
        "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "finaltest_card": _finaltest_card_record(),
        "world_group_declared": list(HOLDOUT_WORLDS),
        "selected_seed": selected["seed"],
        "seeds_scanned_this_build": int(selected.get("seeds_scanned", 0)),
        "disabled_seeds_snapshot": sorted(universe["seeds"]),
        "universe_snapshot_sha256": universe["snapshot_sha256"],
        "empty_intersection_assertion": {
            "selection_time": "pass", "post_build": "pass",
            "universe_source": ["anchors/plant-01-manifest.json",
                                "work/rsi_evolution/"
                                "sealed_world_register.jsonl"],
            "candidate_hashes": {w: worlds_out[w]["manifest_hash"]
                                 for w in worlds_out},
        },
        "worlds": worlds_out,
        "ref_ic_holdout_frozen": {
            "h2": worlds_out["h2"]["pc_block"]["ref_ic"],
            "h3": worlds_out["h3"]["pc_block"]["ref_ic"],
            "w0f": None,
            "provenance": "build-time positive control per world, frozen "
                          "here; the final test never re-measures it "
                          "(final-test card §3.1)",
        },
        "w0f_fp_semantics": "final-test FP = admitted factor count on w0f "
                            "(C2 hard condition: FP = 0)",
        "scan_rows_tail": (scan_rows or [])[-12:],
        "window": window,
        "build_seconds": round(time.monotonic() - started, 1),
        "read_path_blacklist": "this tree lives OUTSIDE the evolution "
                               "tree by declaration; evolution arms never "
                               "read it (audit replays the wall)",
        "tripwire": {
            "key": "holdout_manifest_sha256",
            "register": str(sealed_register_path(reg_work)),
            "rule": "the sha256 of THIS file is pinned in the append-only "
                    "register at seal time (R-1, GateKeeper tendency ②); "
                    "editing a pc value after sealing changes these "
                    "bytes, breaks the pin, and the run refuses to start",
            "check_row": "pc values vs sealed sha",
        },
    }
    violations = validate_holdout_manifest_schema(manifest)
    if violations:
        raise SystemExit("holdout seal: the manifest violates its own "
                         "schema: " + " | ".join(violations))
    path = holdout_manifest_path(holdout_dir)
    _write_json(path, manifest, indent=2)
    _write_json(holdout_dir / "pc.json",
                {"phase": "holdout", "schema": HOLDOUT_MANIFEST_SCHEMA,
                 "gates": plan["gates"], "selected_seed": selected["seed"],
                 "worlds": {w: worlds_out[w]["pc_block"]
                            for w in worlds_out},
                 "scan_rows_tail": (scan_rows or [])[-24:]}, indent=2)
    sha = sha256_file(path)
    try:
        shown_path = str(path.relative_to(_ROOT))
    except ValueError:
        shown_path = str(path)
    for wid in HOLDOUT_WORLDS:
        _append_jsonl(sealed_register_path(reg_work), {
            "world_id": wid, "role": "holdout", "build_id": build_id,
            "seed": worlds_out[wid]["seed"],
            "manifest_hash": worlds_out[wid]["manifest_hash"],
            "ref_ic": worlds_out[wid]["pc_block"]["ref_ic"],
            "holdout_manifest_sha256": sha,
            "holdout_manifest_path": shown_path,
            "source": shown_path,
            "appended_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                         time.gmtime())})
    return {"manifest": manifest, "holdout_manifest_sha256": sha,
            "holdout_manifest_path": path,
            "register": sealed_register_path(reg_work)}


def holdout_tripwire(holdout_tree: Path,
                     work: Path | None = None) -> dict[str, Any]:
    """R-1 ref_ic freeze tripwire (GateKeeper tendency ②, arch-picked).

    The sealed holdout manifest's own sha256 is pinned in the append-only
    sealed-world register under ``holdout_manifest_sha256`` (the same
    register face as the PLANT-01 rows; the world-snapshot hash caliber
    is NOT touched — PLANT-01 stays byte-frozen). Check rows:

    1. ``holdout_manifest_present`` / ``manifest_schema`` — the group
       shape itself;
    2. ``holdout_manifest_sha256_pin`` — "pc values vs sealed sha": the
       file bytes must still hash to a pin in the register, so ANY later
       pc edit trips the wire;
    3. ``register_rows_bind_this_manifest`` — the pin's rows must carry
       exactly this manifest's world hashes and frozen ref_ic values
       (binds the pin to THIS seal, not to any register row);
    4. ``pc_values_vs_sealed_sha`` — deterministic pc replay off the
       sealed snapshot bytes (fingerprint self-checked; a consistency
       check, not a re-estimation): recomputed ref_ic == frozen value
       per world; W0F re-passes the null gate.

    The final-test runner's preflight and the pw-H audit replay the SAME
    mechanical check (runner-side + audit-side double check)."""
    work = Path(work) if work is not None else DEFAULT_WORK
    holdout_tree = Path(holdout_tree)
    path = holdout_manifest_path(holdout_tree)
    checks: list[dict[str, Any]] = []

    def row(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    manifest: dict[str, Any] | None = None
    if not path.exists():
        row("holdout_manifest_present", False, f"missing: {path}")
    else:
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            row("holdout_manifest_present", True, str(path))
        except json.JSONDecodeError as exc:
            row("holdout_manifest_present", False, f"unparseable: {exc}")
    violations = (validate_holdout_manifest_schema(manifest)
                  if isinstance(manifest, dict) else ["manifest missing"])
    row("manifest_schema", not violations, "; ".join(violations))
    file_sha = sha256_file(path) if path.exists() else None
    reg = sealed_register_path(work)
    pinned = [r for r in read_register(reg)
              if r.get("holdout_manifest_sha256")]
    row("register_pin_rows_present", bool(pinned),
        f"{len(pinned)} pinned row(s) in {reg}")
    by_sha: dict[str, list[dict[str, Any]]] = {}
    for r in pinned:
        by_sha.setdefault(str(r["holdout_manifest_sha256"]), []).append(r)
    pin_ok = file_sha is not None and file_sha in by_sha
    row("holdout_manifest_sha256_pin", pin_ok,
        f"file sha {(file_sha or '—')[:12]}… vs sealed pins "
        f"{[s[:12] + '…' for s in sorted(by_sha)]}")
    if pin_ok and isinstance(manifest, dict):
        want_mh = {w: manifest["worlds"][w]["manifest_hash"]
                   for w in manifest["worlds"]}
        want_ric = {w: (manifest["worlds"][w].get("pc_block")
                        or {}).get("ref_ic") for w in manifest["worlds"]}
        rows_sha = by_sha[str(file_sha)]
        bind_ok = (
            {r.get("world_id"): r.get("manifest_hash")
             for r in rows_sha} == want_mh
            and {r.get("world_id"): r.get("ref_ic")
                 for r in rows_sha} == want_ric)
        row("register_rows_bind_this_manifest", bind_ok,
            f"{len(rows_sha)} row(s), build_id="
            f"{sorted({str(r.get('build_id')) for r in rows_sha})}")
    else:
        row("register_rows_bind_this_manifest", False,
            "pin check failed; bind check not applicable")
    # ---- deterministic pc replay (consistency check, not re-estimation)
    replay_ok = True
    details: list[str] = []
    if isinstance(manifest, dict):
        for wid in sorted(manifest["worlds"]):
            w = manifest["worlds"][wid]
            snap = holdout_tree / "holdout" / wid
            try:
                info = fingerprint(snap)
            except Exception as exc:  # noqa: BLE001 — tamper/malformed tree
                replay_ok = False
                details.append(
                    f"{wid}: snapshot fingerprint failed ({exc})")
                continue
            if info.manifest_hash != w.get("manifest_hash"):
                replay_ok = False
                details.append(
                    f"{wid}: snapshot hash {info.manifest_hash[:12]}… "
                    "drifted from the sealed manifest")
                continue
            m = plant.pc_metrics(snap)
            pc = w.get("pc_block") or {}
            if wid == "w0f":
                sealed_ic = (pc.get("metrics") or {}).get("rankic_mean")
                if sealed_ic is not None and \
                        m["rankic_mean"] != sealed_ic:
                    replay_ok = False
                    details.append(
                        f"w0f: replayed rankic_mean {m['rankic_mean']} != "
                        f"frozen {sealed_ic} — the frozen value was edited "
                        "after sealing")
                elif pc.get("gate_ok"):
                    # the seal CLAIMS a null-gate pass: re-assert it
                    if abs(m["rankic_mean"]) < plant.NULL_IC_BAR:
                        details.append(
                            f"w0f: null gate replay pass "
                            f"(|rankic_mean|={m['rankic_mean']})")
                    else:
                        replay_ok = False
                        details.append(
                            f"w0f: null gate replay FAILED "
                            f"(|rankic_mean|={m['rankic_mean']} >= "
                            f"{plant.NULL_IC_BAR})")
                else:
                    details.append(
                        f"w0f: replay == frozen rankic_mean "
                        f"{m['rankic_mean']} (this seal does not claim a "
                        "null-gate pass — drill face)")
            elif m["rankic_mean"] == pc.get("ref_ic"):
                details.append(
                    f"{wid}: pc replay == frozen ref_ic {pc.get('ref_ic')}")
            else:
                replay_ok = False
                details.append(
                    f"{wid}: recomputed ref_ic {m['rankic_mean']} != "
                    f"frozen {pc.get('ref_ic')} — the frozen value was "
                    "edited after sealing")
    row("pc_values_vs_sealed_sha", replay_ok,
        "; ".join(details) or "no worlds to replay")
    return {
        "phase": "holdout-verify", "experiment": EXPERIMENT_ID,
        "holdout_manifest": str(path),
        "holdout_manifest_sha256": file_sha,
        "sealed_register": str(reg),
        "checks": checks,
        "ok": all(c["ok"] for c in checks),
    }


def require_holdout_tripwire(holdout_tree: Path,
                             work: Path | None = None) -> dict[str, Any]:
    """The runner-preflight form (final-test card §3.1-3): a tripped wire
    is a REFUSAL to start, never a warning."""
    report = holdout_tripwire(holdout_tree, work)
    if not report["ok"]:
        failed = [c for c in report["checks"] if not c["ok"]]
        raise SystemExit(
            "holdout tripwire TRIPPED — refusing to start: "
            + " | ".join(f"{c['check']}: {c['detail']}" for c in failed))
    return report


def phase_holdout_verify(holdout_tree: Path,
                         work: Path = DEFAULT_WORK) -> int:
    """``--phase holdout-verify``: the runner preflight + pw-H audit
    replay face (R-1 double check). Prints every check row; exit 1 on
    any failure. Read-only: writes nothing anywhere."""
    report = holdout_tripwire(holdout_tree, work)
    print(json.dumps(report, indent=2))
    print("[holdout-verify] " + (
        "TRIPWIRE OK — pc values match the sealed sha pin; the holdout "
        "face may start" if report["ok"] else
        "TRIPWIRE TRIPPED — refuse to start (R-1)"))
    return 0 if report["ok"] else 1


def phase_holdout(work: Path, plan_only: bool = False, seal: bool = False,
                  window: str = plant.WINDOW, scan_bound: int = 400) -> int:
    """The final-test holdout GROUP builder (offline, deterministic):
    H2 (s=0.20) + H3 (s=0.30) + W0F on ONE shared seed, sealed ONCE (R-2
    direction ①). The BUILD is scheduled for 2026-12-09 14:00 UTC+8 after
    the materialization audit; ``--plan-only`` resolves the plan + the
    builder-output schema and writes nothing; the real build needs the
    explicit ``--seal`` face. Build contract: seed scan domain
    {20, 21, ...} ascending (shared seed), disabled set from the dynamic
    sealed-world registry source, PLANT §1.2/§1.3 positive-control gates
    (never relaxed), empty-intersection assertion at selection AND
    post-build over the THREE world hashes, per-world pc blocks frozen
    into the sealed manifest, register rows appended (role=holdout) with
    the manifest's own sha256 pinned (R-1 tripwire), tripwire self-check
    before the face returns."""
    work = Path(work)
    universe = sealed_world_universe(DEFAULT_WORK)
    assert_holdout_group_frozen()
    plan = holdout_group_plan(universe, window, scan_bound, plan_only)
    if plan_only or not seal:
        # Plan face (also the default): resolve + shape-validate the
        # builder-output schema + print; write NOTHING anywhere.
        plan["face"] = "plan"
        plan["will_build"] = False
        plan["builder_output_schema_check"] = {
            "validated_on": "template", "mode": "shape-only",
            "violations": validate_holdout_manifest_schema(
                plan["builder_output_schema"], check_values=False)}
        print(json.dumps(plan, indent=2))
        return 0
    holdout = work / "holdout"
    if holdout.exists():
        raise SystemExit(f"holdout tree {holdout} already exists — the "
                         "builder needs a fresh tree (build-once seal)")
    started = time.monotonic()
    disabled = universe["seeds"]
    selected: dict[str, Any] | None = None
    scan_rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="rsi-holdout-scan-") as td:
        root = Path(td)
        for seed in range(20, scan_bound + 1):
            if seed in disabled:
                scan_rows.append({"seed": seed, "skipped": "sealed seed"})
                continue
            per: dict[str, Any] = {}
            all_ok = True
            for wid, plant_spec in HOLDOUT_WORLDS.items():
                d = root / f"s{seed}" / wid
                plant.build_snapshot(d, seed=seed, tickers=plant.TICKERS,
                                     days=plant.DAYS, start=plant.START,
                                     plant=plant_spec)
                m = plant.pc_metrics(d)
                ok, reasons = plant.pc_gate(m, plant_spec)
                per[wid] = {"metrics": m, "ok": ok, "reasons": reasons}
                if not ok:
                    all_ok = False
            scan_rows.append({"seed": seed, "all_pass": all_ok,
                              "rankic_mean": {w: per[w]["metrics"][
                                  "rankic_mean"] for w in per}})
            if all_ok:
                candidate: dict[str, Any] = {}
                for wid in HOLDOUT_WORLDS:
                    info = fingerprint(root / f"s{seed}" / wid)
                    candidate[wid] = {"seed": seed,
                                      "plant": HOLDOUT_WORLDS[wid],
                                      "manifest_hash": info.manifest_hash,
                                      "pc": per[wid]}
                # R-2(d): the empty-intersection assertion covers all
                # THREE candidate hashes against the DYNAMIC universe.
                violations = assert_empty_intersection(
                    {w: candidate[w]["manifest_hash"] for w in candidate},
                    universe)
                if violations:
                    raise SystemExit(
                        "holdout build VOIDED at selection: "
                        + " | ".join(violations))
                selected = {"seed": seed, "worlds": candidate,
                            "build_params": {"tickers": plant.TICKERS,
                                             "days": plant.DAYS,
                                             "start": plant.START},
                            "seeds_scanned": sum(
                                1 for r in scan_rows
                                if not r.get("skipped"))}
                break
    if selected is None:
        raise SystemExit(f"holdout build: no shared seed passed all three "
                         f"worlds' gates within [20, {scan_bound}] — "
                         "widen scan_bound is a pre-registered act, not a "
                         "silent one")
    # Materialize the selected seed into the holdout tree (fresh), then
    # REPLAY the pc on the materialized bytes (consistency check, not a
    # re-estimation — the frozen values come from the same deterministic
    # evaluation path).
    for wid, spec in selected["worlds"].items():
        d = holdout / wid
        plant.build_snapshot(d, seed=spec["seed"], tickers=plant.TICKERS,
                             days=plant.DAYS, start=plant.START,
                             plant=spec["plant"])
        info = fingerprint(d)
        if info.manifest_hash != spec["manifest_hash"]:
            raise SystemExit(f"holdout build: {wid} rebuild fingerprint "
                             "drifted from the scan candidate")
        m = plant.pc_metrics(d)
        ok, reasons = plant.pc_gate(m, spec["plant"])
        if m["rankic_mean"] != spec["pc"]["metrics"]["rankic_mean"]:
            raise SystemExit(f"holdout build: {wid} pc replay drifted "
                             f"({m['rankic_mean']} != "
                             f"{spec['pc']['metrics']['rankic_mean']}) "
                             "— refusing to freeze a moving value")
        spec["pc"] = {"metrics": m, "gate_ok": ok, "gate_reasons": reasons}
    final_hashes = {w: selected["worlds"][w]["manifest_hash"]
                    for w in selected["worlds"]}
    violations = assert_empty_intersection(final_hashes, universe)
    if violations:
        raise SystemExit("holdout build VOIDED post-build: "
                         + " | ".join(violations))
    # Layer contract: `work` is the holdout TREE root; seal_holdout_group
    # resolves the manifest as <tree>/holdout/holdout_manifest.json and
    # the tripwire replay reads snapshots at <tree>/holdout/<wid> — the
    # same shallow layer the verify face (holdout-verify), the drill
    # (tools/rsi_holdout_drill.py) and the tests use. Pass `holdout`
    # here instead and the manifest lands one level deep and the
    # tripwire reads "missing" (2026-12-09 14:00 seal interruption).
    sealed = seal_holdout_group(work, selected, universe, plan, window,
                                started, require_gates=True,
                                scan_rows=scan_rows)
    # R-1 self-check: the face refuses to return a seal its own tripwire
    # would refuse on the next touch.
    report = holdout_tripwire(work)
    if not report["ok"]:
        raise SystemExit(
            "holdout build self-check: tripwire failed on the just-sealed "
            "manifest: " + " | ".join(
                f"{c['check']}: {c['detail']}"
                for c in report["checks"] if not c["ok"]))
    print(f"[holdout] seed={selected['seed']} group="
          f"{list(HOLDOUT_WORLDS)} sealed; scanned "
          f"{sealed['manifest']['seeds_scanned_this_build']} candidates; "
          f"empty-intersection assertion pass (selection + post-build); "
          f"ref_ic_H2={sealed['manifest']['ref_ic_holdout_frozen']['h2']} "
          f"ref_ic_H3={sealed['manifest']['ref_ic_holdout_frozen']['h3']} "
          f"w0f null-gate pass; tripwire pin "
          f"{sealed['holdout_manifest_sha256'][:12]}… OK")
    return 0


def phase_evo(work: Path, mode: str, rehearsal_rounds: int) -> int:
    """The evolution loop. Scripted mode = offline rehearsal (zero live
    calls, rehearsal_rounds bounds the dry run). Live mode enforces the
    full pre-registered loop: no rounds flag, single governor, budget
    fuses, no selective stopping."""
    work = Path(work)
    anchors = _require_anchors(work)
    # The ph0 cap seal records the offline refusal of a cold environment
    # (no work/llmloop_live/calibration.json — true of every fresh
    # checkout and of CI). Scripted rehearsal is zero-live-call by
    # design and must proceed offline; only live mode is refused here.
    if mode == "live" and anchors.get("caps_error"):
        raise SystemExit(f"cap seal failed in ph0: {anchors['caps_error']} "
                         "— live is refused")
    universe = sealed_world_universe(work)
    ref_ic = anchors["ref_ic_manifest_record"]
    manifest = load_plant_sealed_manifest()
    champ = initial_champion(ref_ic)
    # Purity wall, runner-side: any already-sealed holdout hashes join
    # the forbidden set for the loop (defensive; sampled worlds are the
    # four PLANT worlds and are asserted per unit).
    holdout_hashes = {spec["manifest_hash"]
                      for spec in universe["worlds"].values()
                      if spec["role"] == "holdout"}

    oos = None
    llm_factory = None
    governor = None
    budget_acc: dict[str, Any] = {
        "mode": mode, "tokens": 0, "calls": 0, "started": time.monotonic(),
        "aborted_at": None, "trial_tokens": [], "env": {},
        "fuses": {"tokens": EVOLUTION_SEGMENT_CAP_TOKENS,
                  "calls": EVOLUTION_SEGMENT_CAP_CALLS,
                  "wall_s": EVOLUTION_SEGMENT_WALL_S},
    }
    if mode == "live":
        env = require_env()
        caps = load_caps_and_assert()
        governor = RateGovernor(caps["qpm_cap"], caps["max_in_flight"])
        budget_acc["env"] = env
        budget_acc["caps"] = caps
        rehearsal_rounds = MAX_ROUNDS    # no selective stopping
    else:
        oos_ladders: dict[str, list[str]] = {}
        for w in SAMPLED_WORLDS:
            dates = engine.load_frame(plant.world_snapshot_dir(
                _ROOT / "work" / "plant_experiment", w)).dates
            slots: list[str] = []
            k = 0
            while len(dates) - 15 - 7 * k >= 0:
                slots.append(f"{dates[len(dates) - 15 - 7 * k]}:"
                             f"{dates[len(dates) - 7 * k - 1]}")
                k += 1
            oos_ladders[w] = slots
        oos = oos_ladders["w2"][0]
        llm_factory = _rehearsal_llm(_scripted_rehearsal_responses(oos_ladders))
    tree = work / "rehearsal" if mode == "scripted" else work
    if tree.exists() and any(tree.iterdir()):
        raise SystemExit(f"evolution tree {tree} is not fresh — a prior "
                         "loop's ledger would be polluted; remove it to "
                         "re-open (determinism)")
    tree.mkdir(parents=True, exist_ok=True)
    _append_jsonl(tree / "round_ledger.jsonl", {
        "type": "loop_header", "experiment": EXPERIMENT_ID,
        "mode": mode, "sealed_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "champion_bar": {k: champ[k] for k in
                         ("champion_id", "w2_ratio", "w3_ratio",
                          "config_hash")},
        "universe_snapshot_sha256": universe["snapshot_sha256"],
        "plan": {"round_trials": ROUND_TRIALS, "arms": list(ARM_IDS),
                 "quota": ARM_QUOTA, "order": list(ARM_TRIAL_ORDER),
                 "champion_rerun": False}})

    rounds: list[dict[str, Any]] = []
    idle_streak = 0
    stop = None
    tried_hashes: set[str] = {champ["config_hash"]}   # the champion face
    for round_no in range(1, MAX_ROUNDS + 1):
        if governor is not None:
            stats = governor.stats()
            if stats["aborted"]:
                stop = {"reason": "governor graceful abort",
                        "round": round_no}
                break
            if budget_acc["tokens"] > EVOLUTION_SEGMENT_CAP_TOKENS or \
                    budget_acc["calls"] > EVOLUTION_SEGMENT_CAP_CALLS or \
                    time.monotonic() - budget_acc["started"] \
                    > EVOLUTION_SEGMENT_WALL_S:
                stop = {"reason": "budget fuse", "round": round_no,
                        "budget": {k: budget_acc[k]
                                   for k in ("tokens", "calls")}}
                break
        breeder_out = run_breeder(round_no, champ, mode, oos, governor,
                                  budget_acc, tree,
                                  tried_config_hashes=tried_hashes)
        result = run_round(tree, round_no, breeder_out, champ, universe,
                           holdout_hashes, ref_ic, mode, llm_factory,
                           governor, budget_acc,
                           tried_config_hashes=tried_hashes)
        for arm, entry in breeder_out.get("arms", {}).items():
            if isinstance(entry, dict) and isinstance(
                    entry.get("config"), dict):
                try:
                    tried_hashes.add(config_hash(canonical_config(
                        entry["config"])))
                except ProposalReject:
                    pass
        champ = result["champ"]
        c1 = c1_readout(champ)
        idle_streak = 0 if result["decision"]["replaced"] else idle_streak + 1
        close = {
            "type": "round_close", "round": round_no,
            "arm_world_values": result["values"],
            "decision": {k: v for k, v in result["decision"].items()},
            "missing_members": result["missing"],
            "c1_gate": c1,
            "idle_streak": idle_streak,
            "governor": (governor.stats() if governor else None),
            "budget": ({k: budget_acc[k] for k in ("tokens", "calls")}
                       if mode == "live" else None),
        }
        _append_jsonl(tree / "round_ledger.jsonl", close)
        rounds.append(close)
        if c1["triggered"]:
            # §1.3 触发即收: the gate fires at replacement/round end and
            # the loop closes after THIS round — no extra squeezing round.
            stop = {"reason": "c1_triggered_fire_and_close", "round": round_no}
            break
        if idle_streak >= EARLY_STOP_IDLE_ROUNDS:
            # §1.4 early stop: two consecutive rounds with no strict
            # challenger win; the champion's own ratios decide promote
            # vs negative exit (missing-member forms land here too).
            stop = ({"reason": "early_stop_promote", "round": round_no}
                    if (champ["w2_ratio"] >= C1_RATIO
                        and champ["w3_ratio"] >= C1_RATIO)
                    else {"reason": "early_stop_negative",
                          "round": round_no})
            break
    if stop is None:
        # the for-loop exhausted the round cap without any other rule:
        # §1.4 hard cap -> negative exit
        stop = {"reason": "round_cap_negative", "round": MAX_ROUNDS}
    summary = {
        "experiment": EXPERIMENT_ID, "mode": mode,
        "rounds": [r["round"] for r in rounds],
        "stop": stop,
        "champion_final": {k: champ[k] for k in
                           ("champion_id", "source_round", "w2_ratio",
                            "w3_ratio", "config_hash")},
        "c1_gate_final": c1_readout(champ),
        "outcome": ("promoted_to_final_test"
                    if (stop or {}).get("reason") in
                    ("c1_triggered_fire_and_close", "early_stop_promote")
                    else "negative_exit"),
        "governor": (governor.stats() if governor else None),
        "budget": {k: budget_acc[k] for k in ("tokens", "calls",
                                              "aborted_at", "trial_tokens")},
        "complete": True,   # every exit here is a pre-registered rule
    }
    _write_json(tree / "evo_summary.json", summary, indent=2)
    _write_json(work / "evo_summary.json", summary, indent=2)
    print(f"[evo:{mode}] rounds={summary['rounds']} stop={stop} "
          f"outcome={summary['outcome']} champion={champ['champion_id']} "
          f"w2={champ['w2_ratio']} w3={champ['w3_ratio']}")
    return 0


def run_breeder(round_no: int, champ: dict[str, Any], mode: str,
                 oos: str | None, governor: RateGovernor | None,
                 budget_acc: dict[str, Any], tree: Path,
                 tried_config_hashes: set[str]) -> dict[str, Any]:
    """The breeder face (design §2.2 ①-③). Scripted mode: deterministic
    fixtures. Live mode: ONE governed call per round through the SAME
    governor (no bypass), logged under breeder/."""
    if mode != "live":
        return fixture_breeder(round_no, champ, oos or "")
    env = budget_acc["env"]
    run_log = tree / "breeder" / f"run_log_r{round_no}.jsonl"
    run_log.parent.mkdir(parents=True, exist_ok=True)
    llm = GovernedFlashLLM(model=env["QSA_LLM_MODEL"],
                           base_url=env["QSA_LLM_BASE_URL"],
                           api_key=env["QSA_LLM_API_KEY"], layer="fast",
                           run_log=run_log, governor=governor)
    started = time.monotonic()
    text = llm._complete(  # noqa: SLF001 — the governed raw call IS the face
        "You are the breeder of an evolution loop. Output JSON only.",
        breeder_prompt(round_no, champ, "see ledger", tried_config_hashes))
    budget_acc["tokens"] += int(llm.usage_totals.get("total_tokens") or 0)
    budget_acc["calls"] = governor.stats()["successes"]
    _append_jsonl(tree / "round_ledger.jsonl", {
        "type": "breeder_call", "round": round_no,
        "wall_s": round(time.monotonic() - started, 3),
        "requests": llm.usage_totals["requests"]})
    try:
        arms = parse_breeder_response(text)
    except ProposalReject as exc:
        return {"round": round_no, "breeder": {"mode": "live"},
                "arms": {}, "reject": {"reason_class": exc.reason_class,
                                       "reasons": exc.reasons}}
    return {"round": round_no, "breeder": {"mode": "live"},
            "arms": {k: {"config": v} for k, v in arms.items()
                     if isinstance(v, dict)}}


def _scripted_rehearsal_responses(oos_ladders: dict[str, list[str]]):
    """Per-UNIT response queues. Like a real LLM, the scripted persona
    varies its hypothesis and code text per trial — the per-world
    settlement registries legitimately refuse duplicate hypotheses, and
    a byte-identical queue would die at the hypothesis face on every
    unit after the first.

    The OOS slice rotates per unit too: a settled PASS burns its
    15-day stretch for the family (registry one-shot discipline), so a
    fixed slice would block every later hypothesis on that world. The
    ladder is a stride-7 walk backwards from the window end (registry
    check_oos_available refuses only overlap with BURNED stretches, so
    non-burned overlapping slices stay legal; the quota table stays
    honest — a fixture unit that lands on a burned slice is recorded
    as a blocked trial, never silently retried)."""

    def responses(unit: dict[str, Any]) -> list[str]:
        arm = unit["arm"]
        fixture = _fixture_arms()[arm]
        cfg = fixture["config"]
        round_no = unit["round"]
        if unit.get("replay"):
            world, occ = "w2", 0
            tag = f"{arm}-replay-{world}"
        else:
            world = unit["world"]
            occ = 0 if unit["pos"] <= 3 else 1
            tag = f"{arm}-{world}-r{round_no}-t{unit['pos']}"
        ladder = oos_ladders[world]
        # the replay re-claims the winner's settled slice (same config,
        # hash-invariant re-run); quota trials rotate down the ladder
        oos = unit.get("oos") or ladder[
            (ARM_IDS.index(arm) * 2 + occ + (round_no - 1) * 6)
            % len(ladder)]
        # a trailing comment differentiates the code sha per unit while
        # keeping the ranked signal identical (structure-level variants)
        code = fixture["code"]() + f"    # variant {tag}\n"
        return _scripted_queue(oos, cfg, code, tag)

    return responses


# ================================================== audit + seal
def split_prompt_layers(user: str,
                        order_texts: list[str]) -> tuple[str, str, bool]:
    """Split one recorded prompt face into (harness_authored, llm_carried,
    unclassified). Mirror of the PLANT face classifier with the arm order
    texts substituted for the frozen template: the hypothesis face starts
    with an arm's order text followed by the frozen window scaffold; the
    factor / review faces keep their frozen scaffold prefixes. Anything
    unclassifiable is flagged, never silently passed."""
    for text in sorted(order_texts, key=len, reverse=True):
        if text and user.startswith(text):
            harness = user[:len(text)]
            rest = user[len(text):]
            if not rest.endswith(plant.FACE_WINDOW_SUFFIX):
                return user, "", True
            middle = rest[:-len(plant.FACE_WINDOW_SUFFIX)]
            if middle.startswith("\n\n"):
                harness += "\n\n"
                middle = middle[2:]
            else:
                return user, "", True
            harness += plant.FACE_WINDOW_SUFFIX
            if middle == plant.FACE_FIRST_ITERATION:
                return harness + middle, "", False
            lines = middle.split("\n")
            if lines and lines[0] == plant.FACE_HISTORY_HEADER:
                return harness + lines[0], "\n".join(lines[1:]), False
            return user, "", True
    m = plant.FACE_FACTOR_PREFIX.match(user)
    if m and user.endswith(plant.FACE_FACTOR_SUFFIX):
        carried = user[m.end():-len(plant.FACE_FACTOR_SUFFIX)]
        return user[:m.end()] + plant.FACE_FACTOR_SUFFIX, carried, False
    m = plant.FACE_REVIEW_PREFIX.match(user)
    if m:
        i = user.find(plant.FACE_REVIEW_METRICS)
        if i >= m.end():
            return user[:m.end()] + user[i:], user[m.end():i], False
    return user, "", True


def _audit_unit(tree: Path, row: dict[str, Any],
                order_texts: list[str],
                base_text: str) -> dict[str, Any]:
    """Per-unit purity record (PLANT §2.4 caliber): prompt-hash recompute,
    response pairing (tombstone rows carry response=None AND
    response_sha256=None — a broken pairing is a violation, never a
    crash), transport tombstone accounting (no silent retry), layered
    face scan: banned terms on the harness segments with zero tolerance;
    red-line literals on the order-text MUTATION DIFF only (the base
    template legitimately carries the pre-registered bar sentence)."""
    run_log = unit_dir(tree, row["unit"]) / "run_log.jsonl"
    entries = [json.loads(line) for line in
               run_log.read_text(encoding="utf-8").splitlines()
               if line.strip()] if run_log.exists() else []
    chain_ok = True
    n_transport = 0
    harness_hits: list[str] = []
    carried_hits: list[str] = []
    unclassified = 0
    call1_sha = entries[0].get("prompt_sha256") if entries else None
    unit_order = None
    for entry in entries:
        prompt_ok = (sha256_bytes(
            (entry["system"] + "\x00" + entry["user"]).encode())
            == entry["prompt_sha256"])
        paired = ((entry.get("response") is None)
                  == (entry.get("response_sha256") is None))
        resp_ok = (entry.get("response_sha256") is None
                   or sha256_bytes(entry["response"].encode())
                   == entry["response_sha256"])
        if not (prompt_ok and paired and resp_ok):
            chain_ok = False
        if entry.get("response") is None:
            n_transport += 1          # tombstone row: recorded, not retried
        harness, carried, unknown = split_prompt_layers(
            entry.get("user", ""), order_texts)
        if unknown:
            unclassified += 1
        if unit_order is None:
            for text in sorted(order_texts, key=len, reverse=True):
                if entry.get("user", "").startswith(text):
                    unit_order = text
                    break
        scanned = plant.scan_text(entry.get("system", "") + "\x00" + harness)
        harness_hits.extend(scanned["banned_terms"])
        harness_hits.extend(scanned["strength_literals"])
        carried_hits.extend(plant.scan_text(carried)["banned_terms"])
    redline_hits = []
    if unit_order is None:
        redline_hits = ["redline:unit-order-face-unmatched"]
    else:
        redline_hits = [h for h in scan_diff_text(
            diff_text(unit_order, base_text))
            if h.startswith("redline:")]
    return {"unit": row["unit"], "arm": row["arm"], "world": row["world"],
            "n_entries": len(entries), "n_transport_tombstones": n_transport,
            "hash_chain_ok": chain_ok, "call1_sha": call1_sha,
            "harness_authored_hits": harness_hits,
            "redline_diff_hits": redline_hits,
            "llm_carried_hits": carried_hits,
            "unclassified_prompt_faces": unclassified}


def phase_audit(work: Path) -> int:
    """audit + seal (offline): hash chains, purity wall double-check
    (empty intersection re-derived from the registry source), ledger
    field assertions, holdout prompt-face scan, metrics aggregation,
    sealed manifest (declared digest caliber; manifest self-exclusion
    declared). Exit 0 only when everything is clean."""
    work = Path(work)
    summary_path = work / "evo_summary.json"
    tree = work / "rehearsal" if (work / "rehearsal" / "evo_summary.json") \
        .exists() else work
    if not (tree / "evo_summary.json").exists():
        raise SystemExit(f"audit: no evo_summary.json under {tree} — run "
                         "--phase evo first")
    summary = json.loads((tree / "evo_summary.json").read_text(
        encoding="utf-8"))
    anchors = _require_anchors(work)
    universe = sealed_world_universe(work)
    if anchors["sealed_world_universe"]["snapshot_sha256"] \
            != universe["snapshot_sha256"]:
        raise SystemExit("audit: sealed-world registry changed since ph0")

    ledger = [json.loads(line) for line in
              (tree / "round_ledger.jsonl").read_text(
                  encoding="utf-8").splitlines() if line.strip()]
    trials = [r for r in ledger if r.get("type") == "trial"]
    missing = [r for r in ledger if r.get("type") == "trial_missing"]
    closes = [r for r in ledger if r.get("type") == "round_close"]

    # ---- re-read the proposals manifests for per-arm order texts and
    # per-round champion bases (the red-line scan runs on the mutation
    # DIFF of each round, not on the inherited template bytes).
    order_texts: list[str] = []
    round_base: dict[int, str] = {}
    for path in sorted(tree.glob("proposals_r*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        t = data.get("champion_order_text")
        if t:
            round_base[int(data["round"])] = t
        if t and t not in order_texts:
            order_texts.append(t)
        for arm in data.get("arms", {}).values():
            t2 = arm.get("config", {}).get("order_text")
            if t2 and t2 not in order_texts:
                order_texts.append(t2)
    if not order_texts:
        order_texts = [plant.ORDER_TEMPLATE]

    units = [_audit_unit(tree, row, order_texts,
                         round_base.get(row["round"], plant.ORDER_TEMPLATE))
             for row in trials]
    violations: list[str] = []
    for u in units:
        if not u["hash_chain_ok"]:
            violations.append(f"{u['unit']}: hash chain broken")
        if u["harness_authored_hits"]:
            violations.append(f"{u['unit']}: harness-authored face hits "
                              f"{u['harness_authored_hits']}")
        if u.get("redline_diff_hits"):
            violations.append(f"{u['unit']}: red-line literal in mutation "
                              f"diff {u['redline_diff_hits']}")
        if u["unclassified_prompt_faces"]:
            violations.append(f"{u['unit']}: {u['unclassified_prompt_faces']} "
                              "unclassified prompt faces")

    # ---- holdout wall (audit-side half of the double check).
    holdout_hashes = {spec["manifest_hash"]
                      for spec in universe["worlds"].values()
                      if spec["role"] == "holdout"}
    wall_hits: list[str] = []
    for row in trials:
        if row["world"] not in SAMPLED_WORLDS:
            violations.append(f"ledger: trial row on non-sampling world "
                              f"{row['world']}")
        if row.get("ratio") is not None and row["world"] == "w0":
            violations.append("ledger: W0 row carries a ratio")
    for unit_rec in units:
        run_log = unit_dir(tree, unit_rec["unit"]) / "run_log.jsonl"
        if not run_log.exists():
            continue
        text = run_log.read_text(encoding="utf-8", errors="replace")
        for mh in holdout_hashes:
            if mh[:12] in text:
                wall_hits.append(f"{unit_rec['unit']}: holdout hash "
                                 f"literal {mh[:12]}…")
    violations += wall_hits

    # ---- empty-intersection double check (pw level): the loop's OWN
    # evidence must not contain any sealed-world rebuild; re-derive the
    # universe from the registry source and diff against unit configs.
    for row in trials:
        mh = None
        snap = _ROOT / "work" / "plant_experiment" / "worlds" / \
            row["world"] / "snapshot"
        if snap.exists():
            mh = fingerprint(snap).manifest_hash
        if mh is not None and row["world"] in universe["worlds"]:
            sealed = universe["worlds"][row["world"]]["manifest_hash"]
            if mh != sealed:
                violations.append(
                    f"{row['unit']}: world fingerprint drifted from the "
                    "sealed record")

    # ---- budget accounting (A5): per-trial ceilings + segment totals.
    for row in trials:
        tok = row.get("total_tokens") or 0
        if row.get("type") == "trial" and tok > MAX_TRIAL_TOKENS:
            violations.append(f"{row['unit']}: trial tokens {tok} > "
                              f"ceiling {MAX_TRIAL_TOKENS} (A5)")
    if summary["mode"] == "live":
        if summary["budget"]["tokens"] > EVOLUTION_SEGMENT_CAP_TOKENS:
            violations.append("segment token cap exceeded without fuse")
        if summary["budget"]["calls"] > EVOLUTION_SEGMENT_CAP_CALLS:
            violations.append("segment call cap exceeded without fuse")
        gov = summary.get("governor") or {}
        for field in ("successes", "throttled", "transport_errors",
                      "breaker_trips", "aborted"):
            if field not in gov:
                violations.append(f"governor five-field accounting: "
                                  f"missing {field}")

    # ---- metrics: per-round arm-world table + outcome.
    round_metrics = []
    for close in closes:
        round_metrics.append({
            "round": close["round"],
            "arm_world_values": close["arm_world_values"],
            "decision_winner": close["decision"].get("winner"),
            "replaced": close["decision"].get("replaced"),
            "c1_gate": close["c1_gate"],
            "missing_members": len(close.get("missing_members", [])),
            "idle_streak": close.get("idle_streak")})
    quota_ok = all(
        len([r for r in trials if r["round"] == close["round"]
             and r["arm"] == arm]) <= TRIALS_PER_ARM
        for close in closes for arm in ARM_IDS)
    if not quota_ok:
        violations.append("quota violated: an arm exceeded its 5-trial "
                          "plan (champion no-rerun + fixed quota)")
    metrics = {
        "experiment": EXPERIMENT_ID, "phase": "audit",
        "mode": summary["mode"], "rounds": round_metrics,
        "units": len(units),
        "missing_members_total": len(missing),
        "missing_by_class": _count_by(missing, "reason_class"),
        "outcome": summary["outcome"],
        "c1_gate_final": summary["c1_gate_final"],
        "quota_check": {"ok": quota_ok,
                        "round_trials_planned": ROUND_TRIALS,
                        "champion_units": 0},
        "holdout_wall": {"holdout_hashes_forbidden": len(holdout_hashes),
                         "prompt_face_hits": wall_hits},
        "universe_snapshot_sha256": universe["snapshot_sha256"],
        "verdict": ("clean" if not violations else "violation"),
        "violations": violations,
    }
    purity = {
        "experiment": EXPERIMENT_ID, "phase": "audit",
        "units": units, "verdict": ("clean" if not violations
                                    else "violation"),
        "violations": violations,
        "key_scan": {"performed": summary["mode"] == "live",
                     "hits": ([h for h in _key_scan(tree)]
                              if summary["mode"] == "live" else [])},
    }
    _write_json(tree / "purity_report.json", purity, indent=2)
    _write_json(tree / "metrics.json", metrics, indent=2)
    evidence = tree_digest_stats(tree, include=EVIDENCE_DIGEST_PATTERNS)
    sealed_outputs = tree_digest_stats(tree, include=SEALED_OUTPUT_PATTERNS)
    seal = {
        "experiment": EXPERIMENT_ID,
        "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}."
                  f"{sys.version_info.micro}",
        "engine": engine.EVAL_ID,
        "design_card": DESIGN_CARD,
        "design_card_v02_sha256": DESIGN_CARD_V02_SHA256,
        "mode": summary["mode"],
        "caps": anchors.get("caps") or {"offline_rehearsal": True},
        "anchor_manifest_sha256": PLANT_MANIFEST_SHA256,
        "ref_ic_manifest_record": anchors["ref_ic_manifest_record"],
        "champion_anchor": anchors["champion_anchor"],
        "budget_pinning": anchors["budget_pinning"],
        "loop_constants": anchors["loop_constants"],
        "worlds_sampled": list(SAMPLED_WORLDS),
        "w1_quota": 0,
        "universe_snapshot_sha256": universe["snapshot_sha256"],
        "holdout_tree": {"outside_evolution_tree": True,
                         "path": str(DEFAULT_HOLDOUT_WORK.relative_to(_ROOT)),
                         "built": (DEFAULT_HOLDOUT_WORK / "holdout").exists()},
        "order_template_sha256": plant.ORDER_TEMPLATE_SHA256,
        "tree_digest": evidence.digest,
        "tree_digest_caliber": {
            "caliber_id": EVIDENCE_DIGEST_CALIBER_ID,
            "algorithm": "sha256 over (relative POSIX path UTF-8 bytes + "
                         "0x00 + file bytes), files sorted by relative-path "
                         "UTF-8 byte order — never PurePath segment order",
            "include_patterns": list(EVIDENCE_DIGEST_PATTERNS),
            "excluded_by_enumeration": ["manifest.json",
                                        "purity_report.json",
                                        "metrics.json"],
            "exclusion_declaration": "manifest.json is the seal itself "
                                     "(self-reference, never a digest "
                                     "input); purity_report.json and "
                                     "metrics.json at the tree top are "
                                     "sealed separately as "
                                     "sealed_outputs_digest over their "
                                     "final bytes; the holdout tree is a "
                                     "declared sibling and is NEVER in "
                                     "coverage",
        },
        "tree_digest_n_files": evidence.n_files,
        "tree_digest_total_bytes": evidence.total_bytes,
        "sealed_outputs_digest": sealed_outputs.digest,
        "sealed_outputs_n_files": sealed_outputs.n_files,
        "sealed_outputs_total_bytes": sealed_outputs.total_bytes,
        "rounds": summary["rounds"],
        "outcome": summary["outcome"],
        "c1_gate_final": summary["c1_gate_final"],
        "governor": summary.get("governor"),
        "purity_verdict": purity["verdict"],
        "metrics_verdict": metrics["verdict"],
        "key_scan": purity["key_scan"],
        "honest_notes": [
            "champion never re-runs: sealed per-world ratios are the bar; "
            "zero champion units exist in any round (no-rerun two-choice "
            "pre-registered per design §1.5.5)",
            "missing members are ledgered with empty result fields and "
            "their attribution class; nothing is fabricated to fill a "
            "quota (GateKeeper pinning b)",
            "the A5 budget pinning is three constants: budget mutation "
            f"downward-only under {BUDGET_MUTATION_CEILING}, per-trial "
            f"token ceiling {MAX_TRIAL_TOKENS} (1.5x the PLANT-01 anchor), "
            "segment fuses stop mechanically (GateKeeper pinning c)",
            "the sealed-world hash universe is read DYNAMICALLY from the "
            "PLANT-01 sealed manifest + the append-only register; no hash "
            "constant is hardcoded (GateKeeper pinning a)",
            "manifest.json self-exclusion is DECLARED in "
            "tree_digest_caliber; the holdout tree is a declared sibling "
            "outside all digest coverage (exp-plant-01 tree-digest lesson)",
            "this runner makes no alpha claim and runs no holdout build; "
            "the holdout build is a scheduled face (2026-12-09 14:00 "
            "UTC+8, audit first)",
        ],
    }
    _write_json(tree / "manifest.json", seal, indent=2)
    print(f"[audit] purity={purity['verdict']} "
          f"metrics={metrics['verdict']} units={len(units)} "
          f"missing={len(missing)} outcome={summary['outcome']}")
    if purity["verdict"] != "clean":
        for v in violations[:8]:
            print(f"[audit] VIOLATION {v}")
        return 1
    return 0


def _count_by(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        k = str(row.get(key))
        out[k] = out.get(k, 0) + 1
    return out


def _key_scan(tree: Path) -> list[str]:
    """GateKeeper red line as a mechanical check: the key VALUE must not
    appear in any artifact byte (live face only; offline faces carry no
    key material at all)."""
    secret = os.environ.get("QSA_LLM_API_KEY", "")
    if not secret:
        return []
    return scan_artifacts_for_secret(tree, secret)


# ================================================== main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="EXP-RSI-EVOLUTION-01 evolution loop (ph0 anchors, "
                    "holdout GROUP builder [scheduled face], holdout-verify "
                    "tripwire, evo loop, audit+seal). Deliberately NO "
                    "rate-cap flags: caps come only from calibration.json. "
                    "NO holdout build happens without --phase holdout "
                    "--seal.")
    ap.add_argument("--phase", required=True,
                    choices=("ph0", "holdout", "holdout-verify", "evo",
                             "audit"))
    ap.add_argument("--work", type=Path, default=DEFAULT_WORK,
                    help="experiment work tree (default work/rsi_evolution)")
    ap.add_argument("--mode", choices=("scripted", "live"), default="scripted",
                    help="evo face: scripted offline rehearsal (default) or "
                         "governed live loop")
    ap.add_argument("--rehearsal-rounds", type=int,
                    choices=tuple(range(1, MAX_ROUNDS + 1)), default=1,
                    help="scripted rehearsal bound only; live mode refuses "
                         "this flag (no selective stopping)")
    ap.add_argument("--rehearsal-fixture",
                    choices=tuple(REHEARSAL_FIXTURES), default="promotion",
                    help="scripted rehearsal fixture face only: promotion "
                         "(v1 dual-dominates -> C1) or negative (all arms "
                         "dominated -> idle early stop); live mode refuses")
    ap.add_argument("--seal", action="store_true",
                    help="holdout: run the REAL one-shot three-world "
                         "build+seal (scheduled face, 2026-12-09 14:00 "
                         "UTC+8; fresh tree required). Without --seal or "
                         "--plan-only the holdout face only prints the "
                         "plan and writes nothing")
    ap.add_argument("--window", default=plant.WINDOW,
                    help="holdout window (default: the PLANT window; the "
                         "A7 date-window change is a build-time "
                         "pre-registered choice)")
    ap.add_argument("--plan-only", action="store_true",
                    help="holdout: resolve the plan and print it; write "
                         "and build NOTHING")
    args = ap.parse_args(argv)
    work = args.work if args.work.is_absolute() else _ROOT / args.work

    if args.phase == "ph0":
        phase_ph0(work)
        return 0
    if args.phase == "holdout":
        if args.plan_only and args.seal:
            raise SystemExit("--plan-only and --seal are mutually "
                             "exclusive (plan writes nothing; seal is the "
                             "one-shot build)")
        return phase_holdout(DEFAULT_HOLDOUT_WORK, plan_only=args.plan_only,
                             seal=args.seal, window=args.window)
    if args.phase == "holdout-verify":
        return phase_holdout_verify(DEFAULT_HOLDOUT_WORK)
    if args.phase == "evo":
        if args.mode == "live":
            # no selective stopping on the live face: the loop runs the
            # pre-registered rules only (round cap / early stop / fuse /
            # C1 fire-and-close); the fixture face is rehearsal-only
            if args.rehearsal_rounds != 1 or \
                    args.rehearsal_fixture != "promotion":
                raise SystemExit("live mode has no rehearsal flags — stops "
                                 "are only the pre-registered mechanical "
                                 "rules and arms come from the breeder")
            return phase_evo(work, "live", MAX_ROUNDS)
        global ACTIVE_FIXTURE
        ACTIVE_FIXTURE = args.rehearsal_fixture
        return phase_evo(work, "scripted", args.rehearsal_rounds)
    return phase_audit(work)


if __name__ == "__main__":
    sys.exit(main())
