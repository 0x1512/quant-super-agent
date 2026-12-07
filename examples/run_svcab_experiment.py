#!/usr/bin/env python3
"""EXP-SVC-AB-01 — A/B service experiment runner (design v1.3, 2026-12-07).

Two arms over the PLANT-card frozen worlds W0 (null) and W2 (reversal
0.20): arm A mines exactly like EXP-PLANT-01 (no services, no cross-trial
memory, no dedup); arm B adds the only three whitelisted differences
(design §2.2): face-11 memory injection (Astrolabe active taboo nodes,
trials 2+), the Stratum dedup gate (post-factor-code, pre-settlement,
trials 2+), and the zero-LLM post-trial distillation. Frozen trial order
(design §1.3 / Appendix A): rounds of W0A → W0B → W2A → W2B, k=5 rounds,
K=1 serial, one shared RateGovernor sealed at (20, 4).

  pw0  offline: worlds + positive control (PLANT machinery reused) +
       service fixture dry-run (SERVICES-card FIB faces) + the replayer
       isomorphism fixture (runner replay == service graph bytes).
  pw1  offline: harness-face banned-term scan, call-1 equality probes
       (C1 incl. cross-world), face11 serialization fixtures, dedup
       positive/negative controls (three paths), C2 rehearsal of the
       live machinery in scripted mode + pw3-style audit of the
       rehearsal tree.
  pw2  LIVE: the 20-trial frozen plan under one governor. Transport
       health (governor snapshots + chat-lane pings) lands OUTSIDE the
       tree; pings never enter any unit run log.
  pw3  offline: hash-chain recompute, layered purity audit with the
       face11 splitting, C1 (incl. cross-world), C2 self-history
       reassembly replays (B rows re-armed with the recomputed face11
       and the watermark-filtered dedup gate), the §5.1-9 deflation
       cross-arm assertion, AB-S1 bench verdict (hard faces;
       verify/distill failures and transport-confounded rounds downgrade
       it to clean-with-warnings, never FAIL) + descriptive AB-S3 +
       report-only AB-S2/S4/cost/transport, sealed manifest. Exit code
       reflects hard violations only.

Discipline red lines (design §6): no cap override flag (caps enter only
through calibration.json, asserted (20, 4)); offline default (pw2 is the
only network phase; CI never executes this runner); /health data is
bookkeeping only — never a reason to drop or exempt a data point; A-arm
drift is reported and escalated, never re-judged locally; no alpha
claim; the frozen surfaces of earlier seals are never touched.

Usage:
    python examples/run_svcab_experiment.py --phase pw0
    python examples/run_svcab_experiment.py --phase pw1
    python examples/run_svcab_experiment.py --phase pw2            # live
    python examples/run_svcab_experiment.py --phase pw3
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_HERE), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_plant_experiment as plant  # noqa: E402 (inserts qsa paths first)
from run_llmloop_live import (  # noqa: E402
    GovernedFlashLLM, ReplayScriptedLLM, TreeDigest, _append_jsonl,
    _assert_fresh, _unit_metrics, _write_json, check_unit_isolation,
    load_transcript, require_env, scan_artifacts_for_secret,
    tree_digest_stats)
from qsa.deflation import bonferroni_tstat_floor  # noqa: E402
from qsa.llm import OpenAICompatLLM, ScriptedLLM  # noqa: E402
from qsa.mining import SYSTEM_FACTOR, SYSTEM_HYPOTHESIS, run_order  # noqa: E402
from qsa.rategovernor import RateGovernor  # noqa: E402
from qsa.roles import DEFAULT_ROLES  # noqa: E402
from qsa.snapshot import canonical_json, fingerprint, sha256_bytes, \
    sha256_file  # noqa: E402

# ------------------------------------------------------------- identities
EXPERIMENT_ID = "exp-svc-ab-01"
DESIGN_CARD = "shared/out/arch/exp-svc-ab-01-design-20261207.md"
CODE_ANCHORS = {"qsa_replay_face": "9c93153", "service_cli_face": "9c93153"}
ARMS = ("a", "b")
#: design §1.2 — the minimal sufficient world pair; no W1/W3 (the treated
#: variable is the service, not the strength gradient).
SVCAB_WORLDS = ("w0", "w2")
ROUNDS = 5                     # k=5 per arm per world (design §5)
#: Frozen rotation (design §1.3 / Appendix A): world-first, A/B adjacent
#: — trial-level ABAB interleave; NEVER rescheduled into whole-arm blocks.
ROTATION = (("w0", "a"), ("w0", "b"), ("w2", "a"), ("w2", "b"))
TRIAL_PLAN = [  # (trial_no 1-based, round 1-based, arm, world, arm-k)
    (i + 1, i // len(ROTATION) + 1, arm, world, i // len(ROTATION) + 1)
    for i, (world, arm) in enumerate(ROTATION * ROUNDS)]
DEFAULT_WORK = _ROOT / "work" / "svcab_experiment"

BUDGET, DEBATE_ROUNDS = plant.BUDGET, plant.DEBATE_ROUNDS
ORDER_TEMPLATE, ORDER_TEMPLATE_SHA256 = plant.ORDER_TEMPLATE, \
    plant.ORDER_TEMPLATE_SHA256
WINDOW = plant.WINDOW

# --------------------------------------------------------- service faces
ACTOR = "svcab-runner"
SERVICE_TIMEOUT_S = 30         # design §6-1: subprocess wall-clock cap
TEAM = {"b": {w: f"svcab_{w}_b" for w in SVCAB_WORLDS}}
#: default roots are a trap (astrolabe store.py L44 / stratum deployment):
#: every call MUST carry an explicit root inside the arm tree (design §3.3).
FORBIDDEN_SERVICE_ROOTS = ("work/astrolabe", "work/stratum")

ARM_DIR = {"a": "a", "b": "b"}


def arm_world_dir(tree: Path, arm: str, world: str) -> Path:
    return Path(tree) / ARM_DIR[arm] / world


def unit_dir(tree: Path, arm: str, world: str, k: int) -> Path:
    return arm_world_dir(tree, arm, world) / f"t{k}"


def arm_registry_path(tree: Path, arm: str, world: str) -> Path:
    """qsa per-arm-per-world registry (design §3.3 F12/R7): sharing one
    registry across arms would cross-contaminate the deflation floors and
    void attribution."""
    return arm_world_dir(tree, arm, world) / "registry.jsonl"


def astrolabe_root(tree: Path, world: str) -> Path:
    return arm_world_dir(tree, "b", world) / "astrolabe"


def stratum_root(tree: Path, world: str) -> Path:
    return arm_world_dir(tree, "b", world) / "stratum" / "registry.git"


def world_of_trial(trial_no: int) -> tuple[str, str, int]:
    for no, rnd, arm, world, k in TRIAL_PLAN:
        if no == trial_no:
            return arm, world, k
    raise KeyError(trial_no)


# ------------------------------------------------ face-11 (Appendix C)
#: harness-authored template sentence — fixed string, single spaces; any
#: change reopens pre-registration. This sentence is the ONLY harness
#: byte in the injected face; node lines are LLM-carried (record-only).
FACE11_TEMPLATE = ("Cross-trial memory for this world (from prior trials "
                   "of this arm):")
FACE11_TOKEN_LIMIT = 600       # design §2.1-5 (audit N3/E#3): chars / 4
FACE11_FIELD_ORDER = ("type", "hypothesis", "verdict", "src_sha256")


def face11_node_line(*, mechanism: str, verdict: str, src_sha256: str) -> str:
    """One canonical-JSON node line (Appendix C). canonical_json sorts
    keys, so the byte form is key-sorted by construction; the field SET
    is pinned by FACE11_FIELD_ORDER (any change = reopen)."""
    obj = {"type": "taboo", "hypothesis": mechanism, "verdict": verdict,
           "src_sha256": src_sha256}
    if tuple(sorted(obj)) != tuple(sorted(FACE11_FIELD_ORDER)):
        raise ValueError("face11 node fields drifted from Appendix C")
    return canonical_json(obj).decode("utf-8")


def face11_segment(nodes: list[dict[str, Any]]) -> tuple[str, list[dict]]:
    """Serialize the injection face: seq ascending, dedup on (type,
    hyp_id) after the cross-asset join, keep-newest truncation at the
    600-token mechanical estimate. Empty graph ⇒ zero bytes (the segment
    string is EMPTY, not a blank line — an empty memory face must not
    itself become a signal)."""
    seen: set[tuple[str, str]] = set()
    ordered: list[dict[str, Any]] = []
    for node in sorted(nodes, key=lambda n: n["seq"]):
        key = (node["type"], node["hyp_id"])
        if key in seen:
            continue
        seen.add(key)
        ordered.append(node)
    dropped: list[dict[str, Any]] = []

    def _render(seq_nodes: list[dict[str, Any]]) -> str:
        if not seq_nodes:
            return ""
        lines = [face11_node_line(mechanism=n["mechanism"],
                                  verdict=n["verdict"],
                                  src_sha256=n["src_sha256"])
                 for n in seq_nodes]
        return FACE11_TEMPLATE + "\n" + "\n".join(lines)

    seg = _render(ordered)
    while seg and len(seg) / 4.0 > FACE11_TOKEN_LIMIT and len(ordered) > 1:
        victim = ordered.pop(0)          # keep seq-max (newest), drop oldest
        dropped.append({"id": victim["id"], "seq": victim["seq"]})
        seg = _render(ordered)
    if seg and len(seg) / 4.0 > FACE11_TOKEN_LIMIT:
        # a single node over the cap cannot be truncated further without
        # rewriting node content (forbidden — §2.1-1): record the face as
        # frozen-empty instead of laundering the bytes.
        dropped.append({"id": ordered[0]["id"], "seq": ordered[0]["seq"]})
        seg = ""
    return seg, dropped


# ------------------------------------------------- astrolabe replay (R2 ②)
AST_STATES = ("active", "refuted", "superseded", "archived")


def replay_astrolabe_events(lines: list[str], team: str) -> dict[str, Any]:
    """Runner-side deterministic replay of astrolabe events.jsonl —
    byte-isomorphic to astrolabe.state.replay for the fields the runner
    consumes (id/type/state/seq/fields/origin). Single-file authority,
    seq == event position; any structural deviation raises (corrupt)."""
    assets: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    for idx, line in enumerate(
            (l for l in lines if l.strip()), start=1):
        event = json.loads(line)
        if event.get("seq") != idx:
            raise ValueError(f"astrolabe events: seq {event.get('seq')} at "
                             f"position {idx} — stream corrupt")
        eteam = event.get("team")
        etype = event.get("type")
        if eteam != team:
            continue                     # foreign keyspaces are invisible
        if etype == "asset_registered":
            payload = event.get("asset") or {}
            aid = payload.get("id")
            if not aid:
                raise ValueError(f"astrolabe events: nameless asset at seq "
                                 f"{idx}")
            if aid in assets:
                raise ValueError(f"astrolabe events: {aid} re-registered "
                                 f"at seq {idx}")
            assets[aid] = {**payload, "state": "active", "seq": idx}
            for edge in event.get("edges") or []:
                edges.append({**edge, "seq": idx})
        elif etype == "state_changed":
            aid = event.get("id")
            asset = assets.get(aid)
            if asset is None:
                raise ValueError(f"astrolabe events: {aid} moved at seq "
                                 f"{idx} before registration")
            edge, target = event.get("edge"), event.get("to")
            legal = {"refute": ("active", "refuted"),
                     "supersede": ("active", "superseded"),
                     "archive": (("active", "refuted", "superseded"),
                                 "archived")}
            if edge not in legal:
                raise ValueError(f"astrolabe events: unknown edge {edge!r} "
                                 f"at seq {idx}")
            froms, to = legal[edge]
            # isomorphism detail: the service replay also refuses a stream
            # whose recorded from-state diverges from the replayed state
            if event.get("from") != asset["state"]:
                raise ValueError(f"astrolabe events: {aid} claims from="
                                 f"{event.get('from')!r} but replay holds "
                                 f"{asset['state']!r} at seq {idx}")
            if asset["state"] not in froms or target != to:
                raise ValueError(f"astrolabe events: illegal {edge} "
                                 f"{asset['state']}→{target} at seq {idx}")
            asset["state"] = target
        else:
            raise ValueError(f"astrolabe events: unknown type {etype!r} at "
                             f"seq {idx}")
    return {"team": team, "assets": assets, "edges": edges}


def active_taboo_view(graph: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {aid: a for aid, a in graph["assets"].items()
            if a.get("type") == "taboo" and a.get("state") == "active"}


def face11_nodes(graph: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """Active taboo assets joined with their hypothesis asset's mechanism
    (design Appendix C F6). Join miss = graph damage ⇒ caller freezes the
    memory face with the verify-fail accounting (§3.1)."""
    nodes: list[dict[str, Any]] = []
    join_fail = False
    for aid, asset in sorted(active_taboo_view(graph).items(),
                             key=lambda kv: kv[1]["seq"]):
        hyp_id = (asset.get("fields") or {}).get("hypothesis")
        hyp = graph["assets"].get(hyp_id or "")
        mechanism = ((hyp or {}).get("fields") or {}).get("mechanism")
        verdict = (asset.get("fields") or {}).get("verdict")
        origin = asset.get("origin") or {}
        src_sha = origin.get("sha256")
        if not hyp_id or hyp is None or mechanism is None \
                or verdict not in ("pass", "fail") or not src_sha:
            join_fail = True
            continue
        nodes.append({"id": aid, "seq": asset["seq"], "type": "taboo",
                      "hyp_id": hyp_id, "mechanism": mechanism,
                      "verdict": verdict, "src_sha256": src_sha})
    return nodes, join_fail


def read_event_lines(path: Path, watermark: int | None = None) -> list[str]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    if watermark is not None:
        lines = lines[:watermark]
    return lines


# -------------------------------------------------- stratum replay (§3.2)
STRAT_TRANSITIONS = {  # edge -> (legal froms, target) — register promotes
    # the implicit draft (machine.py _implicit_draft), i.e. an unknown id
    # first mentioned by register becomes registered.
    "register": (("draft",), "registered"),
    "activate": (("registered",), "active"),
    "deprecate": (("active",), "deprecated"),
    "archive": (("deprecated",), "archived"),
    "quarantine": (("draft", "registered", "active", "deprecated",
                    "archived"), "quarantined"),
}


def replay_stratum_events(lines: list[str], team: str) -> dict[str, Any]:
    """Runner-side replay of stratum events.jsonl for the dedup gate's
    judgment source: registered/active strategy ids per team. Byte
    semantics mirror stratum.machine.replay for the transition subset this
    experiment can ever produce (register/activate; anything else is
    fail-closed)."""
    strategies: dict[str, dict[str, Any]] = {}
    for idx, line in enumerate((l for l in lines if l.strip()), start=1):
        event = json.loads(line)
        if event.get("seq") != idx:
            raise ValueError(f"stratum events: seq drift at {idx}")
        if event.get("team") != team:
            continue
        sid, etype = event.get("strategy_id"), event.get("type")
        st = strategies.get(sid)
        if etype not in STRAT_TRANSITIONS:
            raise ValueError(f"stratum events: unknown edge {etype!r} at "
                             f"seq {idx} — fail-closed")
        froms, to = STRAT_TRANSITIONS[etype]
        current = st["state"] if st else "draft"
        if current not in froms:
            raise ValueError(f"stratum events: illegal {etype} from "
                             f"{current!r} at seq {idx}")
        if st is None:
            st = strategies[sid] = {"strategy_id": sid, "state": "draft",
                                    "seq": idx}
        st["state"] = to
    return {"team": team, "strategies": strategies}


def strategy_id_of(code_sha256: str) -> str:
    """Design §3.2 F5: ``"f" + sha[:63]`` — always matches stratum's
    ``^[a-z][a-z0-9_-]{0,63}$`` (a bare 64-hex id is only sometimes
    shaped; the f-prefix + 63 chars is always shaped and is 64 chars)."""
    sid = "f" + code_sha256[:63]
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", sid):
        raise ValueError(f"strategy_id mapping broke shape for {code_sha256}")
    return sid


# ------------------------------------------------------ service bridge
def _svc_run(cmd: list[str], *, what: str) -> dict[str, Any]:
    """Subprocess seam (SERVICES card §4-4): timeout 30s, exit codes
    0/1/2; stdout = canonical JSON; refusals carry a what+how message on
    stderr. The command line is asserted to carry an explicit storage
    root that is NEVER one of the services' default roots (work/astrolabe
    / work/stratum) — default roots are an assembly violation. Scratch
    fixtures may pin tempfile roots; the live tree always pins roots
    inside itself."""
    joined = " ".join(cmd)
    roots: list[str] = []
    for flag in ("--store", "--registry"):
        m = re.search(flag + r" (\S+)", joined)
        if m:
            roots.append(m.group(1).rstrip("/"))
    if not roots:
        raise SystemExit(f"service bridge violation: call without an "
                         f"explicit --store/--registry root: {joined}")
    for root in roots:
        if root == FORBIDDEN_SERVICE_ROOTS[0] or \
                root.startswith(FORBIDDEN_SERVICE_ROOTS[0] + "/") or \
                root == FORBIDDEN_SERVICE_ROOTS[1] or \
                root.startswith(FORBIDDEN_SERVICE_ROOTS[1] + "/"):
            raise SystemExit(f"service bridge violation: call pins a "
                             f"forbidden default root ({root}): {joined}")
    proc = subprocess.run(cmd, cwd=str(_ROOT), capture_output=True,
                          text=True, encoding="utf-8",
                          timeout=SERVICE_TIMEOUT_S)
    if proc.returncode == 0:
        try:
            return json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError as exc:
            raise SystemExit(f"{what}: stdout was not canonical JSON "
                             f"({exc}): {proc.stdout[:200]!r}") from exc
    detail = (proc.stderr or proc.stdout).strip().splitlines()
    raise ServiceError(f"{what}: exit {proc.returncode}: "
                       f"{detail[0] if detail else '(no message)'}",
                       exit_code=proc.returncode, output=proc.stderr)


class ServiceError(RuntimeError):
    def __init__(self, message: str, *, exit_code: int,
                 output: str = "") -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.output = output


def svc_ingest_cards(store: Path, team: str, source_glob: str) -> dict:
    return _svc_run([sys.executable, "-m", "astrolabe",
                     "--store", str(store), "--team", team,
                     "--actor", ACTOR,
                     "ingest", "--source-glob", source_glob],
                    what=f"astrolabe ingest {source_glob}")


def svc_astrolabe_verify(store: Path) -> dict:
    return _svc_run([sys.executable, "-m", "astrolabe",
                     "--store", str(store), "verify"],
                    what="astrolabe verify")


def svc_astrolabe_search(store: Path, team: str, *, type_: str,
                         state: str) -> dict:
    return _svc_run([sys.executable, "-m", "astrolabe",
                     "--store", str(store), "--team", team,
                     "search", "--type", type_, "--state", state],
                    what="astrolabe search")


def svc_stratum_register(registry: Path, team: str, sid: str,
                         note: str) -> dict:
    return _svc_run([sys.executable, "-m", "stratum",
                     "--registry", str(registry), "--team", team,
                     "--actor", ACTOR, "register", sid, "--note", note],
                    what=f"stratum register {sid}")


def svc_stratum_activate(registry: Path, team: str, sid: str,
                         evidence: dict) -> dict:
    return _svc_run([sys.executable, "-m", "stratum",
                     "--registry", str(registry), "--team", team,
                     "--actor", ACTOR, "activate", sid,
                     "--evidence", json.dumps(evidence, sort_keys=True)],
                    what=f"stratum activate {sid}")


def svc_stratum_verify(registry: Path) -> dict:
    return _svc_run([sys.executable, "-m", "stratum",
                     "--registry", str(registry), "verify"],
                    what="stratum verify")


def svc_stratum_list(registry: Path, team: str) -> dict:
    return _svc_run([sys.executable, "-m", "stratum",
                     "--registry", str(registry), "--team", team, "list"],
                    what="stratum list")


def evidence_pin(rel_card_path: str) -> dict:
    """SERVICES card §5.2-3 evidence object — four REQUIRED fields
    (evidence.py L32); machine_verified tier re-computes the sha."""
    return {"uri": f"{EXPERIMENT_ID}/w",
            "path": rel_card_path,
            "sha256": sha256_file(_ROOT / rel_card_path),
            "check_level": "machine_verified"}


# ------------------------------------------------------- dedup gate (§3.2)
def dedup_gate_factory(*, tree: Path, world: str,
                       stratum_watermark: int,
                       astrolabe_watermark: int,
                       ledger: list[dict] | None = None) -> Any:
    """The B-arm hook closure: judgment source = this arm/world's own
    registries ONLY (positive: Stratum registered/active; negative:
    Astrolabe active taboo), read in-process from the event files cut at
    the recorded watermarks — zero LLM, zero network, zero extra service
    subprocess per candidate (note ①: the replay orientation)."""
    strat_lines = read_event_lines(stratum_root(tree, world) /
                                   "events" / "events.jsonl",
                                   stratum_watermark)
    strat = replay_stratum_events(strat_lines, TEAM["b"][world])
    registered = {sid for sid, st in strat["strategies"].items()
                  if st["state"] in ("registered", "active")}
    astro_lines = read_event_lines(astrolabe_root(tree, world) /
                                   "events.jsonl", astrolabe_watermark)
    graph = replay_astrolabe_events(astro_lines, TEAM["b"][world])
    nodes, join_fail = face11_nodes(graph)
    if join_fail:
        raise SystemExit("dedup gate: astrolabe graph join failure — "
                         "refusing to decide skips on a damaged graph")
    taboo_codes = taboo_code_index(tree, world, nodes)

    def gate(code_sha256: str) -> dict | None:
        sid = strategy_id_of(code_sha256)
        if sid in registered:
            decision = {"source": "stratum_registered",
                        "strategy_id": sid}
        elif code_sha256 in taboo_codes:
            decision = {"source": "astrolabe_taboo",
                        "strategy_id": None}
        else:
            return None
        if ledger is not None:
            ledger.append({"factor_code_sha256": code_sha256, **decision})
        return decision

    return gate


def taboo_code_index(tree: Path, world: str,
                     nodes: list[dict[str, Any]]) -> set[str]:
    """Negative-knowledge codes: each active taboo node pins its source
    E card by file sha (origin.sha256); the E card carries
    factor_code_sha256. The card files are read-only inputs here."""
    wanted = {n["src_sha256"] for n in nodes}
    if not wanted:
        return set()
    codes: set[str] = set()
    base = arm_world_dir(tree, "b", world)
    for card in sorted(base.glob("t*/cards/E-*.json")):
        digest = sha256_file(card)
        if digest not in wanted:
            continue
        data = json.loads(card.read_text(encoding="utf-8"))
        code_sha = data.get("factor_code_sha256")
        if code_sha:
            codes.add(code_sha)
    return codes


# -------------------------------------------------- transport health (§6)
def transport_health_path(work: Path) -> Path:
    return plant.transport_health_path(work)


def append_transport_health(work: Path, row: dict[str, Any]) -> None:
    plant._append_transport_health(work, row)


def transport_health_seal(work: Path) -> dict | None:
    return plant.transport_health_seal(work)


def health_ping(env: dict[str, str], *, phase: str, work: Path,
                note: str) -> dict[str, Any]:
    """Chat-lane probe (design §6-4): a small billed completion that
    represents the generation path (a /health process check does not).
    The ping is bookkeeping: it enters the OUTSIDE-tree ledger and the
    manifest transport account — never any unit run log — and is never a
    reason to drop or exempt a data point."""
    started = time.monotonic()
    ok, error, tokens = True, None, {}
    try:
        client = OpenAICompatLLM(model=env["QSA_LLM_MODEL"],
                                 base_url=env["QSA_LLM_BASE_URL"],
                                 api_key=env["QSA_LLM_API_KEY"],
                                 layer="fast", run_log=None)
        client.complete("You are a health probe.",
                        "Reply with the single word: ok.")
        usage = client.last_usage or {}
        tokens = {k: usage.get(k) for k in
                  ("prompt_tokens", "completion_tokens", "total_tokens")}
    except Exception as exc:  # noqa: BLE001 — the probe records, never dies
        ok, error = False, f"{type(exc).__name__}: {exc}"
    row = {"phase": phase, "event": "health_ping", "where": note,
           "ok": ok, "latency_s": round(time.monotonic() - started, 3),
           "tokens": tokens}
    if error:
        row["error"] = error[:200]
    append_transport_health(work, row)
    return row


def congestion_predicate(pings: list[dict[str, Any]]) -> dict[str, Any]:
    """Pre-registered numeric thresholds (design §6-5, v1.3 N4): a
    startup window is congested iff the adjacent 2 pings BOTH failed, or
    the window's ping-latency p95 > 90 s (FAST_TIMEOUT_S line; with fewer
    than 5 samples p95 degrades to near-max)."""
    lats = [p["latency_s"] for p in pings if p.get("ok")]
    fails = [p for p in pings if not p.get("ok")]
    consecutive_fails = len(fails) >= 2 and fails[-1] is pings[-1] \
        and fails[-2] is pings[-2]
    p95 = (sorted(lats)[int(math.ceil(0.95 * len(lats))) - 1]
           if lats else None)
    over = p95 is not None and p95 > 90.0
    return {"p95_latency_s": p95, "consecutive_fail_tail": consecutive_fails,
            "p95_over_90s": over, "samples": len(pings),
            "congested": bool(consecutive_fails or over)}


def pooled_two_proportion_z(x_a: int, n_a: int, x_b: int,
                            n_b: int) -> float | None:
    """Design §5.1 item 8 (v1.3 N1): pooled two-proportion z on the
    round-paired transport failure rates; undefined denominators ⇒ None
    (no signal, never a trigger)."""
    if n_a <= 0 or n_b <= 0:
        return None
    p_hat = (x_a + x_b) / (n_a + n_b)
    if p_hat <= 0.0 or p_hat >= 1.0:
        return None
    se = math.sqrt(p_hat * (1 - p_hat) * (1 / n_a + 1 / n_b))
    if se <= 0:
        return None
    return (x_a / n_a - x_b / n_b) / se


Z_BAND = 2.0


def round_transport_pairs(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-round (A_i, B_i) transport accounting + the pooled z statistic
    (design §5.1 item 8 / §6-7). |z| > 2 ⇒ that round is flagged
    transport-confounded (report + escalate; never drop data)."""
    rounds: dict[int, dict[str, dict[str, int]]] = {}
    for row in summary["rows"]:
        r = rounds.setdefault(row["round"], {})
        side = r.setdefault(row["arm"], {"attempts": 0, "tombstones": 0})
        um = row["unit_metrics"]
        side["attempts"] += um["run_log_entries"]
        side["tombstones"] += um["run_log_entries_transport_errors"]
    out: list[dict[str, Any]] = []
    for rnd in sorted(rounds):
        a = rounds[rnd].get("a", {"attempts": 0, "tombstones": 0})
        b = rounds[rnd].get("b", {"attempts": 0, "tombstones": 0})
        z = pooled_two_proportion_z(a["tombstones"], a["attempts"],
                                    b["tombstones"], b["attempts"])
        out.append({"round": rnd, "a_attempts": a["attempts"],
                    "a_tombstones": a["tombstones"],
                    "b_attempts": b["attempts"],
                    "b_tombstones": b["tombstones"],
                    "pooled_z": round(z, 4) if z is not None else None,
                    "transport_confounded": bool(z is not None
                                                 and abs(z) > Z_BAND)})
    return out


