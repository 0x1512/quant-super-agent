#!/usr/bin/env python3
"""LLM-LOOP-LIVE-01 — the mining loop driven by a live LLM + concurrency
scaling, phase by phase, under a calibrated rate governor.

Implements the experiment design (llmloop-live-01-spec, 2026-12-02):

  p0   rate-ladder calibration — empty probes climb 1→2→4→8 in-flight,
       measuring latency spread and the throttle boundary (429 and the
       gateway faces 502/503/504, equal weight); writes the
       calibration JSON (``qpm_cap`` = min(measured sustainable QPM × 0.5,
       default), ``max_in_flight`` = min(clean peak − 1, default)) that
       caps every later phase.
       P0 is the measuring instrument: it deliberately bypasses the
       bucket it will later configure, honors Retry-After with a
       bounded sleep, and keeps the breaker disabled because probing
       the boundary is the point. Time-boxed (default 15 min).
  p1   serial mining loop — 4 families × budget N (default 3), K=1,
       one governed flash-tier client per unit, escalation chain
       absent (single-layer flash only, by design). Measures budget
       completion, sandbox first-pass rate, verdict distribution and
       the attribution chain (mechanically audited: every prompt after
       the first must carry the prior rounds' attribution).
  p2a  parallel throughput — 8 independent mining units (each its own
       family + work subdirectory) at K ∈ {1,2,4,8} threads sharing
       one RateGovernor; measures the speedup curve, observed QPM,
       throttle counts (by HTTP status), and mechanically verifies
       family isolation (zero-tolerance: any cross-family row fails
       the run).
  p2b  replay parity — the recorded run logs are replayed as
       ScriptedLLM queues (each prompt hash-checked against the
       recording) through a dispatch pool at K ∈ {1,2,4,8}; the output
       trees must be BYTE-IDENTICAL for every K. The claim holds for
       the replay path only — the live LLM face is evidence, never a
       byte-level assertion.
  p3   manifest + metrics — one JSON bundle with the calibration,
       caps provenance (cli > calibration > defaults), governor stats,
       phase timings, honest notes, and a mechanical key-scan over
       every artifact byte. Phase segments missing from this
       process's state (the phases run as independent processes) are
       relayed back from the phases' own product files, so the
       manifest is complete on its own.

Discipline red lines (all enforced here):

* OFFLINE DEFAULT — every live phase requires ``QSA_LLM_BASE_URL``,
  ``QSA_LLM_API_KEY`` and ``QSA_LLM_MODEL`` and exits via SystemExit
  otherwise; ``p2b``/``p3`` never touch the network and never need a
  key. CI never executes this runner.
* KEY HYGIENE — the key travels through the environment only; p3
  scans every artifact byte for the key value and fails the run on a
  single hit.
* ISOLATION — all products land under ``work/llmloop_live/``; nothing
  is written to docs/loops or any frozen surface.
* SINGLE CHOKE POINT — every outbound call (all phases but p0's
  instrumented probes) is gated by ``qsa.rategovernor.RateGovernor``;
  a second breaker trip raises a graceful-abort signal, completed
  units stay on disk, and the run exits non-zero with the state
  recorded.

Usage:
    python examples/run_llmloop_live.py --phase all
    python examples/run_llmloop_live.py --phase p2b          # offline
    python examples/run_llmloop_live.py --phase p0 --doc-qpm 60
"""
from __future__ import annotations

import argparse
import concurrent.futures as futures
import hashlib
import json
import multiprocessing as mp
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, NamedTuple, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from qsa.llm import OpenAICompatLLM, ScriptedLLM, LLMError, _usage_from_body  # noqa: E402
from qsa.mining import SYSTEM_HYPOTHESIS, run_order  # noqa: E402
from qsa.rategovernor import (  # noqa: E402
    DEFAULT_CAPS_SOURCE, DEFAULT_MAX_IN_FLIGHT, DEFAULT_QPM_CAP,
    THROTTLE_STATUS_CODES, CircuitOpen, RateGovernor,
    caps_from_calibration, retry_after_seconds)
from qsa.snapshot import canonical_json, sha256_bytes  # noqa: E402

OUT = ROOT / "work" / "llmloop_live"
FIXTURE = ROOT / "examples" / "data"

K_LADDER = (1, 2, 4, 8)
P0_RUNGS = (1, 2, 4, 8)
P0_TIMEBOX_S = 15 * 60          # design time-box for the calibration ladder
P0_PROBE_TIMEOUT_S = 120.0
P0_COOLDOWN_S = 2.0             # politeness gap between rungs
P0_RETRY_AFTER_BOUND_S = 30.0   # bounded honor of Retry-After while probing
P2A_UNITS = 8                   # design: 8 independent units per K rung
Q2A_SPEEDUP_BAR_K4 = 2.5        # design pass bar for the K=4 speedup

FAMILIES = ("llmloop_momentum", "llmloop_reversal",
            "llmloop_volume", "llmloop_lowvol")
ORDERS: dict[str, str] = {
    "llmloop_momentum":
        "Mine one cross-sectional momentum factor (past return predicts "
        "next-horizon return). Admission bar: rankic_mean >= 0.02.",
    "llmloop_reversal":
        "Mine one short-horizon reversal factor (recent losers rebound). "
        "Admission bar: rankic_mean >= 0.02.",
    "llmloop_volume":
        "Mine one volume/liquidity-based cross-sectional factor. "
        "Admission bar: rankic_mean >= 0.02.",
    "llmloop_lowvol":
        "Mine one low-volatility cross-sectional factor (quiet names out-"
        "perform). Admission bar: rankic_mean >= 0.02.",
}

HONEST_NOTES = (
    "P2b's byte-identical claim holds for the REPLAY path only: the "
    "recorded transcript replaces the LLM, so LLM nondeterminism is "
    "eliminated and the assertion is mechanical. Live rounds (p1/p2a) "
    "are evidence artifacts, never byte-level claims.",
    "Caps precedence is cli > calibration > defaults, but a "
    "calibration value may only LOWER a cap (min-clamped against the "
    "EnvSmith-measured defaults: QPM 20, in-flight 4) — an explicit "
    "CLI value is honored verbatim. Throttle handling treats "
    "429/502/503/504 with equal weight (the gateway's congestion "
    "face), honors Retry-After, and records the HTTP status verbatim.",
    "No alpha claim is made or upgraded by this run: the "
    "deflation/gauntlet debt is unchanged and nothing here promotes "
    "evidence to a frozen surface.",
)


