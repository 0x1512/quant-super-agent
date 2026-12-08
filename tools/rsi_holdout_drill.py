#!/usr/bin/env python3
"""EXP-RSI-EVOLUTION-01 — R-1/R-2 offline e2e drill (rehearsal tree).

Runs the sealing + tripwire path the 2026-12-09 14:00 scheduled build
will use, on MINI rehearsal worlds (tickers=8, days=20 — mechanics
only; the frozen positive-control gate face is NOT exercised), inside
``work/rsi_evolution/rehearsal/holdout_drill/``, then:

  1. seals the three-world group (H2 + H3 + W0F, ONE shared seed) with
     the builder's own ``seal_holdout_group`` (schema holdout-group-v2);
  2. replays the R-1 tripwire — must PASS (pc values vs sealed sha);
  3. tampers a frozen pc value (and its mirror) — the tripwire must
     TRIP and the runner preflight (``require_holdout_tripwire``) must
     REFUSE to start;
  4. writes the transcript to
     ``work/rsi_evolution/rehearsal/holdout_tripwire_drill.json``.

Isolation guarantees: the drill never touches the REAL sealed-world
register (its pin rows go to the drill-local register) and its files
match no ``EVIDENCE_DIGEST_PATTERNS`` include, so the sealed evolution
rehearsal evidence stays byte-stable.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_ROOT / "examples"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_plant_experiment as plant  # noqa: E402
import run_rsi_evolution as rsi  # noqa: E402
from run_llmloop_live import _write_json  # noqa: E402
from qsa.snapshot import build_snapshot, fingerprint  # noqa: E402

REHEARSAL = _ROOT / "work" / "rsi_evolution" / "rehearsal"
DRILL = REHEARSAL / "holdout_drill"
DRILL_RECORD = REHEARSAL / "holdout_tripwire_drill.json"
SEED, TICKERS, DAYS, START = 20, 8, 20, "2024-01-02"


def main() -> int:
    if DRILL.exists():
        raise SystemExit(f"drill tree {DRILL} already exists — the drill "
                         "is build-once (remove it explicitly to re-run)")
    started = time.monotonic()
    universe = rsi.sealed_world_universe()      # read-only look
    reg_work = DRILL / "register"
    # ---- 1. build + seal the mini three-world group -------------------
    selected: dict = {"seed": SEED, "seeds_scanned": 1,
                      "build_params": {"tickers": TICKERS, "days": DAYS,
                                       "start": START},
                      "worlds": {}}
    for wid, spec in rsi.HOLDOUT_WORLDS.items():
        d = DRILL / "holdout" / wid
        build_snapshot(d, seed=SEED, tickers=TICKERS, days=DAYS,
                       start=START, plant=spec)
        info = fingerprint(d)
        m = plant.pc_metrics(d)
        ok, reasons = plant.pc_gate(m, spec)
        selected["worlds"][wid] = {
            "seed": SEED, "plant": spec,
            "manifest_hash": info.manifest_hash,
            "pc": {"metrics": m, "gate_ok": ok, "gate_reasons": reasons}}
    plan = rsi.holdout_group_plan(universe, plant.WINDOW, 400, True)
    sealed = rsi.seal_holdout_group(
        DRILL, selected, universe, plan, plant.WINDOW,
        started=started, require_gates=False,
        scan_rows=[{"seed": SEED, "all_pass": False,
                    "note": "mini drill worlds; gate face not exercised"}],
        build_id=("holdout-drill-"
                  + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())),
        register_work=reg_work)
    # ---- 2. tripwire replay: must pass --------------------------------
    clean = rsi.holdout_tripwire(DRILL, reg_work)
    tripped = None
    tamper_refusal = None
    if clean["ok"]:
        # ---- 3. tamper a frozen pc value (+ mirror): must TRIP --------
        path = rsi.holdout_manifest_path(DRILL)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        before = manifest["worlds"]["h2"]["pc_block"]["ref_ic"]
        manifest["worlds"]["h2"]["pc_block"]["ref_ic"] = before + 1e-3
        manifest["ref_ic_holdout_frozen"]["h2"] = before + 1e-3
        path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        tripped = rsi.holdout_tripwire(DRILL, reg_work)
        try:
            rsi.require_holdout_tripwire(DRILL, reg_work)
        except SystemExit as exc:            # the runner REFUSES to start
            tamper_refusal = str(exc)
    record = {
        "experiment": rsi.EXPERIMENT_ID, "drill": "holdout-tripwire",
        "schema": rsi.HOLDOUT_MANIFEST_SCHEMA,
        "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mini_world_params": {"seed": SEED, "tickers": TICKERS,
                              "days": DAYS, "start": START},
        "note": "MINI rehearsal worlds: the tripwire + sealing mechanics "
                "are the scheduled build's own code path (seal_"
                "holdout_group / holdout_tripwire); the frozen positive-"
                "control gate face is NOT exercised here and the recorded "
                "gate_ok values are honest mini-world readings",
        "sealed_sha256": sealed["holdout_manifest_sha256"],
        "register_rows": [json.loads(line) for line in
                          (reg_work / "sealed_world_register.jsonl")
                          .read_text(encoding="utf-8").splitlines()
                          if line.strip()],
        "clean_tripwire": clean,
        "tampered_tripwire": tripped,
        "tamper_refusal": tamper_refusal,
        "verdict": ("pass" if (clean["ok"] and tripped is not None
                               and not tripped["ok"] and tamper_refusal)
                    else "FAIL"),
        "build_seconds": round(time.monotonic() - started, 1),
    }
    _write_json(DRILL_RECORD, record, indent=2)
    print(f"[drill] seal sha={record['sealed_sha256'][:12]}… "
          f"clean_tripwire_ok={clean['ok']} "
          f"tampered_tripwire_ok={(tripped or {}).get('ok')} "
          f"refusal={'yes' if tamper_refusal else 'no'} "
          f"verdict={record['verdict']}")
    print(f"[drill] record: {DRILL_RECORD}")
    return 0 if record["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