# ------------------------------------------------------------- pw0
def svc_worlds_meta(work: Path) -> dict[str, Any]:
    return {w: {
        "family": plant.world_family(w),
        "snapshot_dir": str(plant.world_snapshot_dir(work, w).relative_to(work)),
        "seed": plant.PRE_REGISTERED_WORLDS[w]["seed"],
        "plant": plant.PRE_REGISTERED_WORLDS[w]["plant"],
        "manifest_hash": plant.PRE_REGISTERED_WORLDS[w]["manifest_hash"],
        "ref_ic": plant.PRE_REGISTERED_WORLDS[w]["ref_ic"],
        "window": WINDOW, "tickers": plant.TICKERS, "days": plant.DAYS,
        "budget": BUDGET, "debate_rounds": DEBATE_ROUNDS,
        "roles": list(DEFAULT_ROLES),
        "registries": {arm: str(arm_registry_path(work, arm, w)
                                .relative_to(work)) for arm in ARMS},
    } for w in SVCAB_WORLDS}


FIXTURE_CARDS: dict[str, str] = {
    # H + E(fail) + E(pass): the distillation mapping's three live faces
    "H-9101.json": json.dumps({
        "schema": "hypothesis", "hyp_id": "H-9101",
        "mechanism": "fixture mechanism alpha",
        "falsifiable_condition": "mean rank IC <= 0",
        "window": WINDOW, "family": "fixture", "status": "registered",
        "created_at": "2024-05-06"}, sort_keys=True),
    "H-9102.json": json.dumps({
        "schema": "hypothesis", "hyp_id": "H-9102",
        "mechanism": "fixture mechanism beta",
        "falsifiable_condition": "mean rank IC <= 0",
        "window": WINDOW, "family": "fixture", "status": "registered",
        "created_at": "2024-05-06"}, sort_keys=True),
    "E-9101.json": json.dumps({
        "schema": "experiment_result", "exp_id": "E-9101",
        "hyp_id": "H-9101", "window": WINDOW,
        "snapshot_hash": plant.PRE_REGISTERED_WORLDS["w0"]["manifest_hash"],
        "engine": "engine.v20260727", "metrics": {"rankic_mean": -0.01},
        "settled_at": "2024-05-06", "verdict": "fail",
        "factor_code_sha256":
            "aa" * 32}, sort_keys=True),
    "E-9102.json": json.dumps({
        "schema": "experiment_result", "exp_id": "E-9102",
        "hyp_id": "H-9102", "window": WINDOW,
        "snapshot_hash": plant.PRE_REGISTERED_WORLDS["w0"]["manifest_hash"],
        "engine": "engine.v20260727", "metrics": {"rankic_mean": 0.05},
        "settled_at": "2024-05-06", "verdict": "pass",
        "factor_code_sha256":
            "bb" * 32}, sort_keys=True),
}


def svc_fixture(tree: Path) -> dict[str, Any]:
    """pw0 service health gate (SERVICES card §6 faces, offline): the
    subprocess CLI contract, the state machines, isolation, and the
    refusal paths — a service must survive all of these before pw2."""
    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail[:200]})

    with tempfile_ctx("svcab-fixture-") as tmp:
        tmp = Path(tmp)
        # -- astrolabe: ingest → verify → search → refute → verify.
        # Scratch stores pin tempfile roots (absolute paths are fine for
        # a store that is sealed nowhere; the LIVE tree pins its roots
        # inside itself — enforced by _svc_isolation_scan).
        store = tmp / "astrolabe"
        cards = tmp / "cards"; cards.mkdir()
        for name, body in FIXTURE_CARDS.items():
            (cards / name).write_text(body + "\n", encoding="utf-8")
        ing = svc_ingest_cards(store, "fixture_team",
                               str(cards / "*.json"))
        record("astrolabe.ingest.maps_three_types",
               ing.get("assets_registered") == 4, json.dumps(ing))
        verify_out = svc_astrolabe_verify(store)
        record("astrolabe.verify.green",
               verify_out.get("status") == "GREEN", json.dumps(verify_out))
        hits = svc_astrolabe_search(store, "fixture_team",
                                    type_="taboo",
                                    state="active").get("hits", [])
        record("astrolabe.search.taboo_active", len(hits) == 1,
               json.dumps(hits))
        graph = replay_astrolabe_events(
            read_event_lines(store / "events.jsonl"), "fixture_team")
        record("replayer.isomorphic_taboo_view",
               {i: a["state"] for i, a in graph["assets"].items()
                if a["type"] == "taboo"} ==
               {h["id"]: h["state"] for h in hits},
               "runner replay vs CLI search must agree")
        record("astrolabe.isolation.cross_team_zero",
               svc_astrolabe_search(store, "other_team", type_="taboo",
                                    state="active").get("hit_count") == 0,
               "AST-4: foreign team must see nothing")
        refute = _svc_run([sys.executable, "-m", "astrolabe",
                           "--store", str(store), "--team", "fixture_team",
                           "--actor", ACTOR, "refute", "--id", "E-9101",
                           "--note", "fixture refute"], what="refute")
        record("astrolabe.refute.active_to_refuted",
               refute.get("to") == "refuted", json.dumps(refute))
        # ghost pin (AST-2): change a pinned source under verify
        (cards / "E-9101.json").write_text(
            FIXTURE_CARDS["E-9101.json"] + "\n# tampered\n",
            encoding="utf-8")
        try:
            svc_astrolabe_verify(store)
            record("astrolabe.verify.ghost_pin_fails", False,
                   "verify passed over a mutated pinned source")
        except ServiceError as exc:
            record("astrolabe.verify.ghost_pin_fails",
                   exc.exit_code == 2, str(exc))
        # write without --actor is a usage error (exit 1, audit F3)
        proc = subprocess.run(
            [sys.executable, "-m", "astrolabe", "--store", str(store),
             "--team", "fixture_team", "add", "--id", "X-1",
             "--type", "goal", "--fields", "{}"],
            cwd=str(_ROOT), capture_output=True, text=True)
        record("astrolabe.missing_actor_is_usage_error",
               proc.returncode == 1, proc.stderr.strip()[:120])

        # -- stratum: register/activate contract + evidence gate
        registry = tmp / "stratum" / "registry.git"
        sid = strategy_id_of("cc" * 32)
        note = "svcab fixture register"
        svc_stratum_register(registry, "fixture_team", sid, note)
        states = replay_stratum_events(
            read_event_lines(registry / "events" / "events.jsonl"),
            "fixture_team")["strategies"]
        record("stratum.replay.register_state",
               states.get(sid, {}).get("state") == "registered",
               json.dumps(states))
        listed = svc_stratum_list(registry, "fixture_team")
        record("stratum.replay_matches_list",
               {s["strategy_id"]: s["state"] for s in listed.get(
                   "strategies", [])} ==
               {k: v["state"] for k, v in states.items()},
               json.dumps(listed)[:160])
        # missing --note is a mechanism refusal (exit 2, audit F5)
        proc = subprocess.run(
            [sys.executable, "-m", "stratum", "--registry", str(registry),
             "--team", "fixture_team", "--actor", ACTOR, "register",
             strategy_id_of("dd" * 32)],
            cwd=str(_ROOT), capture_output=True, text=True)
        record("stratum.register_missing_note_exit2",
               proc.returncode == 2, proc.stderr.strip()[:120])
        # activate demands the four-field evidence object (absolute
        # scratch path — the pin is judged by bytes, not location)
        svc_stratum_activate(registry, "fixture_team", sid,
                             evidence_pin(str(cards / "E-9102.json")))
        states = replay_stratum_events(
            read_event_lines(registry / "events" / "events.jsonl"),
            "fixture_team")["strategies"]
        record("stratum.activate_with_pinned_evidence",
               states.get(sid, {}).get("state") == "active",
               json.dumps(states))
        verify_out = svc_stratum_verify(registry)
        record("stratum.verify.green",
               verify_out.get("status") == "GREEN",
               json.dumps(verify_out)[:160])
        # id-shape property: the mapping is always well-formed (F5)
        record("strategy_id.shape_property",
               all(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}",
                                strategy_id_of(f"{i:064x}"))
                   for i in range(256)),
               "f + sha[:63] over 256 samples")

    failed = [c for c in checks if not c["ok"]]
    report = {"phase": "pw0", "fixture": "services", "checks": checks,
              "verdict": "pass" if not failed else "fail",
              "failed": [c["check"] for c in failed]}
    _write_json(tree / "svc_fixture.json", report)
    if failed:
        raise SystemExit("pw0: service fixture FAILED — live is refused: "
                         + " | ".join(c["check"] for c in failed))
    print(f"[pw0] service fixture PASS ({len(checks)} checks)")
    return report


def replay_isomorphism_fixture(tree: Path) -> dict[str, Any]:
    """pw0 R2封口: for one real service store, the runner replayer's view
    must equal the service's own derived graph bytes (graph.json), and a
    hand-corrupted stream must fail BOTH faces."""
    with tempfile_ctx("svcab-replayfix-") as tmp:
        tmp = Path(tmp)
        store = tmp / "astrolabe"
        cards = tmp / "cards"; cards.mkdir()
        for name, body in FIXTURE_CARDS.items():
            (cards / name).write_text(body + "\n", encoding="utf-8")
        svc_ingest_cards(store, "iso_team", str(cards / "*.json"))
        team_graph = replay_astrolabe_events(
            read_event_lines(store / "events.jsonl"), "iso_team")
        official = json.loads(
            (store / "graph.json").read_text(encoding="utf-8"))[
            "teams"]["iso_team"]
        mine = {aid: {"type": a["type"], "state": a["state"],
                      "seq": a["seq"],
                      "fields": a.get("fields"),
                      "origin": a.get("origin")}
                for aid, a in team_graph["assets"].items()}
        theirs = {aid: {"type": a["type"], "state": a["state"],
                        "seq": a["seq"], "fields": a.get("fields"),
                        "origin": a.get("origin")}
                  for aid, a in official["assets"].items()}
        byte_ok = (canonical_json(mine) == canonical_json(theirs))
        # corruption must be refused by the replayer (state before type)
        lines = read_event_lines(store / "events.jsonl")
        broken = [canonical_json({**json.loads(lines[0]),
                                  "type": "state_changed"}).decode("utf-8")]
        try:
            replay_astrolabe_events(broken, "iso_team")
            corrupt_refused = False
        except ValueError:
            corrupt_refused = True
    report = {"phase": "pw0", "fixture": "replay_isomorphism",
              "bytes_equal": byte_ok, "corrupt_stream_refused":
                  corrupt_refused,
              "assets_compared": len(mine),
              "verdict": "pass" if byte_ok and corrupt_refused else "fail"}
    _write_json(tree / "replay_fixture.json", report)
    if report["verdict"] != "pass":
        raise SystemExit("pw0: replayer isomorphism FAILED — "
                         + json.dumps(report))
    print(f"[pw0] replayer isomorphism PASS ({len(mine)} assets)")
    return report


