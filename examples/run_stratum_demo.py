#!/usr/bin/env python3
"""Stratum deterministic demo — the full six-edge lifecycle walk.

Builds a fresh registry under ``--work``, drives the real subprocess CLI
(``python -m stratum``, the only integration seam), walks one strategy
through register -> activate -> quarantine -> release -> deprecate ->
archive, plants a second team to demonstrate keyspace isolation, then
prints the two read faces (``export --canonical`` / ``events``) and runs
``verify``.

Everything is deterministic: fixed actors, fixed content bytes,
seq-derived git dates, relative paths only. Running the demo twice into
two different work roots must produce byte-identical stdout AND the same
``git rev-parse HEAD`` for both registries (CI asserts both; the diff
applies to stdout only — the ``.git`` directory makes no byte promise).

    python examples/run_stratum_demo.py --work work/stratum-demo
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SPEC_V1 = "strategy mom-core: 12m momentum, top300 universe, ic > 0.02 gate\n"
SPEC_V2 = "strategy beta-strat: mean-reversion 5d, liquidity filter on\n"
ARTIFACT = {
    "artifact": "order-evidence",
    "order_id": "O-2999-0001",
    "ticker": "AAA",
    "payload": {"ic_oos": 0.073, "window": "2024-01:2024-12"},
}


def run_cli(work: Path, args: list[str], *, env: dict) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "stratum", *args],
        cwd=work, env=env, capture_output=True, text=True,
        encoding="utf-8")
    if proc.returncode != 0:
        print(f"[demo] CLI refused: {args}: {proc.stderr.strip()}",
              file=sys.stderr)
        raise SystemExit(1)
    return proc.stdout


def git_head(work: Path) -> str:
    return subprocess.run(
        ["git", "-C", "registry.git", "rev-parse", "HEAD"],
        cwd=work, capture_output=True, text=True, check=True).stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work", default="work/stratum-demo",
                    help="demo work root (default work/stratum-demo)")
    args = ap.parse_args()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    reg = ["--registry", "registry.git"]

    # deterministic inputs: the demo authors its own artifacts, so two runs
    # pin identical bytes and identical hashes
    (work / "evidence").mkdir(exist_ok=True)
    (work / "specs").mkdir(exist_ok=True)
    artifact = work / "evidence" / "order-artifact-001.json"
    artifact.write_text(json.dumps(ARTIFACT, sort_keys=True) + "\n",
                        encoding="utf-8")
    (work / "specs" / "spec-mom-v001.txt").write_text(SPEC_V1, encoding="utf-8")
    (work / "specs" / "spec-beta-v001.txt").write_text(SPEC_V2, encoding="utf-8")
    sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
    evidence = json.dumps({
        "uri": "orders://O-2999-0001/evidence",
        "path": "evidence/order-artifact-001.json",
        "sha256": sha,
    }, sort_keys=True)

    print("# stratum demo — deterministic lifecycle walk")

    def step(label: str, cli_args: list[str]) -> None:
        out = run_cli(work, cli_args + reg, env=env)
        print(f"[step] {label}")
        print(out, end="")

    step("register (draft -> registered, note required)",
         ["--team", "alpha", "--actor", "demo-curator", "register",
          "mom-core", "--note", "core momentum family"])
    step("new-version v001 (content deposit, sha256 pinned)",
         ["--team", "alpha", "--actor", "demo-curator", "new-version",
          "mom-core", "--content", "specs/spec-mom-v001.txt",
          "--note", "initial spec"])
    step("activate (registered -> active, evidence required)",
         ["--team", "alpha", "--actor", "demo-curator", "activate",
          "mom-core", "--evidence", evidence])
    step("quarantine (active -> quarantined)",
         ["--team", "alpha", "--actor", "demo-curator", "quarantine",
          "mom-core", "--note", "drift watch"])
    step("release (quarantined -> origin replayed from history)",
         ["--team", "alpha", "--actor", "demo-curator", "release",
          "mom-core", "--evidence", evidence])
    step("deprecate (active -> deprecated)",
         ["--team", "alpha", "--actor", "demo-curator", "deprecate",
          "mom-core", "--note", "superseded by v002 design"])
    step("archive (deprecated -> archived)",
         ["--team", "alpha", "--actor", "demo-curator", "archive",
          "mom-core"])
    step("register a second team (keyspace isolation counterpart)",
         ["--team", "beta", "--actor", "beta-curator", "register",
          "beta-strat", "--note", "beta keyspace asset"])
    step("new-version for the beta asset",
         ["--team", "beta", "--actor", "beta-curator", "new-version",
          "beta-strat", "--content", "specs/spec-beta-v001.txt",
          "--note", "beta v001"])

    # isolation: each team's read faces must contain only its own assets
    for team in ("alpha", "beta"):
        print(f"[read-face] export --canonical --team {team}")
        print(run_cli(work, ["export", "--canonical", "--team", team]
                      + reg, env=env), end="")
        print(f"[read-face] events --team {team}")
        print(run_cli(work, ["events", "--team", team] + reg, env=env),
              end="")

    print("[verify] full-registry self-check")
    print(run_cli(work, ["verify"] + reg, env=env), end="")

    head = git_head(work)
    print(f"STRATUM-DEMO-OK events=10 head={head}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