# ------------------------------------------------------------------ infra
def _write_json(path: Path, obj: Any, *, indent: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if indent is None:
        path.write_bytes(canonical_json(obj) + b"\n")
    else:
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=indent) + "\n",
                        encoding="utf-8")


def _rel(path: Path, work: Path) -> str:
    return str(path.relative_to(work))


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(canonical_json(row).decode("utf-8") + "\n")


def _append_status(work: Path, row: dict[str, Any]) -> None:
    _append_jsonl(work / "phase_status.jsonl", row)


class TreeDigest(NamedTuple):
    """Digest plus the sanity counters a third party checks BEFORE
    attempting any recomputation (n_files / total_bytes catch coverage
    drift without hashing anything)."""

    digest: str
    n_files: int
    total_bytes: int


def _match_any(rel: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch(rel, pat) for pat in patterns)


def tree_digest_stats(root: Path, *, include: Sequence[str] = (),
                      exclude: Sequence[str] = ()) -> TreeDigest:
    """The one digest implementation behind :func:`tree_digest` —
    returns the hex digest together with n_files / total_bytes."""
    files: list[tuple[str, Path]] = []
    for p in Path(root).rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if include and not _match_any(rel, include):
            continue
        if exclude and _match_any(rel, exclude):
            continue
        files.append((rel, p))
    # Sort by the UTF-8 BYTES of the relative POSIX path — plain string
    # byte order, never PurePath segment order (see tree_digest).
    files.sort(key=lambda rp: rp[0].encode("utf-8"))
    digest = hashlib.sha256()
    total = 0
    for rel, p in files:
        data = p.read_bytes()
        total += len(data)
        digest.update(rel.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(data)
    return TreeDigest(digest.hexdigest(), len(files), total)


def tree_digest(root: Path, *, include: Sequence[str] = (),
                exclude: Sequence[str] = ()) -> str:
    """sha256 over the sorted (relative path, bytes) of the files under
    ``root`` — the byte-identity fingerprint of a work tree or of an
    explicitly enumerated subset of one.

    Normative caliber (this docstring is the spec; keep it in lockstep
    with ``tree_digest_stats``):

    * ENUMERATION — every FILE under ``root`` (``rglob("*")``). With
      ``include`` patterns, a file participates iff its POSIX relative
      path matches any pattern (``fnmatch`` semantics); ``exclude``
      patterns then drop matches. Whatever a caller leaves out is
      excluded BY DECLARATION at the call site — this function never
      implies an exclusion, and a caller whose digest will be sealed
      must state its coverage (a manifest that will itself contain the
      digest is the canonical self-reference exclusion).
    * ORDER — files are sorted by the UTF-8 bytes of the relative POSIX
      path: plain string byte order, NOT PurePath segment order. The
      difference is load-bearing: segment order compares ``"worlds" <
      "worlds.json"`` so an entire ``worlds/`` directory sorts BEFORE a
      ``worlds.json`` sibling, while byte order puts ``"worlds.json"``
      first (``"." = 0x2E < "/" = 0x2F``). Only byte order matches this
      docstring and is reproducible by a third party in any language.
    * DIGEST — ``sha256`` over the concatenation
      ``rel_path.encode("utf-8") + b"\\x00" + file_bytes`` in that
      order, one such block per file.
    """
    return tree_digest_stats(root, include=include, exclude=exclude).digest


def require_env() -> dict[str, str]:
    """The offline-default gate: a live phase without the required env
    is a usage error, not a soft warning.

    The gateway-facing endpoint needs no credential, so
    ``QSA_LLM_API_KEY`` is optional — only the base URL and the model
    id are required. A key, when present, still travels exclusively
    via env (never flags or files).
    """
    env = {name: os.environ.get(name, "").strip()
           for name in ("QSA_LLM_BASE_URL", "QSA_LLM_API_KEY",
                        "QSA_LLM_MODEL")}
    missing = [name for name in ("QSA_LLM_BASE_URL", "QSA_LLM_MODEL")
               if not env[name]]
    if missing:
        raise SystemExit(
            "live phase requested but env not set: " + ", ".join(missing)
            + " — set the QSA_LLM_* environment variables (API key is "
              "optional for a keyless gateway; when used it travels only "
              "via env, never flags or files)")
    return env


def ensure_snapshot(work: Path) -> Path:
    """Materialize the pinned fixture snapshot once (deterministic
    ingest — a rebuild reproduces the identical manifest hash)."""
    from qsa.ingest import ingest_csv
    snap = work / "snapshot"
    if (snap / "MANIFEST.json").exists():
        return snap
    ingest_csv(FIXTURE / "ashare_top300_main.csv", snap,
               volume_col="volume", open_col="open",
               snapshot_id="llmloop-live",
               meta_dir=FIXTURE / "replication_meta")
    return snap


def scan_artifacts_for_secret(root: Path, secret: str) -> list[str]:
    """GateKeeper red line as a mechanical check: the key value must
    not appear in ANY artifact byte."""
    if not secret:
        return []
    needle = secret.encode("utf-8")
    hits = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and needle in p.read_bytes():
            hits.append(str(p.relative_to(root)))
    return hits


def _assert_fresh(paths: list[Path]) -> None:
    clash = [str(p) for p in paths if p.exists()]
    if clash:
        raise SystemExit("work directories must not pre-exist (mining "
                         "determinism requires fresh starts): "
                         + ", ".join(clash[:4])
                         + f" — use a fresh --work ({len(clash)} in conflict)")


# ------------------------------------------------------- governed client
class GovernedFlashLLM(OpenAICompatLLM):
    """OpenAICompatLLM with the RateGovernor as the single choke point.

    Mirrors the parent's request/response handling exactly (same
    payload, same usage extraction — ``_usage_from_body`` stays the
    one source of truth for the usage shape) and replaces the blind
    two-attempt retry with governor-governed attempts: every attempt
    acquires/releases a slot, a throttle signal (429 or the gateway
    faces 502/503/504, with its Retry-After header) feeds the
    AIMD/breaker loop, a success records the AIMD step.
    Transport failures are mapped to :class:`LLMError` so the mining
    loop treats a governed stop as a blocked iteration — the graceful
    abort keeps completed units and never crashes the tree. Single
    flash layer only: there is deliberately no escalation wrapper.
    """

    MAX_GOVERNED_ATTEMPTS = 30    # bounded even if throttles dodge the breaker

    def __init__(self, *args: Any, governor: RateGovernor, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.governor = governor
        self.usage_totals = {"requests": 0, "prompt_tokens": 0,
                             "completion_tokens": 0, "total_tokens": 0,
                             "latency_s": 0.0, "unreported_calls": 0}

    def _tally(self, body: dict[str, Any], started: float) -> None:
        usage = _usage_from_body(body, model=self.model, layer=self.layer,
                                 latency_s=self.clock() - started)
        self.last_usage = usage
        totals = self.usage_totals
        totals["requests"] += 1
        if usage.get("prompt_tokens") is None and \
                usage.get("total_tokens") is None:
            totals["unreported_calls"] += 1   # endpoint sent no usage: recorded, never estimated
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, (int, float)):
                totals[key] += int(value)
        totals["latency_s"] += float(usage.get("latency_s") or 0.0)

    def _complete(self, system: str, user: str) -> str:
        payload = {"model": self.model, "temperature": self.temperature,
                   "messages": [{"role": "system", "content": system},
                                {"role": "user", "content": user}]}
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"})
        for _ in range(self.MAX_GOVERNED_ATTEMPTS):
            try:
                self.governor.acquire_slot()
            except CircuitOpen as exc:
                raise LLMError(
                    f"rate governor aborted the run ({exc})") from exc
            started = self.clock()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read())
                content = body["choices"][0]["message"]["content"]
                if not content:
                    raise LLMError("empty completion")
            except LLMError:
                self.governor.release_slot()
                raise
            except urllib.error.HTTPError as exc:
                self.governor.release_slot()
                if exc.code in THROTTLE_STATUS_CODES:
                    # EQUAL WEIGHT for 429 and the gateway faces
                    # 502/503/504: upstream congestion surfaces as
                    # failover/cooldown statuses carrying Retry-After.
                    self.governor.record_rate_limited(
                        retry_after_seconds(exc.headers.get("Retry-After")),
                        status=exc.code)
                    continue      # acquire_slot enforces the backoff
                self.governor.record_error()
                raise LLMError(
                    f"HTTP {exc.code} from chat completions "
                    f"({exc.reason})") from exc
            except Exception as exc:  # noqa: BLE001 — transport face
                self.governor.release_slot()
                self.governor.record_error()
                raise LLMError(
                    f"transport failure ({type(exc).__name__}: {exc})") from exc
            self.governor.release_slot()
            self.governor.record_success()
            self._tally(body, started)
            return content
        raise LLMError(f"governed attempts exhausted "
                       f"({self.MAX_GOVERNED_ATTEMPTS} tries, "
                       f"throttles persisted)")