def phase_pw0(work: Path) -> dict[str, Any]:
    """pw0 — worlds + positive control (PLANT machinery, fresh tree) +
    service fixture + replayer isomorphism. pc.json exists ONLY if every
    gate passed; failures exit non-zero BEFORE it is written."""
    work = Path(work)
    fingerprints = {w: plant._build_or_verify_world(work, w)
                    for w in SVCAB_WORLDS}
    zero_check = plant._w0_equivalence_check(work)
    per_world: dict[str, Any] = {}
    failures: list[str] = []
    for w in SVCAB_WORLDS:
        spec = plant.PRE_REGISTERED_WORLDS[w]
        m = plant.pc_metrics(plant.world_snapshot_dir(work, w))
        ok, reasons = plant.pc_gate(m, spec["plant"])
        if m["rankic_mean"] != spec["ref_ic"]:
            ok = False
            reasons.append(f"ref_ic drift: rebuilt {m['rankic_mean']} != "
                           f"sealed {spec['ref_ic']}")
        per_world[w] = {"plant": spec["plant"],
                        "manifest_hash": fingerprints[w]["manifest_hash"],
                        "ref_ic": m["rankic_mean"], "metrics": m,
                        "gate_ok": ok, "gate_reasons": reasons}
        if not ok:
            failures.append(f"{w}: {'; '.join(reasons)}")
    if failures:
        raise SystemExit("pw0: positive control FAILED — live is refused: "
                         + " | ".join(failures))
    fixture = svc_fixture(work)
    isofix = replay_isomorphism_fixture(work)
    worlds_json = svc_worlds_meta(work)
    _write_json(work / "worlds.json", {"worlds": worlds_json})
    pc = {
        "phase": "pw0", "experiment": EXPERIMENT_ID,
        "engine": plant.engine.EVAL_ID, "window": WINDOW,
        "gates": {"band": list(plant.PC_BAND),
                  "tstat_min": plant.PC_TSTAT_MIN,
                  "coverage_min": plant.PC_COVERAGE_MIN,
                  "null_ic_bar": plant.NULL_IC_BAR},
        "worlds": per_world, "w0_equivalence": zero_check,
        "service_fixture_verdict": fixture["verdict"],
        "replay_isomorphism_verdict": isofix["verdict"],
        "order_template_sha256": ORDER_TEMPLATE_SHA256,
        "verdict": "pass",
    }
    _write_json(work / "pc.json", pc)
    print("[pw0] worlds sealed + positive control PASS ("
          + ", ".join(f"{w}={per_world[w]['ref_ic']}" for w in SVCAB_WORLDS)
          + ")")
    return pc


# ------------------------------------------------------------- pw1
def probe_call1(work: Path, world: str, *, order_text: str,
                tag: str) -> str:
    """ScriptedLLM dry run (budget=1): return the call-1 prompt hash for
    one (arm-face, world) assembly. The queue dies at the factor call,
    which never touches call-1."""
    with tempfile_ctx(f"svcab-call1-{tag}-") as td:
        unit = Path(td) / plant.world_family(world)
        llm = ScriptedLLM([plant._DRY_RUN_HYPOTHESIS],
                          run_log=unit / "run_log.jsonl")
        run_order(unit, plant.world_snapshot_dir(work, world), order_text,
                  llm, budget=1, family=plant.world_family(world),
                  roles=DEFAULT_ROLES, debate_rounds=DEBATE_ROUNDS,
                  verbose=False)
        entries = [json.loads(line) for line in
                   (unit / "run_log.jsonl").read_text(encoding="utf-8")
                   .splitlines() if line.strip()]
        if not entries:
            raise SystemExit(f"pw1: {tag} dry run produced no run log")
        return entries[0]["prompt_sha256"]


def dedup_controls(tree: Path) -> dict[str, Any]:
    """pw1 dedup positive/negative controls (design §5.1 item 6): the
    gate must skip on BOTH judgment sources and pass unknown codes.
    (a) registered path — a pre-registered constant code in a scratch
    Stratum registry; (b) taboo path — an active taboo node in a
    calibration Astrolabe graph whose source E card pins the same code;
    (c) negative — an unregistered code passes. Live arms are never
    injected (the controls live in scratch trees)."""
    results: dict[str, Any] = {}
    with tempfile_ctx("svcab-dedupctl-") as tmp:
        tmp = Path(tmp)
        reg_sha = "11" * 32
        taboo_sha = "22" * 32
        unknown_sha = "33" * 32
        # (a) registered path
        registry = tmp / "stratum" / "registry.git"
        svc_stratum_register(registry, "ctl_team",
                             strategy_id_of(reg_sha),
                             "svcab fixture dedup control")
        strat = replay_stratum_events(
            read_event_lines(registry / "events" / "events.jsonl"),
            "ctl_team")
        registered = {s for s, st in strat["strategies"].items()
                      if st["state"] in ("registered", "active")}
        hit_a = strategy_id_of(reg_sha) in registered
        miss_a = strategy_id_of(unknown_sha) not in registered
        # (b) taboo path: a real store with one active taboo whose E card
        # carries factor_code_sha256 == taboo_sha. The H card MUST be
        # ingested too: the face-11 join needs the taboo's hypothesis
        # asset, and the contradicts edge needs both endpoints (verify's
        # edge-reference check).
        store = tmp / "astrolabe"
        cards = tmp / "cards"; cards.mkdir()
        ecard = json.dumps({
            "schema": "experiment_result", "exp_id": "E-9201",
            "hyp_id": "H-9201", "window": WINDOW,
            "snapshot_hash":
                plant.PRE_REGISTERED_WORLDS["w0"]["manifest_hash"],
            "engine": "engine.v20260727", "metrics": {"rankic_mean": -0.01},
            "settled_at": "2024-05-06", "verdict": "fail",
            "factor_code_sha256": taboo_sha}, sort_keys=True)
        hcard = json.dumps({
            "schema": "hypothesis", "hyp_id": "H-9201",
            "mechanism": "control-taboo mechanism (fixture only)",
            "falsifiable_condition": "mean rank IC <= 0",
            "window": WINDOW, "family": "fixture", "status": "registered",
            "created_at": "2024-05-06"}, sort_keys=True)
        (cards / "H-9201.json").write_text(hcard + "\n", encoding="utf-8")
        (cards / "E-9201.json").write_text(ecard + "\n", encoding="utf-8")
        svc_ingest_cards(store, "ctl_team", str(cards / "*.json"))
        graph = replay_astrolabe_events(
            read_event_lines(store / "events.jsonl"), "ctl_team")
        nodes, join_fail = face11_nodes(graph)
        # the taboo E card must be findable by file sha for the code index
        ctl_tree = tmp / "tree"; (ctl_tree / "b" / "ctlw").mkdir(parents=True)
        card_dir = ctl_tree / "b" / "ctlw" / "t1" / "cards"
        card_dir.mkdir(parents=True)
        (card_dir / "E-9201.json").write_text(ecard + "\n", encoding="utf-8")
        codes = taboo_code_index(ctl_tree, "ctlw", nodes)
        hit_b = taboo_sha in codes and not join_fail
        # (c) negative control runs through the REAL factory shape
        results = {
            "registered_path_hit": bool(hit_a),
            "registered_negative_pass": bool(miss_a),
            "taboo_path_hit": bool(hit_b),
            "taboo_join_clean": bool(not join_fail),
            "dedup_positive_control_hit": bool(hit_a and hit_b
                                               and miss_a),
        }
    return results


def phase_pw1(work: Path) -> dict[str, Any]:
    """pw1 — preflight: harness faces, C1 call-1 probes, face11
    serialization fixtures, dedup controls, and a scripted rehearsal of
    the live machinery (A k=1 + B k=1..2 with real service stores)
    audited by the pw3 machinery inside ``rehearsal/``."""
    work = Path(work)
    violations: list[str] = []
    require_worlds(work)

    # 1) every harness-authored face banned-term clean (incl. Appendix C
    #    template sentence and the stratum note template)
    note_sample = f"svcab distill E0001 trial{1} w0 verdict=pass sha=" \
                  f"{plant.ORDER_TEMPLATE_SHA256[:12]}"
    faces = {**plant.HARNESS_FACES,
             "face11_template": FACE11_TEMPLATE,
             "stratum_note_template": note_sample,
             "evidence_uri": f"{EXPERIMENT_ID}/w"}
    face_report = {name: plant.scan_text(text)
                   for name, text in faces.items()}
    for name, hits in face_report.items():
        if hits["banned_terms"] or hits["strength_literals"]:
            violations.append(f"harness face {name}: {hits}")

    # 2) C1 probes: A == B at trial 1 (empty graph ⇒ zero-byte face11),
    #    cross-world, and the injection must actually move the prompt
    probes: dict[str, str] = {}
    for w in SVCAB_WORLDS:
        probes[f"a_{w}"] = probe_call1(work, w, order_text=ORDER_TEMPLATE,
                                       tag=f"a-{w}")
        probes[f"b_{w}"] = probe_call1(work, w, order_text=ORDER_TEMPLATE,
                                       tag=f"b-{w}")
        fake_seg = FACE11_TEMPLATE + "\n" + face11_node_line(
            mechanism="fixture-only probe node (never enters live trees)",
            verdict="fail", src_sha256="44" * 32)
        probes[f"b_inj_{w}"] = probe_call1(
            work, w, order_text=svc_order_text({"seg": fake_seg}),
            tag=f"b-inj-{w}")
    base_shas = {probes[f"{arm}_{w}"] for arm in ARMS for w in SVCAB_WORLDS}
    inj_shas = {probes[f"b_inj_{w}"] for w in SVCAB_WORLDS}
    c1_equal = len(base_shas) == 1
    injected_differs = not (inj_shas & base_shas) and len(inj_shas) == 1
    if not c1_equal:
        violations.append(f"call-1 hashes differ across arms/worlds: "
                          f"{base_shas}")
    if not injected_differs:
        violations.append("face11 injection did not move the call-1 "
                          "prompt — the injection path is dead")
    for key, sha in probes.items():
        if key.startswith(("a_", "b_")) and \
                (plant.scan_text(ORDER_TEMPLATE)["banned_terms"]
                 or plant.scan_text(ORDER_TEMPLATE)["strength_literals"]):
            violations.append(f"call-1 base face {key}: template unclean")
    expected_call1 = sorted(base_shas)[0] if c1_equal else None

    # 3) face11 serialization fixtures
    face11_fix = face11_fixtures()
    violations.extend(face11_fix["violations"])

    # 4) dedup positive/negative controls (three paths)
    dedup = dedup_controls(work)
    if not dedup["dedup_positive_control_hit"]:
        violations.append("dedup positive control FAILED: "
                          + json.dumps(dedup))

    # 5) scripted rehearsal: A k=1 + B k=1,2 through the live machinery
    rehearsal = work / "rehearsal"
    if rehearsal.exists():
        raise SystemExit(f"pw1: {rehearsal} already exists — the rehearsal "
                         "needs a fresh tree (determinism)")
    plan = [(1, 1, "a", "w0", 1), (2, 1, "b", "w0", 1),
            (3, 2, "b", "w0", 2), (4, 2, "a", "w2", 1),
            (5, 2, "b", "w2", 1)]
    summary = run_trials(work, rehearsal, plan=plan, mode="scripted",
                         budget=1)
    _write_json(rehearsal / "pw2_summary.json", summary, indent=2)
    sealed = audit_and_seal(rehearsal, rehearsal, summary,
                            planned_events=None, expect_caps=False,
                            world_base=work, preflight_overrides={
                                "expected_call1_sha256": expected_call1,
                                "dedup_positive_control_hit":
                                    dedup["dedup_positive_control_hit"]})
    purity = sealed["purity"]
    if purity["verdict"] == "violation":
        violations.extend(f"rehearsal: {v}"
                          for v in purity["violations"][:8])
    # The rehearsal is the machinery proof: ANY warning face (verify_fail
    # / distill_fail / confounded transport) fails the OFFLINE gate — the
    # clean-with-warnings downgrade semantics exist for live environmental
    # facts, never for the rehearsal tree.
    for w in purity.get("warnings") or []:
        violations.append(f"rehearsal warning: {w}")
    if not (purity.get("deflation_cross_contamination") or {}).get("clean"):
        violations.append("rehearsal deflation cross-contamination "
                          "assertion failed")
    rehearsal_bench = sealed["metrics"]["verdict"]

    preflight = {
        "phase": "pw1", "experiment": EXPERIMENT_ID,
        "face_scan": {"clean": not any(v.startswith("harness face")
                                       for v in violations),
                      "faces": face_report},
        "call1_sha_probes": probes,
        "expected_call1_sha256": expected_call1,
        "call1_equal_across_arms_and_worlds": c1_equal,
        "face11_injection_moves_prompt": injected_differs,
        "face11_fixtures": face11_fix["report"],
        "dedup_controls": dedup,
        "z_calibrator": {
            "plant_anchor_z": pooled_two_proportion_z(7, 30, 2, 30),
            "constructed_trigger_z": pooled_two_proportion_z(25, 30, 2, 30),
            "band": Z_BAND},
        "rehearsal": {"purity_verdict": purity["verdict"],
                      "bench": rehearsal_bench,
                      "units": len(purity["units"]),
                      "warnings": purity.get("warnings") or [],
                      "verify_fail_trials":
                          purity.get("verify_fail_trials") or [],
                      "distill_fail_trials":
                          purity.get("distill_fail_trials") or [],
                      "deflation_cross_contamination_clean": bool(
                          (purity.get("deflation_cross_contamination")
                           or {}).get("clean"))},
        "violations": violations,
        "verdict": "pass" if not violations else "violation",
    }
    _write_json(work / "preflight.json", preflight)
    if violations:
        raise SystemExit("pw1: purity preflight FAILED: "
                         + " | ".join(violations[:8]))
    print(f"[pw1] preflight PASS (call-1 {str(expected_call1)[:12]}…, "
          f"dedup controls hit, rehearsal bench {rehearsal_bench})")
    return preflight


def face11_fixtures() -> dict[str, Any]:
    """Appendix B fixtures for the injection face: serialization
    determinism, seq order + dedup key, keep-newest truncation, template
    poison negative, assembler-rewrite negative, recorder positive
    control."""
    violations: list[str] = []
    report: dict[str, Any] = {}

    def node(seq: int, hyp: str, mech: str, sha: str) -> dict:
        return {"id": f"E-{seq:04d}", "seq": seq, "type": "taboo",
                "hyp_id": hyp, "mechanism": mech, "verdict": "fail",
                "src_sha256": sha}

    nodes = [node(3, "H-0002", "mechanism two", "55" * 32),
             node(1, "H-0001", "mechanism one", "66" * 32),
             node(5, "H-0001", "mechanism one (dup hyp)", "77" * 32)]
    seg1, dropped1 = face11_segment(nodes)
    seg2, dropped2 = face11_segment(list(reversed(nodes)))
    if seg1 != seg2:
        violations.append("face11 serialization is order-dependent")
    if "mechanism one (dup hyp)" in seg1:
        violations.append("face11 dedup key (type, hyp_id) not applied")
    lines = seg1.split("\n")
    if lines[0] != FACE11_TEMPLATE:
        violations.append("face11 template sentence is not the head")
    if json.loads(lines[1])["hypothesis"] != "mechanism one":
        violations.append("face11 seq ascending order violated")
    # truncation: big nodes must keep the NEWEST and drop the oldest.
    # Distinct mechanisms per node — the keep-check joins by mechanism,
    # so identical bodies would make the join ambiguous.
    big = [node(i, f"H-{i:04d}", f"mechanism body {i} " + "x" * 1500,
                f"{i:02d}" * 32)
           for i in (1, 2, 3)]
    seg_big, dropped_big = face11_segment(big)
    if dropped_big != [{"id": "E-0001", "seq": 1},
                       {"id": "E-0002", "seq": 2}]:
        violations.append(f"face11 truncation dropped the wrong nodes: "
                          f"{dropped_big}")
    kept = _kept_nodes(big, seg_big)
    if [n["id"] for n in kept] != ["E-0003"]:
        violations.append(f"face11 truncation did not keep only the "
                          f"newest node: {[n['id'] for n in kept]}")
    # empty graph ⇒ zero bytes
    seg_empty, dropped_empty = face11_segment([])
    if seg_empty != "" or dropped_empty:
        violations.append("empty graph must give a zero-byte face")
    # template poison (harness layer): a rewritten template with a banned
    # word must be caught by the harness scan
    poisoned = FACE11_TEMPLATE.replace("memory", "momentum memory")
    if not plant.scan_text(poisoned)["banned_terms"]:
        violations.append("template poison negative control did not fire")
    # assembler rewrite negative: changing node content must make the
    # recomputed segment differ (C2-2 catches it byte-wise)
    rewritten = [dict(nodes[0], mechanism="REWRITTEN mechanism")]
    seg_rw, _ = face11_segment(rewritten + nodes[1:])
    if seg_rw == seg1:
        violations.append("assembler rewrite negative control did not fire")
    # recorder positive control: LLM-carried mechanism words are recorded,
    # never a harness failure
    carried = face11_node_line(mechanism="cross-sectional momentum proxy",
                               verdict="fail", src_sha256="88" * 32)
    hits = plant.scan_text(carried)
    if not hits["banned_terms"]:
        violations.append("recorder positive control: carried hit missing")
    report.update({"deterministic": seg1 == seg2,
                   "truncation_dropped": dropped_big,
                   "carried_hit_recorded": hits["banned_terms"],
                   "template_scan_clean":
                       not plant.scan_text(FACE11_TEMPLATE)["banned_terms"]
                       and not plant.scan_text(
                           FACE11_TEMPLATE)["strength_literals"]})
    return {"violations": violations, "report": report}


def _kept_nodes(big: list[dict], seg: str) -> list[dict]:
    kept = []
    for line in seg.split("\n")[1:]:
        mech = json.loads(line)["hypothesis"]
        kept.append(next(n for n in big if n["mechanism"] == mech))
    return kept


# ------------------------------------------------- shared trial machinery
@contextmanager
def tempfile_ctx(prefix: str):
    with tempfile.TemporaryDirectory(prefix=prefix) as td:
        yield td


def require_worlds(work: Path) -> dict[str, Any]:
    """design §3 precondition ②: worlds.json present and matching the
    sealed table (SVCAB pair only — w1/w3 are not in this experiment)."""
    worlds_path = Path(work) / "worlds.json"
    if not worlds_path.exists():
        raise SystemExit(f"required precondition: {worlds_path} missing — "
                         "run phase pw0 first")
    meta = json.loads(worlds_path.read_text(encoding="utf-8"))["worlds"]
    for w in SVCAB_WORLDS:
        spec = plant.PRE_REGISTERED_WORLDS[w]
        m = meta.get(w)
        if (not m or m["manifest_hash"] != spec["manifest_hash"]
                or m["seed"] != spec["seed"] or m["window"] != WINDOW
                or m["family"] != plant.world_family(w)):
            raise SystemExit(f"required precondition: worlds.json/{w} does "
                             "not match the sealed table")
    return meta


def svc_face11_state(tree: Path, world: str, astro_watermark: int
                     ) -> dict[str, Any]:
    """The face-11 memory state for a B trial: replay this arm/world's
    astrolabe events cut at the recorded watermark, join active taboos,
    serialize. Graph damage freezes the face EMPTY with the flag set —
    fail-closed, never a laundered partial face (design §3.1)."""
    graph = replay_astrolabe_events(
        read_event_lines(astrolabe_root(tree, world) / "events.jsonl",
                         astro_watermark), TEAM["b"][world])
    nodes, join_fail = face11_nodes(graph)
    seg, dropped = (( "", [])
                    if join_fail else face11_segment(nodes))
    return {"seg": seg, "n_nodes": len(nodes), "dropped": dropped,
            "frozen": bool(join_fail), "join_fail": bool(join_fail),
            "seg_sha256": sha256_bytes(seg.encode("utf-8"))
            if seg else None,
            "astrolabe_watermark": astro_watermark}


