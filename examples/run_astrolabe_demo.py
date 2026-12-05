#!/usr/bin/env python3
"""Astrolabe deterministic demo — build graph, three answers, verify.

Each run builds a fresh store. By default the work root is a private
temporary directory created for the run, deleted again on success, and
kept on failure (a fixed, path-free message goes to stderr) so the work
root stays available for post-mortem. Pass ``--work`` to pin a path; if
a store already exists there the demo refuses and never touches it —
one-shot semantics means a pinned work root is never reused.

The demo then drives the real subprocess CLI (``python -m astrolabe``,
the only integration seam): it authors deterministic source fixtures
(hypothesis and experiment cards with fictional ids, one order ledger),
ingests two isolated team keyspaces, walks the lifecycle (add -> supersede
-> refute -> archive), prints the three answers (inventory / search /
lineage) for team alpha, runs the cross-team negative control (team beta
must hold zero alpha assets), and closes with ``verify``.

Everything is deterministic: fixed actors, fixed bytes, no wall clock,
no absolute path on stdout, relative paths only. Running the demo twice
(any work roots, including the default temporary ones) must produce
byte-identical stdout AND byte-identical work trees (CI asserts both).

    python examples/run_astrolabe_demo.py
    python examples/run_astrolabe_demo.py --work /path/to/work-root
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HYPOTHESIS = {
    "created_at": "2024-03-01",
    "falsifiable_condition": "Mean daily rank IC is <= 0 over the window.",
    "hyp_id": "H-3001",
    "mechanism": "Trailing momentum carries cross-sectional rank signal",
    "schema": "hypothesis",
    "status": "registered",
    "ttl_days": 90,
    "window": "20240102:20240506",
}
PASS_CARD = {
    "engine": "toy-momentum-0.2.0",
    "exp_id": "E-3001",
    "hyp_id": "H-3001",
    "metrics": {"n_dates": 79, "rankic_mean": 0.0312},
    "schema": "experiment_result",
    "settled_at": "2024-05-06",
    "snapshot_hash": ("3f0a91be1e10a2f5c04db26ba3f22e28a2c4f9ff7762ab9c"
                      "62a291d0a6ef5b10"),
    "verdict": "pass",
    "window": "20240102:20240506",
}
FAIL_CARD = {
    "engine": "toy-momentum-0.2.0",
    "exp_id": "E-3002",
    "hyp_id": "H-3001",
    "metrics": {"n_dates": 64, "rankic_mean": -0.0146},
    "schema": "experiment_result",
    "settled_at": "2024-08-06",
    "snapshot_hash": ("9c7fe20a4d33b81570ecf4d1c9d75c28e9f0bea2d1ad1e46"
                      "777bece11d5442f8"),
    "verdict": "fail",
    "window": "20240507:20240806",
}
ORDER_ROW = {
    "order_id": "ORD-4001",
    "params": {"factor": "mom_10_1",
               "metric": "daily rank-IC, triple-gate partitions 60/20/20",
               "settle_if": "oos rank_ic > 0.02 (pre-declared)",
               "universe": "top300"},
    "priority": 5,
    "type": "create",
}
BETA_CARD = {
    "created_at": "2024-04-01",
    "falsifiable_condition": "Liquidity-sorted long-short spread <= 0.",
    "hyp_id": "H-4001",
    "mechanism": "Illiquidity premium shows up as slow reversal.",
    "schema": "hypothesis",
    "status": "registered",
    "ttl_days": 60,
    "window": "20240401:20240701",
}


def write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, sort_keys=True) + "\n", encoding="utf-8")


def run_cli(work: Path, args: list[str]) -> str:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [sys.executable, "-m", "astrolabe", *args],
        cwd=work, env=env, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 0:
        print(f"[demo] CLI refused: {args}: {proc.stderr.strip()}",
              file=sys.stderr)
        raise SystemExit(1)
    return proc.stdout


def step(label: str, work: Path, args: list[str]) -> None:
    print(f"[step] {label}")
    print(run_cli(work, args), end="")


def step_refuse(label: str, work: Path, args: list[str]) -> None:
    """Run a command that MUST be refused (exit 2) — a live negative
    control inside the demo walk. Refusal chatter goes to stderr and
    never pollutes the byte-compared stdout face."""
    print(f"[step] {label}")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [sys.executable, "-m", "astrolabe", *args],
        cwd=work, env=env, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode != 2:
        print(f"[demo] expected a mechanism refusal (exit 2), got "
              f"{proc.returncode}: {proc.stdout!r} {proc.stderr!r}",
              file=sys.stderr)
        raise SystemExit(1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work", default=None,
                    help="demo work root; defaults to a fresh temporary "
                         "directory (deleted on success, kept on failure)")
    args = ap.parse_args()
    if args.work is None:
        # fresh store every run: a private work root the operator never
        # has to manage (never printed: stdout must stay byte-identical)
        work = Path(tempfile.mkdtemp(prefix="astrolabe-demo-"))
        temporary = True
    else:
        work = Path(args.work)
        if (work / "store").exists():
            # never erase or reuse a pinned user path: one-shot semantics
            print(f"[demo] refusing to reuse {work}: a store already "
                  f"exists there; the demo builds a fresh store and "
                  f"never touches an existing one.\n"
                  f"missing: an unused work root\n"
                  f"fix: pass a fresh path to --work (or re-run without "
                  f"--work for a temporary one), or remove the store "
                  f"yourself if this root is disposable",
                  file=sys.stderr)
            return 2
        work.mkdir(parents=True, exist_ok=True)
        temporary = False

    outcome = {"code": None, "exc": None}

    try:
        outcome["code"] = _run_demo(work)
    except BaseException as exc:  # keep the root, let the traceback fly
        outcome["exc"] = exc
        raise
    finally:
        if temporary and os.path.isdir(work):
            if outcome["exc"] is not None or (outcome["code"] or 0) != 0:
                print("[demo] demo failed: the temporary work root was "
                      "kept for inspection; delete it manually",
                      file=sys.stderr)
            else:
                shutil.rmtree(work, ignore_errors=True)
    return outcome["code"] or 0


def _run_demo(work: Path) -> int:
    write_json(work / "cards" / "H-3001.json", HYPOTHESIS)
    write_json(work / "cards" / "E-3001.json", PASS_CARD)
    write_json(work / "cards" / "E-3002.json", FAIL_CARD)
    (work / "orders").mkdir(parents=True, exist_ok=True)
    (work / "orders" / "orders.jsonl").write_text(
        json.dumps(ORDER_ROW, sort_keys=True) + "\n", encoding="utf-8")
    write_json(work / "cards-beta" / "H-4001.json", BETA_CARD)

    globs = ["--source-glob", "cards/*.json",
             "--source-glob", "orders/*.jsonl"]
    alpha = ["--team", "alpha", "--actor", "demo-curator"]
    store = ["--store", "store"]

    print("# astrolabe demo — deterministic graph walk")

    step("ingest team alpha (cards + order ledger, idempotent by "
         "fingerprint)", work, [*alpha, *store, "ingest", *globs])
    step("ingest team beta (separate keyspace, same store)",
         work, ["--team", "beta", "--actor", "beta-curator", *store,
                "ingest", "--source-glob", "cards-beta/*.json"])

    step("[answer 1/3] inventory alpha (counts, states, gap list)",
         work, [*alpha, *store, "inventory"])
    step("[answer 2/3] search alpha --query momentum (hits carry the "
         "evidence level)", work, [*alpha, *store, "search",
                                   "--query", "momentum"])
    step("[answer 3/3] lineage alpha --id E-3002 (taboo contradicts the "
         "hypothesis)", work, [*alpha, *store, "lineage", "--id", "E-3002"])
    step("lineage multi-hop: alpha --id H-3001 --hops 2",
         work, [*alpha, *store, "lineage", "--id", "H-3001", "--hops", "2"])

    step("cross-team negative control: search beta for alpha knowledge",
         work, ["--team", "beta", *store, "search", "--query", "H-3001"])
    step("cross-team negative control: inventory beta",
         work, ["--team", "beta", *store, "inventory"])

    step("manual add (asserted, no pin: warning on stderr, marked in the "
         "graph)", work, [*alpha, *store, "add", "--id", "H-3009",
                          "--type", "hypothesis",
                          "--fields",
                          '{"falsifiable_condition": "spread <= 0", '
                          '"mechanism": "mean reversion on the illiquid half"}'])
    step("manual add of the successor", work,
         [*alpha, *store, "add", "--id", "H-3010", "--type", "hypothesis",
          "--fields",
          '{"falsifiable_condition": "spread <= 0 v2", '
          '"mechanism": "mean reversion, cost-adjusted"}'])
    step("supersede H-3009 by H-3010 (supersedes edge appended)",
         work, [*alpha, *store, "supersede", "--id", "H-3009",
                "--successor", "H-3010", "--note", "design folded"])
    step("refute H-3010 (history kept, never deleted)",
         work, [*alpha, *store, "refute", "--id", "H-3010",
                "--note", "contradicted by the liquidity probe"])
    step("archive H-3010 (terminal)", work,
         [*alpha, *store, "archive", "--id", "H-3010",
          "--note", "post-mortem done"])
    step_refuse("whitelist refusal: refute an archived asset (legal "
                "successors listed)", work,
                [*alpha, *store, "refute", "--id", "H-3010",
                 "--note", "must be refused"])

    print("[verify] full-store self-check")
    print(run_cli(work, [*store, "verify"]), end="")

    print("ASTROLABE-DEMO-OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