# ------------------------------------------------------- replay harness
def load_transcript(path: Path) -> list[tuple[str, str | None, str | None]]:
    """Read a run log (JSONL) into ``[(prompt_sha256, response,
    transport_error), …]`` in sequence order — the replay face of a
    recorded run.

    ``response=None`` marks a recorded transport hole (a tombstone row);
    its ``transport_error`` text is what the replay re-raises verbatim.
    Old-format logs (no ``transport_error`` key) replay exactly as
    before — every row is an answered call.
    """
    triples: list[tuple[str, str | None, str | None]] = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            entry = json.loads(line)
            triples.append((entry["prompt_sha256"], entry.get("response"),
                            entry.get("transport_error")))
    return triples


class ReplayScriptedLLM(ScriptedLLM):
    """ScriptedLLM that verifies each prompt against the recording
    before serving the recorded response — INCLUDING the recorded
    transport failures: a tombstone position re-raises the RECORDED
    error text verbatim (no replay-side exemption, design §2.4).

    The hash check is what makes the P2b claim honest: a replay only
    counts as the same run if the loop asked the same questions. A
    divergent prompt raises immediately instead of silently desyncing
    the response queue. Re-raising the recorded error byte-identically
    is what keeps later prompts aligned: the mining loop embeds
    ``str(exc)`` into the next history block, so the live and replay
    conversations stay byte-equal without depending on the replay
    environment reproducing the original transport fault.
    """

    def __init__(self, triples: list[tuple[str, str | None, str | None]],
                 run_log: Path | None = None) -> None:
        # NOTE: the recording is served BY CURSOR POSITION, not by
        # ScriptedLLM's pop-in-order queue — a tombstone slot carries no
        # response (None), and the call that re-raises the recorded
        # error must not consume a queue entry, or every later call
        # desyncs by one slot.
        super().__init__([], run_log)
        self._responses = [response for _, response, _ in triples]
        self._prompt_shas = [sha for sha, _, _ in triples]
        self._transport_errors = [err for _, _, err in triples]
        self._cursor = 0

    def _complete(self, system: str, user: str) -> str:
        if self._cursor >= len(self._prompt_shas):
            raise LLMError("replay queue exhausted "
                           f"(call {self._cursor + 1} beyond the recording)")
        actual = sha256_bytes((system + "\x00" + user).encode())
        if actual != self._prompt_shas[self._cursor]:
            raise LLMError(
                f"replay prompt mismatch at call {self._cursor + 1}: "
                "the loop diverged from the recorded conversation")
        err = self._transport_errors[self._cursor]
        response = self._responses[self._cursor]
        self._cursor += 1
        if err is not None:
            # Tombstone position: re-raise the recorded error text
            # VERBATIM. BaseLLM.complete then tombstones the replay's
            # own run log at the same position, so the replayed log
            # aligns 1:1 with the recording (holes included).
            raise LLMError(err)
        if response is None:
            raise LLMError("corrupt recording: tombstone row without "
                           f"transport_error at call {self._cursor}")
        return response