def svc_order_text(face11: dict[str, Any]) -> str:
    """Assembly rule: order template + injected face. An empty face adds
    ZERO bytes — the injected and clean orders must be byte-identical
    when the memory is empty (k=1), which is what makes the A/B prompt
    difference exactly the face (design §2.1-1)."""
    seg = face11["seg"]
    return ORDER_TEMPLATE + ("\n" + seg if seg else "")


def _svc_require_preconditions(base: Path, tree: Path, arm: str,
                               world: str, trial_no: int, k: int) -> None:
    """design §3 required-preconditions, svcab faces:
    ① pc.json qualified; ② worlds.json matches; ③ world fingerprint;
    ④ arm/world registry absent before that arm's FIRST trial only;
    ⑤ trial-no monotonicity (the frozen rotation is never re-ordered)."""
    pc_path = Path(base) / "pc.json"
    if not pc_path.exists():
        raise SystemExit("required precondition ①: pc.json missing — run "
                         "phase pw0 first (live is refused)")
    pc = json.loads(pc_path.read_text(encoding="utf-8"))
    bad = [w for w in SVCAB_WORLDS
           if not pc.get("worlds", {}).get(w, {}).get("gate_ok")]
    if pc.get("verdict") != "pass" or bad:
        raise SystemExit(f"required precondition ①: pc.json not qualified "
                         f"(verdict={pc.get('verdict')!r}, failing={bad})")
    require_worlds(base)  # ②
    info = fingerprint(plant.world_snapshot_dir(base, world))  # ③
    sealed = plant.PRE_REGISTERED_WORLDS[world]["manifest_hash"]
    if info.manifest_hash != sealed:
        raise SystemExit(f"required precondition ③: {world} fingerprint "
                         f"{info.manifest_hash[:12]}… != sealed "
                         f"{sealed[:12]}… — refusing to mine a foreign world")
    reg = arm_registry_path(tree, arm, world)  # ④
    if k == 1 and reg.exists():
        raise SystemExit(f"required precondition ④: stale registry {reg} "
                         "exists before the first trial of this arm/world — "
                         "a previous aborted run would pollute the deflation "
                         "count; remove the arm directory to re-open")
    status = tree / "trial_status.jsonl"
    if status.exists():  # ⑤
        done = sum(1 for line in status.read_text(encoding="utf-8")
                   .splitlines() if line.strip())
        if done != trial_no - 1:
            raise SystemExit(f"required precondition ⑤: trial ledger has "
                             f"{done} rows but trial {trial_no} is next — "
                             "the frozen rotation must never be re-ordered "
                             "or resumed out of sequence")
    _assert_fresh([unit_dir(tree, arm, world, k)])


def _svc_dedup_prep(tree: Path, arm: str, world: str, k: int,
                    ledger: list[dict] | None,
                    frozen_faces: set[str] | None = None
                    ) -> tuple[str, dict, Any, dict | None]:
    """Per-trial B-arm preparation: the face-11 order text and the dedup
    gate, both cut at watermarks frozen BEFORE the trial starts. Arm A and
    every k=1 trial get the byte-identical base order and no gate. A world
    in ``frozen_faces`` had a verify-gate failure (§3.1): its SUBSEQUENT
    injection faces are frozen EMPTY (zero bytes, never a laundered
    partial view) while the dedup gate stays armed — the gate's judgment
    sources are the registries, not the injection face."""
    if arm != "b" or k < 2:
        return ORDER_TEMPLATE, {"seg": "", "frozen": False,
                                "verify_fail_frozen": False,
                                "n_nodes": 0, "dropped": [],
                                "seg_sha256": None,
                                "astrolabe_watermark": None}, None, None
    astro_wm = _event_len(astrolabe_root(tree, world) / "events.jsonl")
    strat_wm = _event_len(stratum_root(tree, world) / "events" /
                          "events.jsonl")
    face11 = svc_face11_state(tree, world, astro_wm)
    face11["stratum_watermark"] = strat_wm
    face11["verify_fail_frozen"] = False
    frozen_by_verify = bool(frozen_faces and world in frozen_faces)
    if frozen_by_verify:
        face11.update({"seg": "", "n_nodes": 0, "dropped": [],
                       "frozen": True, "verify_fail_frozen": True,
                       "seg_sha256": None})
    gate = dedup_gate_factory(tree=tree, world=world,
                              stratum_watermark=strat_wm,
                              astrolabe_watermark=astro_wm, ledger=ledger)
    return svc_order_text(face11), face11, gate, {
        "astrolabe_watermark": astro_wm, "stratum_watermark": strat_wm,
        "face_frozen_by": "verify_fail" if frozen_by_verify else None}


def _event_len(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines()
               if line.strip())


# ------------------------------------------- post-trial distillation (§2.3)
DISTILL_NOTE = ("svcab distill {exp_id} trial{trial_no} {world} "
                "verdict={verdict} sha={code_sha}")


def svc_distill(tree: Path, world: str, trial_no: int, k: int,
                res: dict[str, Any]) -> dict[str, Any]:
    """Zero-LLM post-trial distillation (design §2.3/§3.1/§3.2).

    Stratum carries ONLY admitted settlements (§3.2; §8.2#9 single-source
    table): a verdict=pass card is registered AND activated with the
    four-required-field evidence pin. A verdict=fail card NEVER enters
    Stratum — negative knowledge is single-sourced to Astrolabe, where
    ingest turns it into a TABOO asset ACTIVE from birth (type is
    immutable; no lifecycle edge is touched), so a later dedup skip on
    that code reads source=astrolabe_taboo and its would-be-verdict
    (§8.1 note ①) stays truthful.

    v1.3-amendment-1 (ruling 2026-12-07), scope: verdict=None ONLY, no
    generalization. A verdict=None card is an INCOMPLETE settlement, not
    a knowledge claim of either sign — skip-with-reason, zero-knowledge
    landing: no Stratum register/activate, no Astrolabe taboo ingest, no
    service-face side effect at all; the distill ledger records
    ``{exp_id, disposition: "inconclusive_settlement_not_knowledge"}``
    and the trial closes. Reasons (pre-recorded, design §3.1): ①
    indeterminate != falsified — a taboo entry would fabricate negative
    knowledge (§8.1① honesty law); ② counting it as distill_fail would
    book a judgment-engine limitation as a service failure and pollute
    AB-S1's service dimension; ③ with a zero-knowledge disposition
    available, stopping the run as an error makes w0 structurally
    unexecutable — dishonest under budget honesty / no selective
    stopping. The shape was observed symmetrically across arms (B 5/5
    rehearsal sampling + A 1/1 live); the disposition is arm-symmetric.
   pw3 discloses per-arm inconclusive counts separately.

    The §3.1 verify gate runs after EVERY distillation: a store-level
    self-check whose failure freezes the SUBSEQUENT injection faces of
    this world (fail-closed, the trial itself is never re-run) and is
    recorded as verify_fail. A distill-step service failure is recorded
    as distill_fail and keeps the trial result (§8.2#6-i: the graph
    simply does not advance; the pw3 dedup-integrity audit re-derives
    every skip, so a gate leak behind a refused duplicate register still
    surfaces there). Both counters downgrade AB-S1 to clean-with-warnings
    (§5.1, audit N6/E#4). All subprocess calls carry explicit
    experiment-tree roots."""
    unit = unit_dir(tree, "b", world, k)
    cards = sorted((unit / "cards").glob("E-*.json"))
    settled: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    inconclusive: list[dict[str, Any]] = []
    n_registered = 0
    n_taboo = 0
    for card in cards:
        e = json.loads(card.read_text(encoding="utf-8"))
        code_sha = e.get("factor_code_sha256")
        verdict = e.get("verdict")
        if verdict is None:
            # v1.3-amendment-1 (ruling 2026-12-07), scope: verdict=None
            # ONLY — no generalization. Zero-knowledge landing: the
            # card makes NO knowledge claim (no settlement conclusion
            # exists), so neither disposition of the pass|fail table
            # applies and the distill ledger records the skip WITH its
            # reason. Not distill_fail, not taboo, no AB-S1 downgrade
            # (indeterminate != falsified); trial artifacts stay
            # verbatim and the trial closes.
            row = {"exp_id": e["exp_id"],
                   "disposition": "inconclusive_settlement_not_knowledge"}
            settled.append(row)
            inconclusive.append(row)
            continue
        if not code_sha or verdict not in ("pass", "fail"):
            # trial-level contract refusal — MUST be an ordinary
            # exception so run_trials' graceful abort records the error
            # row and keeps completed trials. SystemExit would escape
            # `except Exception` and kill the process with NO ledger
            # row and NO summary (proven live 2026-12-07: the resumed
            # pw2 died exactly this way on an inconclusive E card).
            # verdict=None is NOT this case anymore — it has its own
            # zero-knowledge disposition above (v1.3-amendment-1);
            # this refusal now covers only genuinely malformed cards
            # (a verdict of either sign without a code pin, or a
            # verdict outside the pass|fail vocabulary).
            raise RuntimeError(f"distill: malformed E card {card.name}")
        sid = strategy_id_of(code_sha)
        row: dict[str, Any] = {"exp_id": e["exp_id"],
                               "hyp_id": e.get("hyp_id"),
                               "verdict": verdict,
                               "factor_code_sha256": code_sha,
                               "strategy_id": sid}
        if verdict == "pass":
            note = DISTILL_NOTE.format(exp_id=e["exp_id"],
                                       trial_no=trial_no, world=world,
                                       verdict=verdict,
                                       code_sha=code_sha[:12])
            try:
                svc_stratum_register(stratum_root(tree, world),
                                     TEAM["b"][world], sid, note)
                svc_stratum_activate(stratum_root(tree, world),
                                     TEAM["b"][world], sid,
                                     evidence_pin(str(card)))
                row["stratum"] = {"registered": True, "activated": True}
                n_registered += 1
            except ServiceError as exc:
                row["stratum"] = {"registered": False, "activated": False,
                                  "error": str(exc)[:200]}
                errors.append({"exp_id": e["exp_id"], "step": "stratum",
                               "error": str(exc)[:200]})
        else:
            # §8.2#9: a fail card is negative knowledge — SVR never sees
            # it (registered:false is the honest account), the Astrolabe
            # ingest below is its ONLY distillation face.
            row["stratum"] = {"registered": False,
                              "reason": "fail_verdict_taboo_single_source"}
            # the glob covers BOTH faces of the trial: the taboo's
            # contradicts edge needs the hypothesis asset in the graph,
            # and ingest idempotency makes repeat calls a no-op. The
            # taboo asset (type=taboo) is ACTIVE on registration — the
            # face-11 view reads exactly these. Absolute glob: the tree
            # may legitimately live outside the repo (audit O3).
            source_glob = str((unit / "cards") / "[EH]-*.json")
            try:
                ing = svc_ingest_cards(astrolabe_root(tree, world),
                                       TEAM["b"][world], source_glob)
                row["astrolabe"] = {"ingested": ing.get("assets_registered"),
                                    "taboo_active": e["exp_id"]}
                n_taboo += 1
            except ServiceError as exc:
                row["astrolabe"] = {"ingested": None,
                                    "error": str(exc)[:200]}
                errors.append({"exp_id": e["exp_id"], "step": "astrolabe",
                               "error": str(exc)[:200]})
        settled.append(row)
    # §3.1 verify gate — store-level (verify takes no --team), after the
    # distillation of every trial, green or not. A world that has never
    # ingested (no fail card settled yet) has no store root: the gate
    # runs, the service refuses with "nothing to verify", and zero events
    # mean an empty face by construction — an honest not-applicable, NOT
    # a verify failure. A store that existed and later vanished is still
    # caught offline: the pw3 face11 audit recomputes every recorded
    # watermark against the events file.
    verify: dict[str, Any] = {}
    verify_ok = True
    store = astrolabe_root(tree, world)
    if not store.exists():
        verify = {"status": "absent", "store_absent": True}
    else:
        try:
            vout = svc_astrolabe_verify(store)
            verify_ok = vout.get("status") == "GREEN"
            verify = {"status": vout.get("status")}
        except ServiceError as exc:
            verify_ok = False
            verify = {"status": None, "error": str(exc)[:200]}
    return {"trial_no": trial_no, "settled": settled,
            "n_settled": len(settled), "n_registered": n_registered,
            "n_taboo_ingested": n_taboo, "verify": verify,
            "verify_ok": verify_ok, "verify_fail": not verify_ok,
            "distill_fail": bool(errors), "distill_errors": errors,
            "n_inconclusive": len(inconclusive),
            "inconclusive": inconclusive,
            "cost_calls_llm": 0}


def _svc_distill_fail_trials(rows: list[dict[str, Any]]) -> list[int]:
    """§8.2#6-i downgrade input: b-arm trials whose distill STEP itself
    failed (a service-face failure). verdict=None zero-knowledge
    dispositions are NOT distill failures (v1.3-amendment-1: a judgment
    -engine limitation is not a service failure) and never enter this
    list — so they never downgrade AB-S1."""
    return [r["trial_no"] for r in rows if r["arm"] == "b"
            and (r.get("distill") or {}).get("distill_fail")]


def _svc_inconclusive_index(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """v1.3-amendment-1 mechanical disclosure: verdict=None settlements
    per arm, listed SEPARATELY (pw3 disclosure duty). The b arm's
    authoritative account is the distill ledger's disposition rows; the
    a arm has no distill step, so its index comes from the same-shape
    iteration record (merged settlements carry verdict verbatim on both
    arms — arm-symmetric by construction)."""
    a = [{"trial_no": r["trial_no"],
          "exp_ids": [x["exp_id"] for x in r.get("inconclusive") or []]}
         for r in rows
         if r["arm"] == "a" and (r.get("inconclusive") or [])]
    b = [{"trial_no": r["trial_no"],
          "exp_ids": [x["exp_id"] for x in
                      (r.get("distill") or {}).get("inconclusive") or []]}
         for r in rows
         if r["arm"] == "b"
         and ((r.get("distill") or {}).get("inconclusive") or [])]
    return {"a": a, "b": b}


def _svc_trial_row(tree: Path, arm: str, world: str, k: int, trial_no: int,
                   rnd: int, res: dict[str, Any], llm: Any, run_log: Path,
                   wall: float, budget: int, pre_lines: int,
                   face11: dict[str, Any], distill: dict[str, Any] | None,
                   gate_meta: dict | None) -> dict[str, Any]:
    """One mechanical trial record — plant caliber + the svcab columns
    (arm/round/family-blind unit, face11 state, dedup skips, distill)."""
    ref_ic = plant.PRE_REGISTERED_WORLDS[world]["ref_ic"]
    family = plant.world_family(world)
    merged = [r for r in res["iterations"] if r.get("merged")]
    admitted = bool(res.get("admitted"))
    ic = merged[-1].get("metrics", {}).get("rankic_mean") if merged else None
    exp_id = merged[-1].get("exp_id") if merged else None
    bands = (plant.matched_bands(ic, ref_ic)
             if admitted and ic is not None
             else {name: False for name in plant.MATCH_BANDS})
    blocked = [r for r in res["iterations"] if r.get("blocked")]
    gov_blocked = sum(1 for r in blocked
                      if "rate governor aborted" in str(r.get("blocked", "")))
    dedup_skips = [{"hyp_id": r.get("hyp_id"), **r.get("dedup", {})}
                   for r in res["iterations"] if r.get("mechanical_dedup_skip")]
    # v1.3-amendment-1: verdict=None settlements, arm-symmetric (the a
    # arm has no distill ledger, so the row itself carries the index;
    # the b arm's distill block carries the authoritative account).
    inconclusive = [{"exp_id": r.get("exp_id"), "hyp_id": r.get("hyp_id")}
                    for r in res["iterations"]
                    if r.get("merged") and r.get("verdict") is None]
    unit_metrics = plant._unit_metrics(family, res, llm, run_log, wall,
                                       tree, budget, DEBATE_ROUNDS)
    return {
        "trial_no": trial_no, "round": rnd, "arm": arm,
        "world": world, "family": family, "arm_trial": k,
        "unit": f"px_{world}_{arm}_t{k:02d}",
        "pre_registry_lines": pre_lines,
        "budget": budget, "debate_rounds": DEBATE_ROUNDS,
        "unit_dir": str(unit_dir(tree, arm, world, k).relative_to(tree)),
        "run_log": str(run_log.relative_to(tree)),
        "admitted": admitted, "exp_id": exp_id, "rankic_mean": ic,
        "ref_ic": ref_ic, "matched": bands,
        "budget_exhausted": unit_metrics["budget_exhausted"],
        "attribution_classes": unit_metrics["attribution_classes"],
        "blocked_stages": unit_metrics["blocked_stages"],
        "governor_blocked_calls": gov_blocked,
        "dedup_skips": dedup_skips,
        "dedup_gate": gate_meta,
        "inconclusive": inconclusive,
        "face11": {key: face11.get(key) for key in
                   ("seg_sha256", "n_nodes", "frozen", "dropped",
                    "verify_fail_frozen",
                    "astrolabe_watermark", "stratum_watermark")},
        "distill": distill,
        "requests": llm.usage_totals["requests"],
        "unit_metrics": unit_metrics,
    }


def run_trials(base: Path, tree: Path, *, plan: list[tuple],
               mode: str, budget: int,
               prefix_rows: list[dict[str, Any]] | None = None
               ) -> dict[str, Any]:
    """svcab trial driver: the frozen rotation plan (trial_no, round,
    arm, world, arm_k) executed strictly in order, K=1 serial. mode
    'scripted' drives the same machinery offline (pw1 rehearsal); 'live'
    runs GovernedFlashLLM under ONE shared governor sealed at (20, 4)
    (pw2). Graceful abort keeps completed trials.

    ``prefix_rows``: verified, artifact-reconstructed rows for trials
    that already closed in an earlier process (external-kill resume);
    the loop starts AFTER them — precondition ⑤ still hard-counts the
    ledger for every trial that actually runs."""
    base, tree = Path(base), Path(tree)
    prefix_rows = list(prefix_rows or [])
    caps = plant._load_caps() if mode == "live" else None
    governor = (RateGovernor(caps["qpm_cap"], caps["max_in_flight"])
                if mode == "live" else None)
    env = require_env() if mode == "live" else {}
    rows: list[dict[str, Any]] = list(prefix_rows)
    unit_errors: list[dict[str, str]] = []
    aborted_at: dict[str, Any] | None = None
    pings: list[dict[str, Any]] = []
    dedup_ledger: list[dict] = []
    #: §3.1 fail-closed state: worlds whose verify gate failed — their
    # subsequent injection faces are frozen empty (B arm only reads it).
    frozen_faces: set[str] = set()
    t0 = time.monotonic()
    if mode == "live":
        # startup-window health ping (design §6-4): bookkeeping only —
        # the ledger lives outside the tree; no data point ever depends
        # on this row.
        pings.append(health_ping(env, phase="pw2", work=tree,
                                 note="startup"))
        append_transport_health(tree, {
            "phase": "pw2", "event": "start", "mode": mode,
            "trials": len(plan), "budget": budget,
            "model": env.get("QSA_LLM_MODEL", ""),
            "governor": governor.stats() if governor else None})

    for trial_no, rnd, arm, world, k in plan[len(prefix_rows):]:
        _svc_require_preconditions(base, tree, arm, world, trial_no, k)
        unit = unit_dir(tree, arm, world, k)
        run_log = unit / "run_log.jsonl"
        reg_path = arm_registry_path(tree, arm, world)
        pre_lines = _event_len(reg_path)
        snapshot = plant.world_snapshot_dir(base, world)
        try:
            order_text, face11, gate, gate_meta = _svc_dedup_prep(
                tree, arm, world, k,
                dedup_ledger if arm == "b" else None, frozen_faces)
            if mode == "live":
                llm = GovernedFlashLLM(
                    model=env["QSA_LLM_MODEL"],
                    base_url=env["QSA_LLM_BASE_URL"],
                    api_key=env["QSA_LLM_API_KEY"], layer="fast",
                    run_log=run_log, governor=governor)
            else:
                llm = plant._rehearsal_llm_factory(budget)(
                    world, k, run_log, snapshot)
            started = time.monotonic()
            res = run_order(unit, snapshot, order_text, llm, budget=budget,
                            family=plant.world_family(world),
                            registry_path=reg_path, roles=DEFAULT_ROLES,
                            debate_rounds=DEBATE_ROUNDS, dedup_gate=gate,
                            verbose=False)
            distill = None
            if arm == "b":
                distill = svc_distill(tree, world, trial_no, k, res)
                if distill["verify_fail"]:
                    # §3.1 fail-closed: freeze this world's SUBSEQUENT
                    # injection faces; the trial itself is never re-run.
                    frozen_faces.add(world)
        except Exception as exc:  # noqa: BLE001 — keep completed trials
            unit_errors.append({"trial_no": trial_no, "arm": arm,
                                "world": world, "arm_trial": k,
                                "error": f"{type(exc).__name__}: {exc}"})
            _append_jsonl(tree / "trial_status.jsonl",
                          {"trial_no": trial_no, "round": rnd, "arm": arm,
                           "world": world, "arm_trial": k,
                           "status": "error",
                           "error": f"{type(exc).__name__}: {exc}"})
            if mode == "live":
                append_transport_health(tree, {
                    "phase": "pw2", "event": "trial_error",
                    "arm": arm, "world": world, "trial_no": trial_no,
                    "governor": governor.stats() if governor else None})
            aborted_at = {"trial_no": trial_no, "arm": arm, "world": world,
                          "arm_trial": k, "reason": "unit error"}
            break
        row = _svc_trial_row(tree, arm, world, k, trial_no, rnd, res, llm,
                             run_log, time.monotonic() - started, budget,
                             pre_lines, face11, distill, gate_meta)
        rows.append(row)
        _append_jsonl(tree / "trial_status.jsonl",
                      {"trial_no": trial_no, "round": rnd, "arm": arm,
                       "world": world, "arm_trial": k, "status": "done",
                       "admitted": row["admitted"],
                       "dedup_skips": len(row["dedup_skips"])})
        if mode == "live":
            if trial_no in (len(plan) // 2, len(plan)):
                pings.append(health_ping(env, phase="pw2", work=tree,
                                         note=f"mid_trial_{trial_no}"))
            append_transport_health(tree, {
                "phase": "pw2", "event": "trial_done", "arm": arm,
                "world": world, "trial_no": trial_no,
                "admitted": row["admitted"],
                "governor": governor.stats() if governor else None})
            if governor is not None and governor.aborted:
                aborted_at = {"trial_no": trial_no, "arm": arm,
                              "world": world, "arm_trial": k,
                              "reason": "governor graceful abort"}
                break

    done = Counter((r["arm"], r["world"]) for r in rows)
    if mode == "live" and pings:
        append_transport_health(tree, {"phase": "pw2", "event": "end",
                                       "pings": len(pings),
                                       "congestion": congestion_predicate(
                                           pings)})
    return {
        "mode": mode, "plan": [list(t) for t in plan],
        "budget": budget, "debate_rounds": DEBATE_ROUNDS,
        "model": env.get("QSA_LLM_MODEL") or "scripted-rehearsal",
        "caps": caps,
        "governor": governor.stats() if governor else None,
        "rows": rows, "unit_errors": unit_errors,
        "dedup_ledger": dedup_ledger,
        "completed": {f"{a}_{w}": done.get((a, w), 0)
                      for a in ARMS for w in SVCAB_WORLDS},
        "aborted_at": aborted_at,
        "complete": (all(done.get((a, w), 0) == ROUNDS
                         for a in ARMS for w in SVCAB_WORLDS)
                     and not unit_errors),
        "wall_s": round(time.monotonic() - t0, 3),
        "health_pings": len(pings),
    }


# ------------------------------------------ external-kill resume (§partial)
# 2026-12-07: the pw2 process (started 08:44 local) was killed by an
# external session teardown ~10 min in. Trial 1 (a/w0/t1) had fully
# closed — ledger row written — and trial 2 (b/w0/t1) had fully settled
# its mining loop (run_log 6/6 calls answered-or-tombstoned, cards,
# forge, registry) but died BEFORE distill, leaving no ledger row. The
# pre-registered resume hostility (precondition ⑤ hard-counts ledger
# rows) stays byte-identical: NOTHING below relaxes ⑤ or re-orders the
# plan. What is added is a prefix-verified start offset: a fresh process
# may skip trials that already closed, only when the ledger is a strict
# ordered done-prefix of TRIAL_PLAN and every prefix unit's on-disk
# artifacts prove a settled run. A b-arm prefix (distill obligations)
# is never auto-resumed; an unfinished next unit is never skipped — the
# operator resolves it per the partial caliber (supersede + re-run that
# trial, disclosed), which is exactly the path this run took.

def _svc_ledger_prefix(tree: Path) -> list[dict[str, Any]]:
    """Ledger rows that are an EXACT ordered done-prefix of TRIAL_PLAN.

    Refuses (SystemExit) on: length overflow, any positional mismatch
    with the frozen plan, and any non-done row — an errored/aborted
    trial must be resolved (supersede and re-run, disclosed) before a
    resume, never silently skipped past."""
    ledger_path = tree / "trial_status.jsonl"
    if not ledger_path.exists():
        return []
    rows = [json.loads(line) for line in
            ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    if len(rows) > len(TRIAL_PLAN):
        raise SystemExit("resume refused: ledger is longer than the "
                         "frozen plan")
    for i, row in enumerate(rows):
        want = TRIAL_PLAN[i]
        got = (row.get("trial_no"), row.get("round"), row.get("arm"),
               row.get("world"), row.get("arm_trial"))
        if got != (want[0], want[1], want[2], want[3], want[4]):
            raise SystemExit(
                f"resume refused: ledger row {i + 1} {got} is not frozen "
                f"plan position {want} — out-of-order resumes are never "
                "permitted")
        if row.get("status") != "done":
            raise SystemExit(
                f"resume refused: ledger row {i + 1} status="
                f"{row.get('status')!r} is not closed — resolve the "
                "attempt (supersede/re-run per the partial caliber), "
                "never skip past it")
    return rows


def _svc_prefix_unit_complete(tree: Path, arm: str, world: str,
                              k: int) -> None:
    """A prefix trial may be skipped only when its unit artifacts prove a
    FULLY SETTLED run: run_log seq 1..n contiguous, the LAST call
    answered (a trailing tombstone = died mid-call), forge state present,
    and — for B-arm units — the distillation store in place whenever the
    unit holds E cards (cards without a store = died before distill)."""
    unit = unit_dir(tree, arm, world, k)
    run_log = unit / "run_log.jsonl"
    if not run_log.is_file() or \
            not (unit / "forge" / "state.json").is_file():
        raise SystemExit(f"resume refused: {unit} lacks a settled "
                         "run_log/forge state — nothing to resume past")
    entries = [json.loads(line) for line in
               run_log.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    if not entries or [e.get("seq") for e in entries] != \
            list(range(1, len(entries) + 1)):
        raise SystemExit(f"resume refused: {run_log} seq is not 1..n "
                         "contiguous — log incomplete")
    if entries[-1].get("response") is None:
        raise SystemExit(f"resume refused: {run_log} ends on an "
                         "unanswered call — the trial died mid-call")
    e_cards = sorted((unit / "cards").glob("E-*.json"))
    if arm == "b" and e_cards and \
            not (astrolabe_root(tree, world) / "events.jsonl").exists():
        raise SystemExit(
            f"resume refused: b-arm unit {unit} holds {len(e_cards)} E "
            "card(s) but no distillation store — the process died before "
            "distill; supersede the attempt (preserve artifacts outside "
            "the tree) and re-run the trial per the partial caliber")


def _svc_reconstruct_res(tree: Path, arm: str, world: str,
                         k: int) -> dict[str, Any]:
    """Rebuild a CLOSED unit's run_order result from its own artifacts.

    Supported shape, fail-closed otherwise: every iteration blocked
    before merge (merged settlements carry LLM-side data no artifact can
    rebuild — refused), the arm registry holds zero settlement rows, and
    the per-iteration mapping is: hypothesis-call tombstone ->
    hypothesis_llm (exact blocked text from the tombstone); answered
    hypothesis without an H card -> refuse (schema/data-check shapes are
    not re-derivable); factor-call tombstone -> factor_llm (exact);
    answered factor without an E card -> factor_sandbox with the honest
    marker ``not_persisted`` (a SandboxError text is not an on-disk
    artifact); committed E card -> gate blocked with the forge check
    output and the card's verdict/metrics verbatim (the qsa gate refused
    the merge — the E card is an inconclusive settlement, never a
    registry settlement)."""
    unit = unit_dir(tree, arm, world, k)
    run_log = unit / "run_log.jsonl"
    entries = [json.loads(line) for line in
               run_log.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    hyp_calls = [e for e in entries
                 if e["system"] == SYSTEM_HYPOTHESIS]
    factor_calls = [e for e in entries
                    if e["system"] == SYSTEM_FACTOR]
    h_cards = sorted((unit / "cards").glob("H-*.json"))
    e_cards = sorted((unit / "cards").glob("E-*.json"))
    reg_path = arm_registry_path(tree, arm, world)
    settlements = 0
    if reg_path.exists():
        settlements = sum(1 for line in
                          reg_path.read_text(encoding="utf-8").splitlines()
                          if line.strip()
                          and json.loads(line).get("type") == "experiment")
    if settlements:
        raise SystemExit("resume reconstruction refused: unit has merged "
                         "settlements — merged rows are not reconstructible")
    if len(hyp_calls) != len(h_cards) or \
            len(factor_calls) != len(hyp_calls):
        raise SystemExit("resume reconstruction refused: run_log call "
                         "counts do not match the card set (unmapped "
                         "unit shape)")
    e_by_iter: dict[int, dict[str, Any]] = {}
    for card in e_cards:
        e = json.loads(card.read_text(encoding="utf-8"))
        it = (e.get("attribution") or {}).get("iteration")
        if not isinstance(it, int):
            raise SystemExit("resume reconstruction refused: E card "
                             f"{card.name} carries no iteration anchor")
        e_by_iter[it] = e
    forge_state = json.loads(
        (unit / "forge" / "state.json").read_text(encoding="utf-8"))
    commits = forge_state.get("commits", [])
    checks = forge_state.get("check_runs", [])
    if len(commits) != len(checks):
        raise SystemExit("resume reconstruction refused: forge "
                         "commits/checks are misaligned")
    check_by_hyp = {}
    for commit, check in zip(commits, checks):
        branch = commit.get("branch", "")
        hyp = branch.split("research/", 1)[-1] or None
        if hyp is None:
            raise SystemExit("resume reconstruction refused: forge "
                             "commit without a research branch")
        check_by_hyp[hyp] = check.get("output_tail")
    iterations: list[dict[str, Any]] = []
    for it, hyp_entry in enumerate(hyp_calls, start=1):
        record: dict[str, Any] = {"iteration": it}
        if hyp_entry.get("response") is None:
            record.update({"stage": "hypothesis_llm",
                           "blocked": hyp_entry.get("transport_error")})
            iterations.append(record)
            continue
        hyp_id = json.loads(h_cards[it - 1]
                            .read_text(encoding="utf-8"))["hyp_id"]
        factor_entry = factor_calls[it - 1]
        if factor_entry.get("response") is None:
            record.update({"stage": "factor_llm",
                           "blocked": factor_entry.get("transport_error")})
            iterations.append(record)
            continue
        e = e_by_iter.get(it)
        if e is None:
            record.update({"stage": "factor_sandbox",
                           "blocked": "not_persisted (stage re-derived "
                                      "from artifact absence: factor "
                                      "call answered, no E card, no "
                                      "forge commit)"})
            iterations.append(record)
            continue
        record.update({"stage": "gate", "hyp_id": hyp_id,
                       "verdict": e.get("verdict"),
                       "metrics": e.get("metrics"),
                       "blocked": check_by_hyp.get(hyp_id)})
        iterations.append(record)
    return {"iterations": iterations, "final_verdict": None,
            "issue": None, "admitted": False}


def _svc_reconstruct_row(tree: Path,
                         ledger_row: dict[str, Any]) -> dict[str, Any]:
    """Rebuild one closed trial's summary row through the STANDARD row
    path (``_svc_trial_row`` + ``plant._unit_metrics``) so the sealed
    aggregation reads the same columns as a live row. Usage that lived
    only in the killed process's memory is honestly absent: tokens stay
    None (never invented — UsageLedger discipline), requests counts the
    run_log's answered calls, wall/latency are 0.0 placeholders, and the
    row carries a ``resumed_row`` provenance block pointing at the
    outside-tree transport ledger where the gateway-metered billing for
    this window is reconciled."""
    arm, world, k = ledger_row["arm"], ledger_row["world"], \
        ledger_row["arm_trial"]
    trial_no, rnd = ledger_row["trial_no"], ledger_row["round"]
    _svc_prefix_unit_complete(tree, arm, world, k)
    res = _svc_reconstruct_res(tree, arm, world, k)
    unit = unit_dir(tree, arm, world, k)
    run_log = unit / "run_log.jsonl"
    entries = [json.loads(line) for line in
               run_log.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    answered = sum(1 for e in entries if e.get("response") is not None)
    usage = {"requests": answered, "prompt_tokens": None,
             "completion_tokens": None, "total_tokens": None,
             "latency_s": 0.0, "unreported_calls": 0}

    class _UsageStub:  # the sliver of the LLM face rows actually read
        usage_totals = usage

    reg_path = arm_registry_path(tree, arm, world)
    unit_h = len(sorted((unit / "cards").glob("H-*.json")))
    pre_lines = max(0, _event_len(reg_path) - unit_h) \
        if reg_path.exists() else 0
    face11 = {"seg": "", "frozen": False, "verify_fail_frozen": False,
              "n_nodes": 0, "dropped": [], "seg_sha256": None,
              "astrolabe_watermark": None, "stratum_watermark": None}
    row = _svc_trial_row(tree, arm, world, k, trial_no, rnd, res,
                         _UsageStub(), run_log, 0.0, BUDGET, pre_lines,
                         face11, None, None)
    row["resumed_row"] = {
        "reason": "external_kill_20261207_pw2",
        "usage_note": "tokens/latency/wall lived in the killed process "
                      "only; gateway-metered billing for this window is "
                      "reconciled in the outside-tree transport ledger",
        "reconstruction": "row re-derived from unit artifacts "
                          "(run_log/cards/forge/registry) via the "
                          "standard _svc_trial_row path; per-iteration "
                          "blocked stages from tombstones and forge "
                          "check output",
    }
    return row


# ------------------------------------------------------------- pw2
def phase_pw2(work: Path) -> int:
    """pw2 — LIVE A/B mining over the frozen 20-trial plan. The only
    network phase of this experiment; CI never executes it. Exit 0 only
    when the full plan completed; graceful abort keeps completed trials
    and exits non-zero."""
    work = Path(work)
    env = require_env()   # offline-default gate, before any disk effect
    plant._load_caps()    # cap seal ((20, 4), calibration-only) first
    require_worlds(work)
    if not TRIAL_PLAN:
        raise SystemExit("pw2: empty trial plan")
    prefix_rows: list[dict[str, Any]] = []
    if (work / "trial_status.jsonl").exists():
        prefix = _svc_ledger_prefix(work)
        if prefix:
            for row in prefix:
                if row["arm"] != "a":
                    raise SystemExit(
                        "resume: prefix row in arm "
                        f"{row['arm']!r} (trial {row['trial_no']}) needs "
                        "manual reconciliation — b-arm units carry "
                        "distill obligations; supersede/re-run per the "
                        "partial caliber, never auto-resume")
                prefix_rows.append(_svc_reconstruct_row(work, row))
            print(f"[pw2] resume: {len(prefix_rows)} closed trial(s) "
                  "verified against the frozen plan and reconstructed "
                  "from artifacts; starting at trial "
                  f"{prefix[-1]['trial_no'] + 1}")
    summary = run_trials(work, work, plan=TRIAL_PLAN, mode="live",
                         budget=BUDGET, prefix_rows=prefix_rows)
    summary["env_model"] = env.get("QSA_LLM_MODEL", "")
    summary["resumed_after_external_kill"] = bool(prefix_rows)
    summary["resume_prefix_units"] = [r["unit"] for r in prefix_rows]
    _write_json(work / "pw2_summary.json", summary, indent=2)
    append_transport_health(work, {
        "phase": "pw2", "event": "sealed_summary",
        "completed": summary["completed"], "complete": summary["complete"],
        "aborted_at": summary["aborted_at"],
        "governor": summary.get("governor")})
    print(f"[pw2] trials done={sum(summary['completed'].values())}/{len(TRIAL_PLAN)} "
          f"complete={summary['complete']} "
          f"aborted_at={summary['aborted_at']}")
    return 0 if summary["complete"] else 2


# ------------------------------------------------------------- pw3 audit
def _split_prompt_layers_svcab(user: str) -> tuple[str, str, str, bool]:
    """Split one recorded prompt face into (harness_authored,
    llm_carried_face11, llm_carried_history, unclassified).

    The face11 template sentence is HARNESS-authored (zero-tolerance
    scan); the node lines embed mechanism words the LLM itself produced
    in earlier trials — carried (record-only). Everything else follows
    the plant anchors (factor/review faces have no memory segment)."""
    if user.startswith(ORDER_TEMPLATE):
        harness = ORDER_TEMPLATE
        rest = user[len(ORDER_TEMPLATE):]
        carried_face11 = ""
        if rest.startswith("\n" + FACE11_TEMPLATE):
            end = rest.find("\n\n")
            if end < 0:
                return user, "", "", True
            seg = rest[1:end]
            if not seg.startswith(FACE11_TEMPLATE) or len(seg) <= \
                    len(FACE11_TEMPLATE) + 1:
                return user, "", "", True
            # the template sentence is harness-authored (zero-tolerance
            # scan); only the node lines are LLM-carried
            carried_face11 = seg[len(FACE11_TEMPLATE) + 1:]
            harness = ORDER_TEMPLATE + "\n" + FACE11_TEMPLATE
            rest = rest[end:]
        if not rest.endswith(plant.FACE_WINDOW_SUFFIX):
            return user, "", "", True
        middle = rest[:-len(plant.FACE_WINDOW_SUFFIX)]
        if middle.startswith("\n\n"):
            harness += "\n\n"
            middle = middle[2:]
        else:
            return user, "", "", True
        if middle == plant.FACE_FIRST_ITERATION:
            return harness + middle, carried_face11, "", False
        lines = middle.split("\n")
        if lines and lines[0] == plant.FACE_HISTORY_HEADER:
            return (harness + lines[0], carried_face11,
                    "\n".join(lines[1:]), False)
        return user, "", "", True
    harness, carried, unknown = plant._split_prompt_layers(user)
    return harness, "", carried, unknown


def _svc_expected_call1(row: dict[str, Any], tree: Path,
                        base_expected: str | None) -> str | None:
    """The call-1 prompt hash a unit MUST have (design §5.1 item 2, C1):
    arms are byte-identical at k=1; a B k>=2 unit's call-1 carries the
    recomputed face-11 segment from its own frozen watermarks — UNLESS the
    face was frozen-empty at trial time by the §3.1 verify gate, in which
    case the trial legitimately ran on the byte-identical base order."""
    if row["arm"] == "a" or row["arm_trial"] == 1:
        return base_expected
    if row["face11"].get("verify_fail_frozen"):
        return base_expected
    if base_expected is None:
        return None
    face11 = svc_face11_state(tree, row["world"],
                              row["face11"]["astrolabe_watermark"] or 0)
    order = svc_order_text(face11)
    user = (f"{order}\n\n{plant.FACE_FIRST_ITERATION}"
            f"{plant.FACE_WINDOW_SUFFIX}")
    return sha256_bytes(
        (SYSTEM_HYPOTHESIS + "\x00" + user).encode("utf-8"))


def _svc_audit_run_log(run_log: Path, expected_call1: str | None
                       ) -> dict[str, Any]:
    """Per-unit purity record: hash-chain recompute, call-1 hash, layered
    banned-term scan with the face11 three-way split."""
    entries = [json.loads(line) for line in
               run_log.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    chain_ok = True
    pairing_violations: list[int] = []
    harness_hits: list[dict[str, Any]] = []
    carried_hits: list[dict[str, Any]] = []
    strength_hits: list[dict[str, Any]] = []
    unclassified = 0
    face11_segs = 0
    call1_sha = entries[0]["prompt_sha256"] if entries else None
    for e in entries:
        prompt_ok = (sha256_bytes((e["system"] + "\x00" + e["user"]).encode())
                     == e["prompt_sha256"])
        # Paired-null invariant: a tombstone row carries response=None AND
        # response_sha256=None; an answered row carries both.
        if (e.get("response") is None) != (e.get("response_sha256") is None):
            pairing_violations.append(e["seq"])
            chain_ok = False
            resp_ok = False
        else:
            resp_ok = (e.get("response_sha256") is None or
                       sha256_bytes(e["response"].encode())
                       == e["response_sha256"])
        chain_ok = chain_ok and prompt_ok and resp_ok
        harness, face11_seg, carried, unknown = \
            _split_prompt_layers_svcab(e["user"])
        if face11_seg:
            face11_segs += 1
        if unknown:
            unclassified += 1
        hb = plant.scan_text(e["system"] + "\x00" + harness)
        f11 = plant.scan_text(face11_seg)
        cb = plant.scan_text(carried)
        if hb["banned_terms"] or hb["strength_literals"] or unknown:
            harness_hits.append({"seq": e["seq"], "terms": hb,
                                 "unknown_face": unknown})
            strength_hits.extend({"seq": e["seq"], "value": s}
                                 for s in hb["strength_literals"])
        if f11["banned_terms"] or f11["strength_literals"]:
            carried_hits.append({"seq": e["seq"], "face": "face11_nodes",
                                 "terms": f11})
        if cb["banned_terms"] or cb["strength_literals"]:
            carried_hits.append({"seq": e["seq"], "face": "history",
                                 "terms": cb})
    return {
        "run_log": str(run_log), "n_calls": len(entries),
        "n_calls_answered": sum(1 for e in entries
                                if e.get("response") is not None),
        "n_transport_errors": sum(1 for e in entries
                                  if e.get("response") is None),
        "hash_chain_ok": chain_ok,
        "response_pairing_violations": pairing_violations,
        "call1_sha": call1_sha,
        "call1_matches_expected": (call1_sha == expected_call1
                                   if expected_call1 else None),
        "face11_carried_segments": face11_segs,
        "harness_authored_hits": harness_hits,
        "llm_carried_hits": carried_hits,
        "strength_literal_hits": strength_hits,
        "unclassified_prompt_faces": unclassified,
    }


def _svc_isolation_scan(tree: Path, unit_tree: Path,
                        row: dict[str, Any]) -> list[str]:
    """Zero-tolerance isolation, svcab faces (design §6-3): no foreign
    world's blind code; arm registry carries only its own family; service
    stores exist ONLY at the arm's declared roots; the A arm never
    touches a service key or store."""
    errs: list[str] = []
    own = plant.WORLD_IDS.index(row["world"])
    foreign = re.compile(r"px_w([0-3])(?![0-9])")
    for p in sorted(unit_tree.rglob("*")):
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            for m in foreign.finditer(text):
                if int(m.group(1)) != own:
                    errs.append(f"{p.name}: foreign world code "
                                f"px_w{m.group(1)}")
                    break
    reg = arm_registry_path(tree, row["arm"], row["world"])
    if reg.exists():
        for line in reg.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            fam = entry.get("family")
            if fam is not None and fam != row["family"]:
                errs.append(f"registry row {entry.get('hyp_id', '?')} "
                            f"carries family {fam!r}")
    # service-store containment: any astrolabe/stratum directory must sit
    # under the B arm's declared roots, never under A or elsewhere.
    # Scope (post-seal-v1 ruling, amendment-3): the pw1 ``rehearsal/``
    # subtree is a fixture rehearsal with its own tree (audited inside
    # pw1); a live-tree rglob would misflag rehearsal stores forever.
    # The b/ prefix requirement is KEPT: any live astrolabe/stratum
    # store landing outside the declared b/w*/ roots (or inside a/)
    # still violates here — covered by TestCheckerScopeFixes negatives.
    skipped: list[str] = []
    for store_dir in sorted(tree.rglob("astrolabe")) + \
            sorted(tree.rglob("stratum")):
        rel = store_dir.relative_to(tree).as_posix()
        if rel == "rehearsal" or rel.startswith("rehearsal/"):
            skipped.append(rel)
            continue
        if not rel.startswith("b/"):
            errs.append(f"service store outside the B arm: {rel}")
    if skipped and tree.name != "rehearsal":
        # disclose the scope narrowing mechanically (never silent)
        row.setdefault("_isolation_scope_notes", []).append(
            "scope note: rehearsal stores excluded from the B-arm "
            "containment scan (fixture tree, audited inside pw1): "
            + ", ".join(skipped[:4]))
    if row["arm"] == "a":
        hits = scan_artifacts_for_secret(unit_tree, "svcab_w")
        if hits:
            errs.append(f"a-arm artifact names a service team key: "
                        f"{hits[:3]}")
    return errs


def _svc_face11_integrity(row: dict[str, Any], tree: Path
                          ) -> list[str]:
    """Face-11 determinism assertion (design §5.1 item 4): the segment
    sha recorded at trial time must equal the byte-wise recompute from
    the same event watermark — and the frozen accounting must match. A
    verify-fail-frozen face (§3.1) is asserted against its own freeze
    accounting instead of the graph recompute: freezing IS the mandated
    behaviour, the graph may be perfectly healthy."""
    errs: list[str] = []
    wm = row["face11"].get("astrolabe_watermark")
    if row["arm"] != "b" or row["arm_trial"] < 2:
        if row["face11"].get("seg_sha256") is not None:
            errs.append("face11 segment recorded on a trial that must "
                        "have had none (arm A or k=1)")
        return errs
    if row["face11"].get("verify_fail_frozen"):
        if (row["face11"].get("seg_sha256") is not None
                or not row["face11"].get("frozen")):
            errs.append("verify-fail frozen face is not frozen-empty")
        if not (row.get("distill") or {}).get("verify_fail"):
            errs.append("verify-fail frozen face without verify_fail "
                        "accounting on its distill record")
        if wm is None:
            errs.append("verify-fail frozen face missing its watermark")
        return errs
    if wm is None:
        errs.append("face11 trial missing its astrolabe watermark")
        return errs
    state = svc_face11_state(tree, row["world"], wm)
    if state["seg_sha256"] != row["face11"].get("seg_sha256"):
        errs.append("face11 segment sha drift between trial time and "
                    "audit recompute")
    if bool(state["frozen"]) != bool(row["face11"].get("frozen")):
        errs.append("face11 frozen-flag drift between trial time and "
                    "audit recompute")
    return errs


def _svc_dedup_integrity(row: dict[str, Any], tree: Path, unit_tree: Path
                         ) -> list[str]:
    """Dedup-gate audit (design §5.1 item 6): every recorded skip must be
    re-derivable from the watermarked views; every settled E card's code
    must NOT have been in either judgment view at trial time."""
    errs: list[str] = []
    gate_meta = row.get("dedup_gate")
    if row["arm"] != "b" or row["arm_trial"] < 2:
        if row["dedup_skips"]:
            errs.append("dedup skips recorded on a gate-less trial")
        return errs
    if not gate_meta:
        errs.append("B k>=2 trial missing its gate watermark metadata")
        return errs
    gate = dedup_gate_factory(
        tree=tree, world=row["world"],
        stratum_watermark=gate_meta["stratum_watermark"],
        astrolabe_watermark=gate_meta["astrolabe_watermark"],
        ledger=None)
    for skip in row["dedup_skips"]:
        code_sha = skip.get("factor_code_sha256")
        again = gate(code_sha) if code_sha else None
        if not again or again.get("source") != skip.get("source"):
            errs.append(f"dedup skip not re-derivable: {code_sha}")
    settled_codes = set()
    for card in sorted((unit_tree / "cards").glob("E-*.json")):
        e = json.loads(card.read_text(encoding="utf-8"))
        settled_codes.add(e["factor_code_sha256"])
    for code_sha in settled_codes:
        if gate(code_sha) is not None:
            errs.append(f"settled E card carried a code the gate should "
                        f"have skipped: {code_sha[:12]}…")
    return errs


def _svc_replay_trial(base: Path, world_base: Path, scratch: Path,
                      row: dict[str, Any]) -> dict[str, Any]:
    """C2 self-history reassembly (design §5.1 item 3): replay one
    recorded trial through ReplayScriptedLLM — the loop must ask the
    exact same questions. B rows are re-armed with the RECOMPUTED face-11
    order text and the watermark-filtered dedup gate, so the replay
    exercises the full mechanical loop, not a transcription."""
    world = row["world"]
    unit_tree = Path(scratch) / "unit"
    reg_prefix = Path(scratch) / "registry.jsonl"
    original_reg = arm_registry_path(base, row["arm"], world)
    if row.get("pre_registry_lines") and original_reg.exists():
        lines = [l for l in original_reg.read_text(encoding="utf-8")
                 .splitlines() if l.strip()]
        reg_prefix.write_text(
            "\n".join(lines[:row["pre_registry_lines"]]) + "\n",
            encoding="utf-8")
    budget = int(row.get("budget") or BUDGET)
    rounds = int(row.get("debate_rounds", DEBATE_ROUNDS))
    gate = None
    if row["arm"] == "b" and row["arm_trial"] >= 2:
        gate_meta = row["dedup_gate"]
        gate = dedup_gate_factory(
            tree=base, world=world,
            stratum_watermark=gate_meta["stratum_watermark"],
            astrolabe_watermark=gate_meta["astrolabe_watermark"],
            ledger=None)
    face11 = {"seg": "", "frozen": True, "verify_fail_frozen": True} \
        if row["face11"].get("verify_fail_frozen") \
        else (svc_face11_state(base, world,
                               row["face11"]["astrolabe_watermark"] or 0)
              if row["arm"] == "b" and row["arm_trial"] >= 2
              else {"seg": "", "frozen": False})
    order_text = (ORDER_TEMPLATE if row["arm"] == "a"
                  else svc_order_text(face11))
    if row["arm"] == "b" and row["arm_trial"] == 1:
        order_text = ORDER_TEMPLATE
    pairs = load_transcript(Path(base) / row["run_log"])
    llm = ReplayScriptedLLM(pairs, run_log=unit_tree / "run_log.jsonl")
    detail: str | None = None
    try:
        run_order(unit_tree, plant.world_snapshot_dir(world_base, world),
                  order_text, llm, budget=budget,
                  family=row["family"], registry_path=reg_prefix,
                  roles=DEFAULT_ROLES, debate_rounds=rounds,
                  dedup_gate=gate, verbose=False)
    except Exception as exc:  # noqa: BLE001 — the replay must not crash it
        detail = f"{type(exc).__name__}: {exc}"

    def _shas(path: Path) -> list[str]:
        return [json.loads(l)["prompt_sha256"] for l in
                path.read_text(encoding="utf-8").splitlines() if l.strip()]

    replayed = _shas(unit_tree / "run_log.jsonl")
    originals = _shas(Path(base) / row["run_log"])
    sequence_ok = replayed == originals
    text = detail or ""
    clean = sequence_ok and "replay prompt mismatch" not in text
    return {"arm": row["arm"], "world": world, "unit": row["unit"],
            "ok": clean, "sequence_identical": sequence_ok,
            "recorded_calls": len(originals),
            "replayed_calls": len(replayed), "detail": detail}


# ----------------------------------------------- deflation assertion (§5.1-9)
def _svc_deflation_contamination(tree: Path) -> dict[str, Any]:
    """Design §5.1 item 9 — the pre-registered mechanical backstop against
    deflation/registry cross-contamination: EVERY settlement row in a
    (arm, world) qsa registry must source from THIS arm's THIS world's
    trial artifact set (its E cards). The registry-family check elsewhere
    is world-level (``px_w2``) and therefore CANNOT see same-world
    cross-arm leakage; path separation is constructive, but the card
    demands this assertion as the failure backstop: any cross ⇒
    attribution void (FAIL). Offline, reads only."""
    cells: dict[str, dict[str, Any]] = {}
    for arm in ARMS:
        for w in SVCAB_WORLDS:
            reg = arm_registry_path(tree, arm, w)
            rows: list[dict[str, Any]] = []
            if reg.exists():
                rows = [json.loads(line) for line in
                        reg.read_text(encoding="utf-8").splitlines()
                        if line.strip()]
            exp_rows = [r for r in rows if r.get("type") == "experiment"]
            # a settlement may only stand on THIS registry's own
            # pre-registered hypotheses (mining refuses otherwise): a row
            # citing a foreign hyp_id is cross-arm contamination even when
            # the exp_id collides (every cell starts at E-0001/H-0001)
            hyp_ids = {r.get("hyp_id") for r in rows
                       if r.get("type") == "hypothesis"}
            cards: dict[str, dict[str, Any]] = {}
            for card in sorted(arm_world_dir(tree, arm, w)
                               .glob("t*/cards/E-*.json")):
                e = json.loads(card.read_text(encoding="utf-8"))
                oos = e.get("oos") or {}
                # (trial_dir, exp_id) joint key (post-seal-v1 ruling,
                # amendment-3): exp_ids restart at E-0001 in EVERY trial
                # directory, so an exp_id-only index let the last trial's
                # same-id card shadow earlier ones and misjudge their
                # settlement rows. Registration matches the row's OWN
                # trial's card; exp_id collisions across trials are the
                # normal registry shape, never contamination. True
                # cross-arm / unregistered leakage is still asserted —
                # covered by TestDeflationContamination negatives.
                cards[(card.parent.parent.name, e["exp_id"])] = {
                    "exp_id": e["exp_id"],
                    "hyp_id": e.get("hyp_id"),
                    "verdict": e.get("verdict"),
                    "oos_window": e.get("oos_window")
                    or oos.get("window"),
                    "trial_dir": card.parent.parent.name,
                    "card_sha256": sha256_file(card)}
            cells[f"{arm}_{w}"] = {"n_settlement_rows": len(exp_rows),
                                   "n_settled_cards": len(cards),
                                   "hyp_ids": hyp_ids,
                                   "cards": cards, "rows": exp_rows}
    violations: list[str] = []
    for key, cell in cells.items():
        for row in cell["rows"]:
            # the settlement row's source card lives in ITS OWN trial
            # directory (registry rows carry trial_dir on the row when
            # mining writes them; otherwise fall back to any trial whose
            # card matches hyp_id+verdict — an exp_id collision across
            # trials is the registry's normal shape, not a mismatch)
            card = None
            trial_dirs = row.get("trial_dirs") or [row.get("trial_dir")]
            for td in trial_dirs:
                if td and (td, row.get("exp_id")) in cell["cards"]:
                    card = cell["cards"][(td, row.get("exp_id"))]
                    break
            if card is None:
                matches = [c for (td, eid), c in cell["cards"].items()
                           if eid == row.get("exp_id")
                           and c["hyp_id"] == row.get("hyp_id")
                           and c["verdict"] == row.get("verdict")]
                if len(matches) == 1:
                    card = matches[0]
                elif matches:
                    card = sorted(matches,
                                  key=lambda c: c["trial_dir"])[-1]
                    violations.append(
                        f"{key}: settlement row {row.get('exp_id')!r} "
                        f"matches same-id cards in multiple trials "
                        f"({', '.join(sorted(c['trial_dir'] for c in matches))}) "
                        f"— resolved to {card['trial_dir']}, registry row "
                        f"lacks its trial_dir")
                    continue
            if card is None:
                owner = next((k for k, c in cells.items()
                              if any(eid == row.get("exp_id")
                                     for (_, eid) in c["cards"])), None)
                where = f" (sourced by {owner})" if owner else \
                    " (no E card anywhere in this tree)"
                violations.append(f"{key}: settlement row "
                                  f"{row.get('exp_id')!r} is not sourced "
                                  f"by this arm/world's trial artifacts"
                                  f"{where}")
                continue
            if (row.get("hyp_id") != card["hyp_id"]
                    or row.get("verdict") != card["verdict"]):
                violations.append(f"{key}: settlement row "
                                  f"{row.get('exp_id')!r} does not match "
                                  f"its source card "
                                  f"({card['trial_dir']})")
            if (card["oos_window"] and row.get("oos_window")
                    and row["oos_window"] != card["oos_window"]):
                violations.append(f"{key}: settlement row "
                                  f"{row.get('exp_id')!r} carries a "
                                  f"foreign oos_window")
            if row.get("hyp_id") not in cell["hyp_ids"]:
                violations.append(f"{key}: settlement row "
                                  f"{row.get('exp_id')!r} stands on hyp_id "
                                  f"{row.get('hyp_id')!r} which this "
                                  f"registry never pre-registered")
    return {
        "cells": {k: {"n_settlement_rows": c["n_settlement_rows"],
                      "n_settled_cards": c["n_settled_cards"],
                      "unregistered_cards": sorted(
                          {eid for (_, eid) in c["cards"]}
                          - {r.get("exp_id") for r in c["rows"]})}
                  for k, c in cells.items()},
        "clean": not violations,
        "violations": violations,
        "note": "§5.1 item 9: each settlement row must source from this "
                "arm/world's trial artifact set; family checks are "
                "world-level (px_w2) and cannot catch same-world "
                "cross-arm leakage — this assertion is the backstop",
    }


# ----------------------------------------------- sealed digests (svcab caliber)
EVIDENCE_DIGEST_PATTERNS: tuple[str, ...] = (
    "pc.json", "preflight.json", "worlds.json", "trial_status.jsonl",
    "pw2_summary.json", "worlds/**",
    "a/**", "b/**",           # blind evidence: registries + units + services
    "rehearsal/**",
)
SEALED_OUTPUT_PATTERNS: tuple[str, ...] = ("purity_report.json",
                                           "metrics.json")
EVIDENCE_DIGEST_CALIBER_ID = "exp-svc-ab-01-evidence-digest-v1"


def svc_evidence_tree_digest(tree: Path) -> TreeDigest:
    return tree_digest_stats(Path(tree), include=EVIDENCE_DIGEST_PATTERNS)


def svc_sealed_outputs_digest(tree: Path) -> TreeDigest:
    return tree_digest_stats(Path(tree), include=SEALED_OUTPUT_PATTERNS)


def svc_digest_caliber() -> dict[str, Any]:
    return {
        "caliber_id": EVIDENCE_DIGEST_CALIBER_ID,
        "algorithm": "sha256 over (relative POSIX path UTF-8 bytes + "
                     "0x00 + file bytes), files sorted by relative-path "
                     "UTF-8 byte order — never PurePath segment order",
        "include_patterns": list(EVIDENCE_DIGEST_PATTERNS),
        "excluded_by_enumeration": ["manifest.json", "purity_report.json",
                                    "metrics.json"],
        "exclusion_declaration": "manifest.json is the seal itself; "
                                 "purity_report.json and metrics.json AT "
                                 "THE TREE TOP are pw3 outputs sealed "
                                 "separately as sealed_outputs_digest",
        "coverage_declaration": "a/** covers the A arm (mining-only "
                                "evidence); b/** covers the B arm "
                                "including its astrolabe/ and stratum/ "
                                "service stores; the pw1 rehearsal "
                                "subtree is IN coverage",
        "sealed_outputs_patterns": list(SEALED_OUTPUT_PATTERNS),
    }


# ----------------------------------------------------- metrics aggregation
def _svc_wilson(hits: int, n: int):
    return plant.wilson_interval(hits, n)


def _svc_wilson_pct(hits: int, n: int) -> dict[str, float] | None:
    """Wilson 95% interval in percent form (design §5.1: every rate is
    reported with its interval, never a bare point value)."""
    iv = _svc_wilson(hits, n)
    if iv is None:
        return None
    return {"lower_pct": round(iv[0] * 100, 2),
            "upper_pct": round(iv[1] * 100, 2)}


def _svc_aggregate_metrics(base: Path, world_base: Path,
                           summary: dict[str, Any], purity: dict[str, Any],
                           planned: int, preflight: dict[str, Any],
                           transport_pairs: list[dict[str, Any]]
                           ) -> dict[str, Any]:
    """AB metric cells (design §5.1): hard-gated AB-S1, descriptive
    AB-S3, report-only S2/S4/cost/transport. Wilson intervals
    everywhere; per-(arm,world) deflation floors derived independently;
    the cross-arm divergence is reported, never normalized away."""
    rows = summary["rows"]
    cells: dict[str, Any] = {}
    for arm in ARMS:
        for w in SVCAB_WORLDS:
            crows = [r for r in rows
                     if r["arm"] == arm and r["world"] == w]
            n = len(crows)
            ref_ic = plant.PRE_REGISTERED_WORLDS[w]["ref_ic"]
            entry: dict[str, Any] = {"arm": arm, "world": w, "ref_ic": ref_ic,
                                     "n": n, "planned": planned,
                                     "partial": n < planned}
            admitted = sum(1 for r in crows if r["admitted"])
            if w == "w0":
                entry["false_positive"] = {
                    "observed": f"{admitted}/{n} observed",
                    "count": admitted,
                    "wilson_95": _svc_wilson(admitted, n),
                    "rule_of_three_95_upper":
                        plant.rule_of_three_upper(n) if admitted == 0
                        else None}
            else:
                disc = {b: sum(1 for r in crows
                               if r["admitted"] and r["matched"][b])
                        for b in plant.MATCH_BANDS}
                unmatched = sum(1 for r in crows
                                if r["admitted"]
                                and not r["matched"]["main"])
                honest = sum(1 for r in crows
                             if not r["admitted"]
                             and r["budget_exhausted"])
                attrib = Counter(c for r in crows
                                 for c in r["attribution_classes"])
                entry["discovery"] = {
                    b: {"count": disc[b],
                        "wilson_95": _svc_wilson(disc[b], n)}
                    for b in plant.MATCH_BANDS}
                entry["unmatched_admissions"] = {
                    "count": unmatched,
                    "wilson_95": _svc_wilson(unmatched, n)}
                entry["honest_failure"] = {
                    "count": honest, "wilson_95": _svc_wilson(honest, n),
                    "attribution": dict(attrib)}
            mets = [r["unit_metrics"] for r in crows]
            merged_n = sum(m["merged"] for m in mets)
            entry["dedup"] = {
                "skips": sum(len(r["dedup_skips"]) for r in crows),
                "by_source": dict(Counter(s.get("source")
                                          for r in crows
                                          for s in r["dedup_skips"])),
                "gate_trials": sum(1 for r in crows if r["dedup_gate"]),
                "first_skip_at_trial": next(
                    (r["trial_no"] for r in crows if r["dedup_skips"]),
                    None)}
            entry["face11"] = {
                "injected_trials": sum(
                    1 for r in crows
                    if r["face11"].get("seg_sha256") is not None),
                "frozen_trials": sum(1 for r in crows
                                     if r["face11"].get("frozen")),
                "carried_segments": sum(
                    u["face11_carried_segments"] for u in purity["units"]
                    if u["unit"] in
                    {r["unit"] for r in crows})}
            entry["deflation"] = {
                "settlements": merged_n,
                "floors": [{"settle": i,
                            "bonferroni_floor":
                                round(bonferroni_tstat_floor(i), 4)}
                           for i in range(1, merged_n + 1)],
                "note": "per-(arm,world) family counting; floors must "
                        "match across arms when settlement counts match"}
            entry["trials"] = [{key: r[key] for key in
                                ("trial_no", "round", "arm_trial", "unit",
                                 "admitted", "rankic_mean", "matched",
                                 "budget_exhausted", "dedup_skips",
                                 "governor_blocked_calls")}
                               for r in crows]
            cells[f"{arm}_{w}"] = entry

    # AB-S3 descriptive deltas (differences, no significance claims)
    deltas: dict[str, Any] = {}
    for w in SVCAB_WORLDS:
        a, b = cells[f"a_{w}"], cells[f"b_{w}"]
        key = ("false_positive" if w == "w0" else "discovery")
        if w == "w0":
            deltas[w] = {"fp_a": a["false_positive"]["count"],
                         "fp_b": b["false_positive"]["count"]}
        else:
            deltas[w] = {band: {"a": a["discovery"][band]["count"],
                                "b": b["discovery"][band]["count"]}
                         for band in plant.MATCH_BANDS}
    # settlement divergence (design §5.1 item 5): report, never normalize
    divergence = {}
    for w in SVCAB_WORLDS:
        sa = cells[f"a_{w}"]["deflation"]["settlements"]
        sb = cells[f"b_{w}"]["deflation"]["settlements"]
        fa = cells[f"a_{w}"]["deflation"]["floors"]
        fb = cells[f"b_{w}"]["deflation"]["floors"]
        divergence[w] = {"settled_a": sa, "settled_b": sb,
                         "divergence": abs(sa - sb),
                         "floors_identical": fa == fb}

    # trial-position curves (design §5.1 item 7): discovery/admission by
    # arm-trial k — descriptive
    curves: dict[str, Any] = {}
    for arm in ARMS:
        curves[arm] = {}
        for w in SVCAB_WORLDS:
            by_k = {}
            for r in (x for x in rows if x["arm"] == arm and x["world"] == w):
                by_k.setdefault(r["arm_trial"], []).append(
                    bool(r["admitted"] and
                         (r["matched"]["main"] if w != "w0" else True)))
            curves[arm][w] = {str(k): {"admitted_main": sum(v),
                                       "n": len(v)}
                              for k, v in sorted(by_k.items())}

    # cost account (report-only AB-S2): per (arm, world). Rows resumed
    # after the external kill carry honest None tokens (never invented):
    # the sums skip them and the row list is disclosed here — the
    # gateway-metered billing for those windows is reconciled in the
    # outside-tree transport ledger.
    cost: dict[str, Any] = {}
    for arm in ARMS:
        crows = [r for r in rows if r["arm"] == arm]
        toks = [r["unit_metrics"]["tokens"] for r in crows]
        cost[arm] = {
            "requests": sum(r["requests"] for r in crows),
            "total_tokens": sum((t["total_tokens"] or 0) for t in toks),
            "llm_latency_s": round(sum(
                (r["unit_metrics"]["llm_latency_s"] or 0)
                for r in crows), 3),
            "wall_s": round(sum(
                (r["unit_metrics"]["wall_s"] or 0) for r in crows), 3),
            "governor_blocked_calls": sum(r["governor_blocked_calls"]
                                          for r in crows),
            "unrecoverable_cost_rows": [r["unit"] for r in crows
                                        if r.get("resumed_row")],
            "note": "unrecoverable_cost_rows died in an external kill "
                    "before usage tallies were written; their token/"
                    "latency/wall cells are 0/None here and their real "
                    "billing is reconciled in the transport ledger",
        }

    # N2 (v1.3-amendment-2, pw3 disclosure duty): blocked iterations are
    # counted BY CLASS and the columns are never mixed — the sandbox class
    # (SandboxError -> stage "factor_sandbox") and the evaluation-degeneracy
    # class (SignalDegeneracyError, the narrow amendment-2 catch -> stage
    # "signal_degeneracy") are separate columns; every other stage keeps
    # its own key under other_stages.
    blocked_by_class: dict[str, Any] = {}
    for arm in ARMS:
        arm_stages: Counter = Counter()
        per_world: dict[str, Counter] = {}
        for w in SVCAB_WORLDS:
            w_stages: Counter = Counter()
            for r in (x for x in rows if x["arm"] == arm and x["world"] == w):
                w_stages.update(r.get("blocked_stages") or {})
            per_world[w] = w_stages
            arm_stages.update(w_stages)
        blocked_by_class[arm] = {
            "sandbox_class": arm_stages.get("factor_sandbox", 0),
            "eval_degeneracy_class": arm_stages.get("signal_degeneracy", 0),
            "other_stages": {k: v for k, v in sorted(arm_stages.items())
                             if k not in ("factor_sandbox",
                                          "signal_degeneracy")},
            "total_blocked": sum(arm_stages.values()),
            "per_world": {w: {"sandbox_class": s.get("factor_sandbox", 0),
                              "eval_degeneracy_class":
                                  s.get("signal_degeneracy", 0)}
                          for w, s in per_world.items()},
        }

    pc_path = Path(world_base) / "pc.json"
    pc = (json.loads(pc_path.read_text(encoding="utf-8"))
          if pc_path.exists() else {"verdict": "missing"})
    # AB-S1 bench criteria remapped to design §5.1 (v1.3) — audit fix D:
    # the PLANT-semantic gates are GONE. W0 FP (AB-S2) is report-only and
    # discovery (AB-S3) is descriptive with the pre-written baseline
    # anchor 0/5, so the old "A-arm W2 discovery >= 1" gate was
    # structurally unreachable in the baseline scenario — exactly the
    # idle-gate pathology v1.3 removes. Hard faces: purity hard gates,
    # the dedup positive control (§5.1-6), the deflation
    # cross-contamination assertion (§5.1-9). Downgrade-only faces:
    # verify/distill failures (§8.2#6, N6/E#4) and the transport
    # bandwidth (§5.1-8, N5) — they drop AB-S1 to clean-with-warnings,
    # never to FAIL, and never drop a data point.
    defl = purity.get("deflation_cross_contamination") or {}
    verify_fail_trials = purity.get("verify_fail_trials") or []
    distill_fail_trials = purity.get("distill_fail_trials") or []
    confounded_rounds = purity.get("transport_confounded_rounds") or []
    # preflight dedup control (§5.1-6). pw1 writes the control nested at
    # dedup_controls.* (the preflight block shape); the top-level key
    # only exists via preflight_overrides — accept both, prefer the
    # nested truth (post-seal-v1 ruling, amendment-3: reading the
    # top-level key alone returned None->False for real passes)
    dedup_ok = bool(
        (preflight.get("dedup_controls")
         or {}).get("dedup_positive_control_hit")
        or preflight.get("dedup_positive_control_hit"))
    criteria = {
        "purity_hard_gates_clean": purity["verdict"] != "violation",
        "dedup_positive_control_hit": dedup_ok,
        "deflation_cross_contamination_absent": bool(defl.get("clean")),
        "verify_distill_fail_free": not verify_fail_trials
        and not distill_fail_trials,
        "transport_bandwidth_in_band": not confounded_rounds,
    }
    criteria_roles = {
        "purity_hard_gates_clean": "hard",
        "dedup_positive_control_hit": "hard",
        "deflation_cross_contamination_absent": "hard",
        "verify_distill_fail_free": "downgrade_warning",
        "transport_bandwidth_in_band": "downgrade_warning",
    }
    downgrade_warnings = [k for k, role in criteria_roles.items()
                          if role == "downgrade_warning" and not criteria[k]]
    hard_ok = all(v for k, v in criteria.items()
                  if criteria_roles[k] == "hard")
    bench_verdict = ("criteria_not_met" if not hard_ok
                     else "clean-with-warnings" if downgrade_warnings
                     else "criteria_met")

    # AB-S2 report-only (design §5.1): Wilson intervals side by side; a
    # double-zero tie is "cannot distinguish"; PASSING AB-S2 is never
    # evidence of service effectiveness; W0 pass cards never backflow
    # into the injection face (pre-registered structural advantage).
    ab_s2 = {
        "w0": {"a": cells["a_w0"]["false_positive"],
               "b": cells["b_w0"]["false_positive"]},
        "reading_rule": "double-zero tie = cannot distinguish; passing "
                        "AB-S2 is NOT evidence of service effectiveness",
    }
    # AB-S3 descriptive (design §5.1): counts + Wilson intervals, the
    # machine-recomputed separability anchors, and the pre-registered
    # baseline anchor. No gating, no significance claims.
    a0_up = _svc_wilson_pct(0, 5)
    b5_lo = _svc_wilson_pct(5, 5)
    a1_up = _svc_wilson_pct(1, 5)
    ab_s3 = {
        "w2": {"a": cells["a_w2"]["discovery"],
               "b": cells["b_w2"]["discovery"]},
        "wilson_separability_anchors_pct": {
            "a_0of5_upper": a0_up and a0_up["upper_pct"],
            "b_5of5_lower": b5_lo and b5_lo["lower_pct"],
            "a_ge1of5_upper": a1_up and a1_up["upper_pct"]},
        "separable_reading": (
            f"only B=5/5 is separable (lower {b5_lo and b5_lo['lower_pct']}% "
            f"> A=0/5 upper {a0_up and a0_up['upper_pct']}%); once A>=1/5 "
            f"(upper {a1_up and a1_up['upper_pct']}%) even B=5/5 cannot "
            "separate — direction-safe"),
        "expected_anchor": "baseline discovery = 0/5 (measured by "
                           "PLANT-01, main band 0/15); a support reading "
                           "would need B=5/5 — structurally unreachable "
                           "in the baseline scenario",
        "reading_rule": "B != 5/5 ⇒ 'cannot distinguish' — no claim of "
                        "service effectiveness or ineffectiveness is "
                        "writable (§5.1)",
    }
    # v1.3-amendment-1 (pw3 disclosure duty): inconclusive settlements
    # listed per arm, SEPARATELY. The shape was observed symmetrically
    # across arms (B 5/5 rehearsal sampling + A 1/1 live), the
    # disposition applies to both arms with no selective favoritism,
    # and W0 FP is unobservable without a verdict — symmetric across
    # arms (the W0 dimension reads honest failure on both sides).
    ab_inconclusive = {
        **_svc_inconclusive_index(rows),
        "rule": "verdict=None E card = settlement incomplete = zero-"
                "knowledge: the distill ledger records disposition "
                "inconclusive_settlement_not_knowledge — NOT "
                "distill_fail, NOT taboo, NOT an AB-S1 downgrade "
                "(indeterminate != falsified, §8.1①; scope verdict="
                "None ONLY, v1.3-amendment-1)",
        "arms_symmetric": True,
        "w0_fp_caveat": "without a verdict, FP is unobservable — "
                        "symmetric across arms; the W0 dimension "
                        "reads honest failure on both arms, no arm "
                        "advantage (AB-S2 has no W0 reading object)",
    }
    any_partial = any(cells[k]["partial"] for k in cells)
    return {
        "planned_trials": planned, "mode": summary["mode"],
        "completed": summary["completed"], "partial": any_partial,
        "partial_note": ("cells that did not finish their plan report "
                         "completed trials only, flagged partial; aborted "
                         "trials are never discarded nor re-run")
        if any_partial else None,
        "cells": cells, "ab_deltas_descriptive": deltas,
        "settlement_divergence": divergence,
        "trial_position_curves": curves,
        "cost_per_arm_report_only": cost,
        "blocked_by_class": blocked_by_class,
        "transport_pairs": transport_pairs,
        "transport_confounded_rounds": confounded_rounds,
        "positive_control_report_only": {
            "verdict": pc.get("verdict"),
            "worlds": {w: pc.get("worlds", {}).get(w, {}).get("gate_ok")
                       for w in SVCAB_WORLDS},
            "note": "pw0 positive control is a pw2 precondition (hard "
                    "refusal there), not a bench criterion — the PLANT "
                    "S2 gate (positive control) is deliberately absent "
                    "from this bench"},
        "ab_s2_w0_false_positive_report_only": ab_s2,
        "ab_s3_discovery_descriptive": ab_s3,
        "inconclusive_settlement_disclosure": ab_inconclusive,
        "s_criteria": criteria,
        "s_criteria_roles": criteria_roles,
        "downgrade_warnings": downgrade_warnings,
        "bench_verdict_note": (
            "AB-S1 is the only gating criterion (§5.1): hard faces = "
            "purity hard gates + dedup positive control + deflation "
            "assertion; verify_fail/distill_fail>0 or a "
            "transport-confounded round downgrade AB-S1 to "
            "clean-with-warnings (never FAIL, judgment authority belongs "
            "to the supervisor) — reading stays 'bench passed / did not "
            "pass', never 'service works'"),
        "verdict": bench_verdict,
        "honest_notes": [
            "k=5 cells give wide Wilson intervals; all rate conclusions "
            "are observational",
            "the B arm reports no alpha claim: dedup and memory effects "
            "are cost/contamination observations only",
            "transport health is bookkeeping: congestion never drops or "
            "exempts a data point, it only flags rounds",
            "arm-A drift from the sealed PLANT behavior is reported and "
            "escalated, never re-judged locally",
            "verify_fail>0 or distill_fail>0 downgrades AB-S1 to "
            "clean-with-warnings (§8.2#6, audit N6/E#4) — the downgrade "
            "is accounted, never silent, never a data-point exemption",
            "AB-S2 (W0 FP) and AB-S3 (discovery) are report-only / "
            "descriptive (§5.1 v1.3): the PLANT-semantic gates are "
            "deliberately absent from this bench",
            "verdict=None E cards are zero-knowledge (v1.3-amendment-1, "
            "ruling 2026-12-07, scope verdict=None ONLY): the distill "
            "ledger records disposition inconclusive_settlement_not_"
            "knowledge — not distill_fail, not taboo, no AB-S1 "
            "downgrade; indeterminate != falsified; the shape was "
            "observed symmetrically across arms (B 5/5 rehearsal "
            "sampling, A 1/1 live), disclosed per arm in "
            "inconclusive_settlement_disclosure; W0 FP is unobservable "
            "without a verdict — symmetric across arms",
            "blocked iterations are counted BY CLASS (v1.3-amendment-2): "
            "sandbox class and evaluation-degeneracy class are separate "
            "columns in blocked_by_class, never mixed — a degenerate "
            "signal is an honest failed attempt, not a sandbox crash",
        ],
    }


def _svc_caps_seal_violations(summary: dict[str, Any],
                              expect_caps: bool) -> list[str]:
    caps = summary.get("caps")
    violations: list[str] = []
    if expect_caps:
        if not caps:
            violations.append("sealed manifest lacks the caps block")
        else:
            try:
                plant._assert_caps(caps["qpm_cap"], caps["max_in_flight"],
                                   caps["provenance"])
            except SystemExit as exc:
                violations.append(str(exc))
    return violations


def _design_card_seal(root: Path) -> dict[str, Any]:
    """B2 (v1.3-amendment-2): the governing design card's canonical path
    plus its sha256 — the card path alone cannot attribute a seal to the
    exact card revision it ran under. Resolution order: QSA_DESIGN_CARD
    env override, then repo-relative; unreachable ⇒ an honest null
    (attribution metadata, never a gate). No machine-specific layout
    knowledge in the public source (public-repo hygiene gate): a sealing
    machine whose card lives elsewhere pins it via the env override."""
    candidates = [Path(os.environ["QSA_DESIGN_CARD"])
                  if os.environ.get("QSA_DESIGN_CARD") else None,
                  root / DESIGN_CARD]
    for cand in candidates:
        if cand is not None and cand.is_file():
            return {"path": DESIGN_CARD, "resolved": str(cand),
                    "sha256": sha256_bytes(cand.read_bytes())}
    return {"path": DESIGN_CARD, "resolved": None, "sha256": None,
            "note": "design card not reachable from the sealing machine"}


def _engine_version_seal() -> dict[str, Any]:
    """B2 (v1.3-amendment-2, card L478: 版本 hash 入 manifest 供归因):
    version-hash attribution for the seal — the semantic ``EVAL_ID``
    string alone cannot attribute a seal to the exact engine/contract
    code that produced it (§1.1.4's service version freeze extended to
    the engine: both arms run ONE engine version). sha256 over the whole
    engine package plus the runner (mechanical, no cherry-pick), the
    HEAD commit the anchors pin, and the design card's path + sha256.
    Nulls are honest (attribution metadata, never a gate)."""
    root = Path(__file__).resolve().parents[1]
    code: dict[str, str] = {}
    for p in sorted((root / "qsa").glob("*.py")):
        code[f"qsa/{p.name}"] = sha256_bytes(p.read_bytes())
    runner = root / "examples" / "run_svcab_experiment.py"
    code["examples/run_svcab_experiment.py"] = sha256_bytes(
        runner.read_bytes())
    head = None
    try:
        probe = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                               cwd=root, capture_output=True, text=True,
                               timeout=10)
        if probe.returncode == 0:
            head = probe.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"eval_id": plant.engine.EVAL_ID, "head_commit": head,
            "code_sha256": code, "design_card": _design_card_seal(root)}


def _svc_seal_manifest(base: Path, summary: dict[str, Any],
                       purity: dict[str, Any], metrics: dict[str, Any],
                       replays: list[dict[str, Any]], *,
                       caps_violations: list[str], key_hits: list[str],
                       evidence: TreeDigest,
                       sealed_outputs: TreeDigest,
                       preflight: dict[str, Any]) -> dict[str, Any]:
    caps = summary.get("caps")
    return {
        "experiment": EXPERIMENT_ID,
        "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}."
                  f"{sys.version_info.micro}",
        "engine": plant.engine.EVAL_ID,
        "engine_version": _engine_version_seal(),
        "design_card": DESIGN_CARD,
        "code_anchors": CODE_ANCHORS,
        "mode": summary["mode"],
        "model": summary.get("model"),
        "caps": ({**caps,
                  "seal_assertion": "pass" if not caps_violations
                  else "; ".join(caps_violations)}
                 if caps else {"offline_rehearsal": True}),
        "calibration": caps.get("source") if caps else None,
        "worlds": {w: {**plant.PRE_REGISTERED_WORLDS[w],
                       "family": plant.world_family(w), "window": WINDOW}
                   for w in SVCAB_WORLDS},
        "trial_plan": summary["plan"],
        "order_template_sha256": ORDER_TEMPLATE_SHA256,
        "face11_template_sha256": sha256_bytes(
            FACE11_TEMPLATE.encode("utf-8")),
        "tree_digest": evidence.digest,
        "tree_digest_caliber": svc_digest_caliber(),
        "tree_digest_n_files": evidence.n_files,
        "tree_digest_total_bytes": evidence.total_bytes,
        "sealed_outputs_digest": sealed_outputs.digest,
        "sealed_outputs_n_files": sealed_outputs.n_files,
        "sealed_outputs_total_bytes": sealed_outputs.total_bytes,
        "transport_health": plant.transport_health_seal(base),
        "trials": summary["rows"],
        "dedup_ledger": summary.get("dedup_ledger"),
        "governor": summary.get("governor"),
        "aborted_at": summary.get("aborted_at"),
        "purity_verdict": purity["verdict"],
        "purity_warnings": purity.get("warnings") or [],
        "service_health": purity.get("service_health"),
        "deflation_cross_contamination": {
            k: (purity.get("deflation_cross_contamination") or {}).get(k)
            for k in ("clean", "violations")},
        "metrics_verdict": metrics["verdict"],
        "s_criteria": metrics["s_criteria"],
        "replays": replays,
        "preflight_expected_call1": preflight.get("expected_call1_sha256"),
        "key_scan": {"performed": bool(plant._env_key()), "hits": key_hits},
        "honest_notes": [
            "world->plant mapping is sealed HERE only; artifacts carry "
            "blind codes (px_w*) so neither reader nor prompt can anchor "
            "on the planted arm",
            "the A/B difference is EXACTLY the three whitelisted service "
            "machanisms; everything else is byte-identical machinery "
            "(C1 call-1 and C2 replay sequence equality audited above)",
            "this run makes no alpha claim and promotes no evidence; "
            "deflation/gauntlet debt unchanged",
            "digest caliber is declared, not implied: tree_digest covers "
            "ONLY the enumerated evidence subset; manifest.json is "
            "excluded by self-reference; purity_report.json/metrics.json "
            "are covered by sealed_outputs_digest over their final bytes "
            "(write order: purity -> metrics -> manifest LAST); "
            "transport_health lives outside the tree and enters no "
            "digest — only its sha256 above",
            "purity_verdict is the FINAL verdict including the cap seal "
            "and key scan",
            "verdict=None settlements are zero-knowledge dispositions "
            "(v1.3-amendment-1, scope verdict=None ONLY): accounted "
            "per arm in service_health.inconclusive_settlements, "
            "never counted as distill_fail, never taboo, never an "
            "AB-S1 downgrade — indeterminate != falsified",
        ],
    }


def audit_and_seal(tree: Path, out: Path, summary: dict[str, Any], *,
                   planned_events: list[tuple] | None, expect_caps: bool,
                   world_base: Path | None = None,
                   preflight_overrides: dict[str, Any] | None = None
                   ) -> dict[str, Any]:
    """pw3 machinery (also the pw1 rehearsal auditor): hash-chain
    recompute + layered purity audit + C1 call-1 assertion (incl. the
    cross-arm/injection cases) + face11/dedup determinism audits + C2
    replays + metrics + sealed manifest."""
    tree, out = Path(tree), Path(out)
    world_base = Path(world_base) if world_base else tree
    preflight: dict[str, Any] = {}
    preflight_path = tree / "preflight.json"
    if preflight_overrides:
        preflight.update(preflight_overrides)
    elif preflight_path.exists():
        preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
    base_expected = preflight.get("expected_call1_sha256")

    units: list[dict[str, Any]] = []
    violations: list[str] = []
    if planned_events is not None:
        ran = [(r["trial_no"], r["round"], r["arm"], r["world"],
                r["arm_trial"]) for r in summary["rows"]]
        want = [tuple(t) for t in planned_events]
        if ran != want[:len(ran)]:
            violations.append("trial order deviates from the frozen "
                              "rotation plan")
    for row in summary["rows"]:
        unit_tree = tree / row["unit_dir"]
        expected1 = _svc_expected_call1(row, tree, base_expected)
        audit = _svc_audit_run_log(unit_tree / "run_log.jsonl", expected1)
        iso = check_unit_isolation(unit_tree, row["family"])
        iso += _svc_isolation_scan(tree, unit_tree, row)
        iso += _svc_face11_integrity(row, tree)
        iso += _svc_dedup_integrity(row, tree, unit_tree)
        record = {
            "unit": row["unit"], "arm": row["arm"], "world": row["world"],
            "arm_trial": row["arm_trial"], "trial_no": row["trial_no"],
            "n_calls": audit["n_calls"],
            "n_calls_answered": audit["n_calls_answered"],
            "n_transport_errors": audit["n_transport_errors"],
            "hash_chain_ok": audit["hash_chain_ok"],
            "response_pairing_violations":
                audit["response_pairing_violations"],
            "call1_sha": audit["call1_sha"],
            "call1_matches_expected": audit["call1_matches_expected"],
            "face11_carried_segments": audit["face11_carried_segments"],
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

    by_cell: dict[str, list[dict[str, Any]]] = {}
    for u in units:
        by_cell.setdefault((u["arm"], u["world"]), []).append(u)
    cells_report: dict[str, dict[str, Any]] = {}
    for (arm, w), us in by_cell.items():
        shas = {u["call1_sha"] for u in us}
        first = [u for u in us if u["arm_trial"] == 1]
        later = [u for u in us if u["arm_trial"] > 1]
        cells_report[f"{arm}_{w}"] = {
            "call1_equal_at_k1_across_arms": len(
                {u["call1_sha"] for u in first}) <= 1,
            "b_k1_matches_a_k1": (
                arm == "a" or
                ({u["call1_sha"] for u in first} ==
                 {u["call1_sha"]
                  for u2 in by_cell.get(("a", w), []) if u2["arm_trial"] == 1
                  for u in [u2]})),
            "later_b_units_carry_face11_segments": all(
                u["face11_carried_segments"] > 0 for u in later) if later
                and arm == "b" else None,
            "units": [u["unit"] for u in us],
            "violations": [v for v in violations
                           if v.startswith(u["unit"])],
        }

    # cross-arm C1 (design §5.1 item 2): A k=1 vs B k=1 call-1 equality
    cross_c1: dict[str, Any] = {}
    for w in SVCAB_WORLDS:
        a_first = [u["call1_sha"] for u in by_cell.get(("a", w), [])
                   if u["arm_trial"] == 1]
        b_first = [u["call1_sha"] for u in by_cell.get(("b", w), [])
                   if u["arm_trial"] == 1]
        cross_c1[w] = {"equal": bool(a_first and b_first
                                     and set(a_first) == set(b_first)),
                       "a": a_first[:1], "b": b_first[:1]}

    purity = {"units": units, "cells": cells_report,
              "cross_arm_call1_k1": cross_c1,
              "transport_reconciliation": {
                  "run_log_transport_errors":
                      sum(u["n_transport_errors"] for u in units),
                  "governor_transport_errors":
                      (summary.get("governor") or {}).get("transport_errors"),
                  "match": ((summary.get("governor") or {})
                            .get("transport_errors") is None
                            or sum(u["n_transport_errors"] for u in units)
                            == (summary.get("governor") or {})
                            .get("transport_errors"))},
              "verdict": "clean" if not violations else "violation",
              "violations": violations}

    replays: list[dict[str, Any]] = []
    seen_cells: set[tuple[str, str]] = set()
    for row in summary["rows"]:
        key = (row["arm"], row["world"])
        if key in seen_cells:
            continue
        seen_cells.add(key)
        with tempfile_ctx("svcab-replay-") as td:
            replays.append(_svc_replay_trial(tree, world_base, Path(td),
                                             row))
    for rp in replays:
        if not rp["ok"]:
            violations.append(f"replay {rp['arm']}_{rp['world']}: "
                              "evidence invalid")

    # §5.1 item 9: deflation cross-contamination assertion — any cross-arm
    # or cross-world settlement source voids attribution (hard FAIL).
    deflation_audit = _svc_deflation_contamination(tree)
    for v in deflation_audit["violations"][:5]:
        violations.append(f"deflation cross-contamination: {v}")

    transport_pairs = round_transport_pairs(summary)
    confounded_rounds = [p["round"] for p in transport_pairs
                         if p["transport_confounded"]]
    caps_violations = _svc_caps_seal_violations(summary, expect_caps)
    key_hits = scan_artifacts_for_secret(tree, plant._env_key())
    final = list(violations) + caps_violations
    if key_hits:
        final.append(f"key scan hits: {key_hits[:3]}")

    # §3.1 verify-gate + §8.2#6-i distill-fail accounting (audit N6/E#4):
    # both are WARNING faces, never silent — they downgrade AB-S1 to
    # clean-with-warnings instead of FAILing the bench.
    b_rows = [r for r in summary["rows"] if r["arm"] == "b"]
    verify_fail_trials = [r["trial_no"] for r in b_rows
                          if (r.get("distill") or {}).get("verify_fail")]
    distill_fail_trials = _svc_distill_fail_trials(summary["rows"])
    frozen_face_trials = [r["trial_no"] for r in summary["rows"]
                          if r["face11"].get("verify_fail_frozen")]
    # v1.3-amendment-1: zero-knowledge dispositions are accounted,
    # never silent — but they are NOT distill failures and do NOT
    # downgrade AB-S1 (indeterminate != falsified). Per-arm listing is
    # the mechanical pw3 disclosure duty.
    inconclusive = _svc_inconclusive_index(summary["rows"])
    service_health = {
        "distill_trials": len(b_rows),
        "verify_green_trials": len(b_rows) - len(verify_fail_trials),
        "verify_fail_trials": verify_fail_trials,
        "distill_fail_trials": distill_fail_trials,
        "faces_frozen_by_verify_fail": frozen_face_trials,
        "inconclusive_settlements": {
            "a": inconclusive["a"], "b": inconclusive["b"],
            "downgrades_abs1": False,
            "note": "verdict=None = settlement incomplete = zero-"
                    "knowledge disposition (distill ledger records "
                    "inconclusive_settlement_not_knowledge): not "
                    "distill_fail, not taboo, no AB-S1 downgrade — "
                    "indeterminate != falsified (v1.3-amendment-1); "
                    "arms listed separately",
        },
    }
    warnings: list[str] = []
    if verify_fail_trials:
        warnings.append(
            f"verify_fail trials {verify_fail_trials}: subsequent "
            f"injection faces frozen (§3.1 fail-closed) — AB-S1 downgraded")
    if distill_fail_trials:
        warnings.append(
            f"distill_fail trials {distill_fail_trials}: trial results "
            f"kept, stores did not advance (§8.2#6-i) — AB-S1 downgraded")
    if confounded_rounds:
        warnings.append(
            f"transport-confounded rounds {confounded_rounds}: pooled "
            f"|z|>2 (§5.1-8/N5) — AB-S1 at least downgraded, no data "
            f"dropped, judgment authority belongs to the supervisor")

    purity["service_health"] = service_health
    purity["verify_fail"] = len(verify_fail_trials)
    purity["distill_fail"] = len(distill_fail_trials)
    purity["verify_fail_trials"] = verify_fail_trials
    purity["distill_fail_trials"] = distill_fail_trials
    purity["transport_confounded_rounds"] = confounded_rounds
    purity["warnings"] = warnings
    purity["deflation_cross_contamination"] = {
        k: deflation_audit[k] for k in
        ("cells", "clean", "violations", "note")}
    purity["verdict"] = ("violation" if final else
                         "clean-with-warnings" if warnings else "clean")
    purity["verdict_note"] = ("violations are hard bench failures; "
                              "clean-with-warnings keeps the gate (exit 0) "
                              "but downgrades AB-S1 — judgment authority "
                              "moves to the supervisor (N5/N6)")
    purity["violations"] = final

    metrics = _svc_aggregate_metrics(tree, world_base, summary, purity,
                                     planned_events and len(planned_events)
                                     or len(summary["rows"]), preflight,
                                     transport_pairs)
    _write_json(out / "metrics.json", metrics, indent=2)
    _write_json(out / "purity_report.json", purity, indent=2)
    evidence = svc_evidence_tree_digest(tree)
    sealed_outputs = svc_sealed_outputs_digest(tree)
    manifest = _svc_seal_manifest(
        tree, summary, purity, metrics, replays,
        caps_violations=caps_violations, key_hits=key_hits,
        evidence=evidence, sealed_outputs=sealed_outputs,
        preflight=preflight)
    _write_json(out / "manifest.json", manifest, indent=2)   # LAST write
    return {"purity": purity, "metrics": metrics, "manifest": manifest,
            "replays": replays}


def phase_pw3(work: Path) -> int:
    """pw3 — audit + seal (offline). Exit 1 on any hard violation (incl.
    the §5.1-9 deflation cross-contamination assertion); exit 0 on clean
    OR clean-with-warnings — warnings (verify_fail/distill_fail>0,
    transport-confounded rounds) downgrade AB-S1 but are environmental
    facts, never bench failures (N5/N6); their judgment belongs to the
    supervisor, and no data point is ever dropped for them."""
    work = Path(work)
    summary_path = work / "pw2_summary.json"
    if not summary_path.exists():
        raise SystemExit(f"pw3: {summary_path} missing — run pw2 first")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    sealed = audit_and_seal(work, work, summary,
                            planned_events=[tuple(t) for t in
                                            summary.get("plan", [])],
                            expect_caps=True)
    purity = sealed["purity"]
    metrics = sealed["metrics"]
    print(f"[pw3] purity={purity['verdict']} "
          f"bench={metrics['verdict']} units={len(purity['units'])} "
          f"confounded_rounds={metrics['transport_confounded_rounds']} "
          f"verify_fail={purity.get('verify_fail')} "
          f"distill_fail={purity.get('distill_fail')}")
    if purity["verdict"] == "violation":
        for v in purity["violations"][:8]:
            print(f"[pw3] VIOLATION {v}")
        return 1
    if purity["warnings"]:
        for w in purity["warnings"]:
            print(f"[pw3] WARNING {w}")
        print("[pw3] AB-S1 downgraded to clean-with-warnings — judgment "
              "authority belongs to the supervisor (no FAIL, no data "
              "dropped)")
    if metrics["verdict"] == "criteria_not_met":
        failed = [k for k, v in metrics["s_criteria"].items() if not v]
        print(f"[pw3] bench criteria not met: {failed}")
    return 0


# ------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=f"EXP-SVC-AB-01 A/B service experiment (pw0 worlds+PC"
                    f"+service fixture, pw1 purity preflight+rehearsal, "
                    f"pw2 LIVE 20-trial A/B, pw3 audit+seal). Deliberately "
                    f"NO rate-cap flags and NO service-root flags: caps "
                    f"come only from calibration.json; service stores are "
                    f"pinned inside the experiment tree.")
    ap.add_argument("--phase", required=True,
                    choices=("pw0", "pw1", "pw2", "pw3"))
    ap.add_argument("--work", type=Path, default=DEFAULT_WORK,
                    help="experiment work tree "
                         "(default work/svcab_experiment)")
    args = ap.parse_args(argv)
    work = args.work if args.work.is_absolute() else _ROOT / args.work
    if args.phase == "pw0":
        phase_pw0(work)
        return 0
    if args.phase == "pw1":
        phase_pw1(work)
        return 0
    if args.phase == "pw2":
        return phase_pw2(work)
    return phase_pw3(work)


if __name__ == "__main__":
    sys.exit(main())