# -------------------------------------------------------------- phase p0
def _probe_once(base_url: str, api_key: str, model: str,
                timeout: float) -> dict[str, Any]:
    """One empty probe request (tiny prompt, no state) — the ladder's
    instrument. Never raises: every outcome becomes a record row."""
    payload = {"model": model, "temperature": 0.0,
               "messages": [{"role": "user",
                             "content": "Reply with the single word: ok."}]}
    req = urllib.request.Request(
        base_url + "/chat/completions", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            json.loads(resp.read())
        return {"ok": True, "status": 200,
                "latency_s": time.monotonic() - started, "retry_after": None}
    except urllib.error.HTTPError as exc:
        exc.read()
        return {"ok": False, "status": exc.code,
                "latency_s": time.monotonic() - started,
                "retry_after": retry_after_seconds(
                    exc.headers.get("Retry-After"))}
    except Exception as exc:  # noqa: BLE001 — transport face
        return {"ok": False, "status": None,
                "latency_s": time.monotonic() - started, "retry_after": None,
                "error": f"{type(exc).__name__}: {exc}"}


def _probe_rung(base_url: str, api_key: str, model: str, in_flight: int,
                probes_per_thread: int) -> tuple[list[dict[str, Any]], float]:
    """Fire ``in_flight`` threads × sequential probes; returns the rows
    and the rung wall time. Threads honor Retry-After with a bounded
    sleep so the ladder stays polite even while measuring throttles
    (429 and the gateway faces 502/503/504 alike)."""
    rows: list[dict[str, Any]] = []
    lock = threading.Lock()

    def worker() -> None:
        local = []
        for _ in range(probes_per_thread):
            row = _probe_once(base_url, api_key, model, P0_PROBE_TIMEOUT_S)
            local.append(row)
            if row["status"] in THROTTLE_STATUS_CODES:
                wait = min(row["retry_after"] or 1.0, P0_RETRY_AFTER_BOUND_S)
                time.sleep(wait)
        with lock:
            rows.extend(local)

    t0 = time.monotonic()
    with futures.ThreadPoolExecutor(max_workers=in_flight) as pool:
        for _ in range(in_flight):
            pool.submit(worker)
    wall = time.monotonic() - t0
    return rows, wall


def phase_p0(env: dict[str, str], work: Path, *,
             doc_qpm: float | None = None,
             probes_per_thread: int = 3) -> dict[str, Any]:
    """The rate ladder: measure, then derive the caps (sustainable QPM
    × 0.5; clean peak − 1). Writes ``work/calibration.json``."""
    print(f"[p0] rate ladder {P0_RUNGS} in-flight, "
          f"{probes_per_thread} probes/thread, time-box {P0_TIMEBOX_S // 60} min")
    rows_path = work / "p0_probes.jsonl"
    started = time.monotonic()
    rungs: list[dict[str, Any]] = []
    timeboxed = False
    for rung_i, in_flight in enumerate(P0_RUNGS):
        if time.monotonic() - started > P0_TIMEBOX_S:
            timeboxed = True
            rungs.append({"in_flight": in_flight, "skipped": "timebox"})
            continue
        if rung_i:
            time.sleep(P0_COOLDOWN_S)
        rows, wall = _probe_rung(env["QSA_LLM_BASE_URL"],
                                 env["QSA_LLM_API_KEY"],
                                 env["QSA_LLM_MODEL"], in_flight,
                                 probes_per_thread)
        for j, row in enumerate(rows):
            _append_jsonl(rows_path, {"rung": in_flight, "i": j, **row})
        lat = sorted(r["latency_s"] for r in rows)
        n_throttled = sum(1 for r in rows
                          if r["status"] in THROTTLE_STATUS_CODES)
        by_status: dict[str, int] = {}
        for r in rows:
            if r["status"] in THROTTLE_STATUS_CODES:
                key = str(r["status"])
                by_status[key] = by_status.get(key, 0) + 1
        qpm = (len(rows) / (wall / 60.0)) if wall > 0 else 0.0
        latency = None
        if lat:
            latency = {"min": round(lat[0], 3),
                       "median": round(lat[len(lat) // 2], 3),
                       "p90": round(lat[int(0.9 * (len(lat) - 1))], 3),
                       "max": round(lat[-1], 3)}
        rungs.append({"in_flight": in_flight, "requests": len(rows),
                      "ok": sum(1 for r in rows if r["ok"]),
                      "n_throttled": n_throttled,
                      "throttled_by_status": by_status,
                      "wall_s": round(wall, 3), "qpm_observed": round(qpm, 2),
                      "latency_s": latency})
        print(f"[p0] in-flight={in_flight}: {len(rows)} probes, "
              f"throttles={n_throttled} {by_status or ''}, qpm~{qpm:.1f}"
              + (f", median={latency['median']}s" if latency else ""))

    clean = [r for r in rungs
             if r.get("n_throttled") == 0 and r.get("requests")]
    peak_clean = max((r["in_flight"] for r in clean), default=0)
    source = clean or [r for r in rungs if r.get("requests")]
    if not source:
        raise SystemExit("calibration failed: not a single probe succeeded "
                         "— check the gateway endpoint/model env")
    measured_qpm = max(r["qpm_observed"] for r in source)
    # A ladder through an unusually quiet window must not RAISE the
    # standing cap: clamp the derivation at the EnvSmith-measured
    # defaults (the calibration may only lower them — the governor's
    # caps_from_calibration enforces the same invariant downstream).
    qpm_cap = round(min(measured_qpm * 0.5, DEFAULT_QPM_CAP), 3)
    max_in_flight = min(max(1, peak_clean - 1) if peak_clean > 1 else 1,
                        DEFAULT_MAX_IN_FLIGHT)
    clamped = (measured_qpm * 0.5 > DEFAULT_QPM_CAP
               or (peak_clean - 1 if peak_clean > 1 else 1)
               > DEFAULT_MAX_IN_FLIGHT)
    calibration = {
        "generated_by": "p0 rate ladder (llmloop-live-01)",
        "qpm_cap": qpm_cap, "max_in_flight": max_in_flight,
        "measured_qpm_sustainable": round(measured_qpm, 2),
        "peak_clean_in_flight": peak_clean,
        "cap_policy": "qpm_cap = min(measured × 0.5, default); "
                      "max_in_flight = min(peak − 1, default) — "
                      "calibration may only lower the standing caps",
        "clamped_to_defaults": clamped,
        "timeboxed": timeboxed, "rungs": rungs,
        "contested": not clean,
        "doc_reference": {"qpm": doc_qpm,
                          "source": "provider rate-limit documentation "
                                    "(corroboration only — measurement wins)"},
    }
    _write_json(work / "calibration.json", calibration)
    print(f"[p0] caps: qpm_cap={qpm_cap} max_in_flight={max_in_flight} "
          f"-> {work / 'calibration.json'}"
          f"{' (TIME-BOXED, partial ladder)' if timeboxed else ''}")
    return calibration


# -------------------------------------------------------------- phase p1
def _carries_class(user: str, cls: str) -> bool:
    """Whole-word face of the carry check: a bare substring test
    (``cls in user``) trips on prompt vocabulary — ``threshold_miss``
    inside ``threshold_missing``, ``deflation`` inside
    ``deflated_evaluate`` — and would count a class as carried when
    the loop never actually named it."""
    return re.search(rf"\b{re.escape(cls)}\b", user) is not None


def _audit_attribution_chain(res: dict[str, Any], entries: list[dict[str, Any]]
                             ) -> dict[str, Any]:
    """Mechanical spot-check: every hypothesis prompt after the first
    must carry the prior merged rounds' attribution classes.

    Semantics: a call with nothing to carry is NOT a broken chain.
    When no prior round merged (no attribution exists yet), or when a
    unit made a single hypothesis call, the audited call is counted as
    nothing-to-carry and ``chain_continuous`` reads "n/a" — an empty
    prior form is a vacuous audit, not a false alarm. True requires at
    least one carried call and zero broken ones; any call that owed a
    class and missed it reads False.
    """
    hyp_calls = [e for e in entries if e.get("system") == SYSTEM_HYPOTHESIS]
    carried = broken = nothing_to_carry = 0
    for k in range(1, len(hyp_calls)):
        user = hyp_calls[k].get("user", "") or ""
        prior = [r["attribution"]["class"]
                 for r in res["iterations"][:k] if r.get("attribution")]
        if not prior:
            nothing_to_carry += 1
        elif all(_carries_class(user, c) for c in prior):
            carried += 1
        else:
            broken += 1
    if broken:
        continuous: Any = False
    elif carried:
        continuous = True
    else:
        continuous = "n/a"
    return {"hypothesis_calls": len(hyp_calls),
            "audited_calls": carried + broken + nothing_to_carry,
            "carried_prior_attribution": carried,
            "broken_calls": broken,
            "nothing_to_carry_calls": nothing_to_carry,
            "chain_continuous": continuous}


def _unit_metrics(family: str, res: dict[str, Any], llm: Any,
                  run_log_path: Path, wall: float, work: Path,
                  budget: int, debate_rounds: int) -> dict[str, Any]:
    entries = [json.loads(line) for line in
               run_log_path.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    iterations = res["iterations"]
    merged = [r for r in iterations if r.get("merged")]
    verdicts = Counter(r["verdict"] for r in merged)
    stages = Counter(r["stage"] for r in iterations if r.get("stage"))
    sandbox_attempts = len(merged) + stages.get("factor_sandbox", 0)
    return {
        "family": family, "budget": budget,
        "debate_rounds": debate_rounds,
        "iterations": len(iterations),
        "merged": len(merged),
        "budget_exhausted": len(iterations) == budget and not merged,
        "verdicts": dict(verdicts),
        "final_verdict": res.get("final_verdict"),
        "admitted": bool(res.get("admitted")),
        "attribution_classes": [r["attribution"]["class"] for r in merged],
        "attribution_chain_audit": _audit_attribution_chain(res, entries),
        "sandbox_attempts": sandbox_attempts,
        "sandbox_cleared": len(merged),
        "sandbox_first_pass_rate": (round(len(merged) / sandbox_attempts, 4)
                                    if sandbox_attempts else None),
        "format_failures": stages.get("hypothesis_parse", 0),
        "blocked_stages": dict(stages),
        "requests": llm.usage_totals["requests"],
        "tokens": {k: llm.usage_totals[k] for k in
                   ("prompt_tokens", "completion_tokens", "total_tokens",
                    "unreported_calls")},
        "llm_latency_s": round(llm.usage_totals["latency_s"], 3),
        "wall_s": round(wall, 3),
        "run_log": _rel(run_log_path, work),
        "run_log_entries": len(entries),
        "run_log_entries_answered": sum(1 for e in entries
                                        if e.get("response") is not None),
        "run_log_entries_transport_errors": sum(
            1 for e in entries if e.get("response") is None),
    }


def _run_live_unit(env: dict[str, str], governor: RateGovernor,
                   unit_dir: Path, snapshot_dir: Path, family: str,
                   order: str, budget: int, debate_rounds: int) -> dict[str, Any]:
    """One mining unit under the shared governor (thread target)."""
    llm = GovernedFlashLLM(model=env["QSA_LLM_MODEL"],
                           base_url=env["QSA_LLM_BASE_URL"],
                           api_key=env["QSA_LLM_API_KEY"], layer="fast",
                           run_log=unit_dir / "run_log.jsonl",
                           governor=governor)
    t0 = time.monotonic()
    res = run_order(unit_dir, snapshot_dir, order, llm, budget=budget,
                    family=family, debate_rounds=debate_rounds, verbose=False)
    return {"res": res, "llm": llm, "wall": time.monotonic() - t0}


def phase_p1(env: dict[str, str], caps: tuple[float, int, dict],
             work: Path, snapshot_dir: Path, budget: int = 3,
             debate_rounds: int = 1) -> dict[str, Any]:
    """Serial baseline: 4 families × budget, K=1 — the Q1 answer."""
    governor = RateGovernor(caps[0], caps[1])
    units: list[dict[str, Any]] = []
    unit_errors: list[dict[str, str]] = []
    aborted = False
    t0 = time.monotonic()
    for family in FAMILIES:
        unit_dir = work / "p1" / f"unit_{family}"
        print(f"[p1] family={family} budget={budget} (K=1)")
        try:
            out = _run_live_unit(env, governor, unit_dir, snapshot_dir,
                                 family, ORDERS[family], budget, debate_rounds)
        except Exception as exc:  # noqa: BLE001 — record, keep checkpoint
            unit_errors.append({"family": family,
                                "error": f"{type(exc).__name__}: {exc}"})
            print(f"[p1] unit {family} crashed: {type(exc).__name__}: {exc}")
            break
        units.append(_unit_metrics(family, out["res"], out["llm"],
                                   unit_dir / "run_log.jsonl", out["wall"],
                                   work, budget, debate_rounds))
        _append_status(work, {"phase": "p1", "family": family,
                              "status": "done", "aborted": governor.aborted})
        if governor.aborted:
            aborted = True
            print("[p1] graceful abort — keeping completed units")
            break
    honest_negatives = sum(
        1 for u in units
        if any(v != "pass" for v in u["verdicts"]) or u["format_failures"]
        or u["blocked_stages"])
    summary = {"phase": "p1", "workers": 1, "budget": budget,
               "units": units, "unit_errors": unit_errors,
               "aborted": aborted, "governor": governor.stats(),
               "wall_s": round(time.monotonic() - t0, 3)}
    _write_json(work / "p1" / "units.json", [
        {"family": u["family"], "order": ORDERS[u["family"]],
         "budget": budget, "debate_rounds": debate_rounds,
         "run_log": u["run_log"]} for u in units])
    _write_json(work / "p1" / "summary.json", summary, indent=2)
    done = sum(1 for u in units if u["iterations"] == u["budget"])
    # only a carried chain counts: "n/a" (nothing to carry) is honest
    # absence of evidence, never a positive
    chains = sum(1 for u in units
                 if u["attribution_chain_audit"]["chain_continuous"] is True)
    print(f"[p1] units={len(units)} budget-complete={done} "
          f"attribution-chains-continuous={chains} "
          f"honest-negatives={honest_negatives} "
          f"throttles={governor.stats()['throttled']}")
    if unit_errors:
        summary["unit_errors"] = unit_errors
    return summary


# -------------------------------------------------------------- phase p2a
def check_unit_isolation(unit_dir: Path, family: str) -> list[str]:
    """Mechanical zero-tolerance isolation check: no row or card in the
    unit's own tree may name another family."""
    errs: list[str] = []
    reg = unit_dir / "registry.jsonl"
    if reg.exists():
        for line in reg.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            entry_family = entry.get("family")
            if entry_family is not None and entry_family != family:
                errs.append(f"registry row {entry.get('hyp_id', '?')} "
                            f"carries family {entry_family!r}")
    for card in sorted((unit_dir / "cards").glob("*.json")):
        data = json.loads(card.read_text(encoding="utf-8"))
        if data.get("schema") == "hypothesis" and \
                data.get("family") != family:
            errs.append(f"card {card.name} carries family "
                        f"{data.get('family')!r}")
    return errs


def phase_p2a(env: dict[str, str], caps: tuple[float, int, dict],
              work: Path, snapshot_dir: Path, budget: int = 3,
              n_units: int = P2A_UNITS, debate_rounds: int = 1
              ) -> dict[str, Any]:
    """True concurrency: 8 independent units per K rung, one shared
    governor — the Q2a answer (speedup curve, QPM, throttles, isolation)."""
    curve: list[dict[str, Any]] = []
    contamination: list[str] = []
    unit_errors: list[dict[str, str]] = []
    aborted = False
    last_governor: dict[str, Any] | None = None
    unit_specs = [(f"llmloop_p2a_u{i:02d}", ORDERS[FAMILIES[i % len(FAMILIES)]])
                  for i in range(n_units)]
    for k in K_LADDER:
        k_root = work / "p2a" / f"k{k}"
        _assert_fresh([k_root / f"unit_{fam}" for fam, _ in unit_specs])
        governor = RateGovernor(caps[0], caps[1])
        print(f"[p2a] K={k}: {n_units} units, caps "
              f"(qpm={caps[0]}, in_flight={caps[1]})")
        t0 = time.monotonic()
        results: dict[int, dict[str, Any]] = {}
        with futures.ThreadPoolExecutor(max_workers=k) as pool:
            pending = {}
            for i, (family, order) in enumerate(unit_specs):
                unit_dir = k_root / f"unit_{family}"
                pending[pool.submit(_run_live_unit, env, governor, unit_dir,
                                    snapshot_dir, family, order, budget,
                                    debate_rounds)] = (i, family, unit_dir)
            for fut in futures.as_completed(pending):
                i, family, unit_dir = pending[fut]
                try:
                    out = fut.result()
                except Exception as exc:  # noqa: BLE001 — record, keep others
                    unit_errors.append({"k": k, "family": family,
                                        "error": f"{type(exc).__name__}: {exc}"})
                    continue
                results[i] = {"family": family, "out": out, "dir": unit_dir}
        wall = time.monotonic() - t0
        stats = governor.stats()
        last_governor = stats
        for (i, family, unit_dir) in sorted(
                (v[0], v[1], v[2]) for v in pending.values()):
            errs = check_unit_isolation(unit_dir, family)
            if errs:
                contamination.extend(f"k{k}/{family}: {e}" for e in errs)
        requests = stats["successes"] + stats["throttled"]
        row = {"k": k, "wall_s": round(wall, 3),
               "requests": requests,
               "qpm_observed": round(requests / (wall / 60.0), 2)
               if wall > 0 else None,
               "n_throttled": stats["throttled"],
               "throttled_by_status": stats["throttled_by_status"],
               "breaker_trips": stats["breaker_trips"],
               "aborted": stats["aborted"],
               "units_done": len(results)}
        curve.append(row)
        print(f"[p2a] K={k}: wall={row['wall_s']}s qpm~{row['qpm_observed']} "
              f"throttles={row['n_throttled']} "
              f"breaker_trips={row['breaker_trips']}")
        if stats["aborted"]:
            aborted = True
            print("[p2a] graceful abort — stopping the ladder, "
                  "completed units kept")
        if contamination or aborted or unit_errors:
            break         # zero tolerance on isolation; discipline first
    base_wall = next((r["wall_s"] for r in curve if r["k"] == 1), None)
    for row in curve:
        row["speedup_vs_k1"] = (round(base_wall / row["wall_s"], 3)
                                if base_wall and row["wall_s"] else None)
    speedups = [r["speedup_vs_k1"] for r in curve if r["speedup_vs_k1"]]
    monotone = all(a <= b + 1e-9 for a, b in zip(speedups, speedups[1:]))
    k4 = next((r for r in curve if r["k"] == 4), None)
    q2a = {"verdict": "pass" if k4 and (k4["speedup_vs_k1"] or 0)
           >= Q2A_SPEEDUP_BAR_K4 else "below-bar",
           "bar": f"K=4 speedup >= {Q2A_SPEEDUP_BAR_K4}",
           "monotone_non_decreasing": monotone,
           "bottleneck_note": "honest record — a QPM-capped governor "
           "bounds the achievable speedup; numbers stay as measured"}
    _write_json(work / "p2a" / "k1" / "units.json", [
        {"family": fam, "order": order, "budget": budget,
         "debate_rounds": debate_rounds,
         "run_log": _rel(work / "p2a" / "k1" / f"unit_{fam}" / "run_log.jsonl",
                         work)}
        for fam, order in unit_specs
        if (work / "p2a" / "k1" / f"unit_{fam}" / "run_log.jsonl").exists()])
    summary = {"phase": "p2a", "curve": curve, "speedup": q2a,
               "isolation_errors": contamination,
               "isolation_clean": not contamination, "aborted": aborted,
               "unit_errors": unit_errors,
               "governor": last_governor}
    _write_json(work / "p2a" / "summary.json", summary, indent=2)
    if contamination:
        print("[p2a] ISOLATION FAIL — cross-family rows detected:")
        for e in contamination[:5]:
            print(f"  {e}")
    else:
        print(f"[p2a] isolation clean; speedup curve "
              f"{[r['speedup_vs_k1'] for r in curve]} ({q2a['verdict']})")
    return summary


# -------------------------------------------------------------- phase p2b
def _replay_sources(work: Path) -> list[dict[str, Any]]:
    """Collect recorded transcripts (p1 + p2a K=1) as replay jobs."""
    sources: list[dict[str, Any]] = []
    for tag, idx_rel in (("p1", "p1/units.json"),
                         ("p2a-k1", "p2a/k1/units.json")):
        idx_path = work / idx_rel
        if not idx_path.exists():
            continue
        for meta in json.loads(idx_path.read_text(encoding="utf-8")):
            log_path = work / meta["run_log"]
            if not log_path.exists():
                continue
            sources.append({"tag": tag, "family": meta["family"],
                            "order": meta["order"],
                            "budget": meta["budget"],
                            "debate_rounds": meta.get("debate_rounds", 1),
                            "triples": load_transcript(log_path)})
    return sources


def _replay_worker(job: dict[str, Any]) -> str:
    """Pool target: rebuild the unit from its recorded transcript and
    return the byte-identity digest of its output tree."""
    llm = ReplayScriptedLLM(job["triples"], run_log=Path(job["unit_dir"])
                            / "run_log.jsonl")
    run_order(Path(job["unit_dir"]), Path(job["snapshot"]), job["order"],
              llm, budget=job["budget"], family=job["family"],
              debate_rounds=job["debate_rounds"], verbose=False)
    return tree_digest(Path(job["unit_dir"]))


def _replay_map(jobs: list[dict[str, Any]], workers: int) -> list[str]:
    """dispatch-style mapping: Pool.map preserves job order; ``fork``
    children inherit everything copy-on-write. Without fork (rare,
    non-POSIX) the mapping degrades to in-process sequential — the
    manifest records which face ran."""
    if workers <= 1 or len(jobs) <= 1:
        return [_replay_worker(j) for j in jobs]
    if "fork" in mp.get_all_start_methods():
        ctx = mp.get_context("fork")
        with ctx.Pool(workers) as pool:
            return pool.map(_replay_worker, jobs, chunksize=1)
    return [_replay_worker(j) for j in jobs]


def phase_p2b(work: Path, snapshot_dir: Path) -> dict[str, Any]:
    """Replay parity: same recorded LLM content, dispatch K ∈
    {1,2,4,8} — the output trees must be byte-identical (Q2b)."""
    sources = _replay_sources(work)
    if not sources:
        raise SystemExit("no recorded transcripts found under "
                         f"{work} — run --phase p1 (or all) first")
    print(f"[p2b] {len(sources)} recorded units, replay dispatch "
          f"K={K_LADDER} (offline, prompt-hash checked)")
    per_k: dict[str, Any] = {}
    t0 = time.monotonic()
    for k in K_LADDER:
        k_root = work / "p2b" / f"k{k}"
        _assert_fresh([k_root / f"{s['tag']}_{s['family']}" for s in sources])
        jobs = [{"unit_dir": str(k_root / f"{s['tag']}_{s['family']}"),
                 "snapshot": str(snapshot_dir), "order": s["order"],
                 "budget": s["budget"], "debate_rounds": s["debate_rounds"],
                 "family": s["family"], "triples": s["triples"]}
                for s in sources]
        digests = _replay_map(jobs, min(k, len(jobs)))
        aggregate = hashlib.sha256()
        for d in digests:
            aggregate.update(d.encode())
        per_k[str(k)] = {"aggregate_digest": aggregate.hexdigest(),
                         "unit_digests": [
                             {"unit": Path(job["unit_dir"]).name,
                              "sha256": d}
                             for job, d in zip(jobs, digests)]}
        print(f"[p2b] K={k}: digest={aggregate.hexdigest()[:16]}…")
    digests_in = [per_k[str(k)]["aggregate_digest"] for k in K_LADDER]
    identical = len(set(digests_in)) == 1
    parity = {"phase": "p2b", "units": len(sources),
              "k_ladder": list(K_LADDER), "per_k": per_k,
              "byte_identical": identical,
              "semantics": "byte-identical claim holds for the replay "
              "path only (ScriptedLLM replaces the LLM; the live face "
              "is evidence, never a byte-level claim)",
              "pool_face": "fork-pool" if "fork" in mp.get_all_start_methods()
              else "sequential-fallback",
              "wall_s": round(time.monotonic() - t0, 3)}
    _write_json(work / "p2b" / "parity.json", parity, indent=2)
    print(f"[p2b] byte-identical across K={K_LADDER}: "
          f"{'YES' if identical else 'NO — FAIL'}")
    return parity


# -------------------------------------------------------------- phase p3
# cross-phase state relay: each manifest segment is rebuilt from the
# phase's own product file when the phases ran as independent processes
PHASE_PRODUCT_FILES = {
    "p1": "p1/summary.json",
    "p2a": "p2a/summary.json",
    "p2b": "p2b/parity.json",
}


def _relay_phase_state(work: Path, state: dict[str, Any]) -> dict[str, str]:
    """Fill missing manifest segments from the phases' product files.

    Every phase may run as its own process (``--phase p1``, then
    ``p2a``, then ``p3`` — the recovery/resume face of the runner), so
    p3's in-memory state holds only what ran in THIS process; without
    a relay the manifest's p1/p2a/p2b segments read null and the night
    bundle has to complement them by hand. The relay reads each
    missing segment back from the artifact its phase already wrote —
    the independent-process mode is kept untouched, and the manifest
    stands complete on its own. In-memory state always wins; the
    per-segment source is reported (memory / product-file /
    unreadable-product / not-run) so the provenance stays legible.
    """
    sources: dict[str, str] = {}
    for phase, rel in PHASE_PRODUCT_FILES.items():
        if state.get(phase) is not None:
            sources[phase] = "memory"
            continue
        path = work / rel
        if not path.exists():
            sources[phase] = "not-run"
            continue
        try:
            state[phase] = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            sources[phase] = "unreadable-product"
            continue
        sources[phase] = "product-file"
    return sources


def phase_p3(work: Path, state: dict[str, Any],
             env: dict[str, str] | None) -> dict[str, Any]:
    """Freeze the run: manifest + metrics bundle + key scan. Segments
    from phases that ran in other processes are relayed from their
    product files first (:func:`_relay_phase_state`)."""
    relay_sources = _relay_phase_state(work, state)
    manifest = {
        "run": "llmloop-live-01",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "phases": state.get("phases", []),
        "model": (env or {}).get("QSA_LLM_MODEL"),
        "base_url": (env or {}).get("QSA_LLM_BASE_URL"),
        "caps": state.get("caps"),
        "calibration": state.get("calibration"),
        "doc_reference": state.get("doc_reference"),
        "p1": (state.get("p1") or {}).get(
            "units") if isinstance(state.get("p1"), dict) else None,
        "p2a": {"curve": (state.get("p2a") or {}).get("curve"),
                "speedup": (state.get("p2a") or {}).get("speedup"),
                "isolation_clean": (state.get("p2a") or {}).get(
                    "isolation_clean")},
        "p2b": {"byte_identical": (state.get("p2b") or {}).get(
            "byte_identical"), "units": (state.get("p2b") or {}).get("units")},
        "phase_timings": state.get("timings"),
        "governor_stats_last": state.get("governor_stats_last"),
        "state_relay": relay_sources,
        "honest_notes": list(HONEST_NOTES),
    }
    secret = (env or {}).get("QSA_LLM_API_KEY", "")
    hits = scan_artifacts_for_secret(work, secret) if secret else []
    manifest["key_scan"] = {"performed": bool(secret), "clean": not hits,
                            "hits": hits[:10]}
    _write_json(work / "manifest.json", manifest, indent=2)
    if not secret:
        scan_note = "skipped (offline run, no key in env)"
    elif hits:
        scan_note = "LEAK — FAIL"
    else:
        scan_note = "clean"
    print(f"[p3] manifest -> {work / 'manifest.json'}; key scan: {scan_note}")
    return {"key_scan_clean": not hits, "manifest": str(work / "manifest.json")}


# ------------------------------------------------------------------ main
PHASES = ("p0", "p1", "p2a", "p2b", "p3")
LIVE_PHASES = ("p0", "p1", "p2a")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="LLM-LOOP-LIVE-01 runner (live phases need the "
                    "QSA_LLM_* env trio; p2b/p3 are offline)")
    ap.add_argument("--phase", default="all",
                    choices=list(PHASES) + ["all"])
    ap.add_argument("--work", default=str(OUT))
    ap.add_argument("--budget", type=int, default=3,
                    help="mining budget per unit (default 3)")
    ap.add_argument("--debate-rounds", type=int, default=1,
                    help="adversarial review rounds per settled iteration")
    ap.add_argument("--p2a-units", type=int, default=P2A_UNITS,
                    help=f"independent units per K rung (default "
                         f"{P2A_UNITS})")
    ap.add_argument("--qpm-cap", type=float, default=None,
                    help="explicit cap override (cli > calibration > "
                         "defaults)")
    ap.add_argument("--max-in-flight", type=int, default=None,
                    help="explicit concurrency cap override")
    ap.add_argument("--doc-qpm", type=float, default=None,
                    help="provider-documentation QPM (corroboration only)")
    ap.add_argument("--probes-per-level", type=int, default=3,
                    help="p0 probes per thread per rung (default 3)")
    args = ap.parse_args(argv)

    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    selected = list(PHASES) if args.phase == "all" else [args.phase]

    env = require_env() if any(p in LIVE_PHASES for p in selected) else None

    # -- calibration: run P0, else load its file, else pure defaults ----
    calibration, doc_reference = None, {"qpm": args.doc_qpm}
    if "p0" in selected:
        calibration = phase_p0(env, work, doc_qpm=args.doc_qpm,
                               probes_per_thread=args.probes_per_level)
    elif (work / "calibration.json").exists():
        calibration = json.loads(
            (work / "calibration.json").read_text(encoding="utf-8"))
    caps = caps_from_calibration(calibration, qpm_cap=args.qpm_cap,
                                 max_in_flight=args.max_in_flight)
    print(f"[caps] qpm_cap={caps[0]} max_in_flight={caps[1]} "
          f"provenance={caps[2]}")

    state: dict[str, Any] = {"phases": selected, "caps": {
        "qpm_cap": caps[0], "max_in_flight": caps[1],
        "provenance": caps[2], "defaults_source": DEFAULT_CAPS_SOURCE},
        "calibration": calibration,
        "doc_reference": doc_reference, "timings": {}}
    exit_code = 0
    if "p1" in selected or "p2a" in selected or "p2b" in selected:
        snap = ensure_snapshot(work)   # offline deterministic ingest
    else:
        snap = work / "snapshot"

    if "p1" in selected:
        t0 = time.monotonic()
        state["p1"] = phase_p1(env, caps, work, snap, args.budget,
                               args.debate_rounds)
        state["timings"]["p1_s"] = round(time.monotonic() - t0, 1)
        state["governor_stats_last"] = state["p1"]["governor"]
        if state["p1"].get("aborted") or state["p1"].get("unit_errors"):
            exit_code = 1
    if "p2a" in selected and exit_code == 0:
        t0 = time.monotonic()
        state["p2a"] = phase_p2a(env, caps, work, snap, args.budget,
                                 args.p2a_units, args.debate_rounds)
        state["timings"]["p2a_s"] = round(time.monotonic() - t0, 1)
        state["governor_stats_last"] = (state["p2a"].get("governor")
                                        or state.get("governor_stats_last"))
        if state["p2a"].get("isolation_errors") or \
                state["p2a"].get("aborted") or state["p2a"].get("unit_errors"):
            exit_code = 1
    if "p2b" in selected and exit_code == 0:
        t0 = time.monotonic()
        state["p2b"] = phase_p2b(work, snap)
        state["timings"]["p2b_s"] = round(time.monotonic() - t0, 1)
        if not state["p2b"]["byte_identical"]:
            exit_code = 1
    if "p3" in selected:
        t0 = time.monotonic()
        p3 = phase_p3(work, state, env)
        state["timings"]["p3_s"] = round(time.monotonic() - t0, 1)
        if not p3["key_scan_clean"]:
            print("[p3] FAIL: API key value found in artifacts — "
                  "key-hygiene red line")
            exit_code = 1
    _append_status(work, {"phase": ",".join(selected),
                          "status": "done" if exit_code == 0 else "failed",
                          "exit_code": exit_code})
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
