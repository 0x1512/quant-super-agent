"""Evidence objects — three identity fields, two check levels (v0.1).

An evidence object pins one order artifact by content:

    {"uri": "<logical reference>", "path": "<filesystem path>",
     "sha256": "<64 hex>", "check_level": "machine_verified"}

Levels (from ``config/evidence.schema.json``):

* ``machine_verified`` — path must exist and its recomputed sha256 must
  equal the pinned hash; any mismatch BLOCKS the operation. The bytes of
  the artifact are additionally staged into the registry's ``artifacts/``
  zone (content-addressed) so the pin survives independent of the source.
* ``placeholder`` — warn and pass through; the level is never stripped
  from events or exports, so unverified evidence can never masquerade as
  verified.

Semantic truth stays with the submitter: this module verifies bytes, not
backtests — replaying a strategy and judging its metrics is the engine's
job, not the registry's. Evidence binds *which artifact* a decision
rests on; it says nothing about whether the decision was right.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .machine import sha256_file

CHECK_LEVELS = ("machine_verified", "placeholder")
REQUIRED_FIELDS = ("uri", "path", "sha256", "check_level")


class EvidenceError(Exception):
    """Every evidence refusal; message is two-element (what + how)."""


def parse_evidence(raw: str | None, default_level: str) -> dict | None:
    """Parse the ``--evidence`` JSON argument and apply the configured
    default check level. Raises EvidenceError on malformed input."""
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        raise EvidenceError(
            f"--evidence is not valid JSON ({exc}) — pass a single evidence "
            "object like '{\"uri\": ..., \"path\": ..., \"sha256\": ...}'") from exc
    if not isinstance(obj, dict):
        raise EvidenceError(
            "--evidence must be a single JSON object — arrays and scalars "
            "are not evidence")
    obj.setdefault("check_level", default_level)
    validate_shape(obj)
    return obj


def validate_shape(ev: dict) -> None:
    """Format-shape check: required fields present, sha256 hex-shaped,
    check_level in the enum."""
    missing = [k for k in REQUIRED_FIELDS
               if not isinstance(ev.get(k), str) or not ev[k]]
    if missing:
        raise EvidenceError(
            f"evidence is missing field(s) {', '.join(missing)} — evidence "
            "objects need uri/path/sha256/check_level; fix: supply the "
            "complete object")
    csha = ev["sha256"]
    if len(csha) != 64 or any(c not in "0123456789abcdef" for c in csha):
        raise EvidenceError(
            f"evidence sha256 {csha!r} is not 64 lowercase hex chars — "
            "compute it with 'sha256sum <artifact>' (or an equivalent) and "
            "pin the exact digest of the file bytes")
    if ev["check_level"] not in CHECK_LEVELS:
        raise EvidenceError(
            f"check_level {ev['check_level']!r} is not one of "
            f"{CHECK_LEVELS} — fix the evidence object or rely on the "
            "configured default")


def check_and_stage(ev: dict, artifacts_dir: Path) -> str | None:
    """Write-time check. machine_verified: path exists + pinned hash matches
    + artifact bytes staged into ``artifacts/<sha256>``. placeholder: no
    check, returns a warning string. Returns None when nothing to warn."""
    if ev["check_level"] == "placeholder":
        return ("warning: evidence check_level=placeholder — unverified, "
                "recorded as-is and never stripped from events or exports; "
                "fix: re-pin with machine_verified to block on bytes")
    path = Path(ev["path"])
    if not path.is_file():
        raise EvidenceError(
            f"evidence path '{ev['path']}' does not exist — machine_verified "
            "refuses to pin an artifact it cannot read; fix: point 'path' at "
            "the order artifact file (resolve relative to the working "
            "directory)")
    actual = sha256_file(path)
    if actual != ev["sha256"]:
        raise EvidenceError(
            f"evidence hash mismatch for '{ev['path']}': pinned "
            f"{ev['sha256']}, recomputed {actual} — a pinned digest must "
            "match the file bytes exactly; fix: recompute sha256sum and "
            "submit the correct digest (a mismatch is either a typo or a "
            "tampered artifact)")
    target = artifacts_dir / ev["sha256"]
    if not target.exists():
        target.write_bytes(path.read_bytes())
    return None


def recheck(ev: dict, artifacts_dir: Path) -> None:
    """Verify-time recheck. machine_verified: the staged copy and, when the
    source path still exists, the current file must both match the pin.
    Detects an artifact edited after the decision it was pinned for."""
    if ev["check_level"] != "machine_verified":
        return
    staged = artifacts_dir / ev["sha256"]
    if staged.is_file():
        actual = sha256_file(staged)
        if actual != ev["sha256"]:
            raise EvidenceError(
                f"staged artifact 'artifacts/{ev['sha256']}' no longer "
                f"matches its own name (recomputed {actual}) — the registry "
                "zone was edited in place; fix: restore the staged bytes "
                "from the original artifact or rebuild the registry")
    else:
        raise EvidenceError(
            f"staged artifact 'artifacts/{ev['sha256']}' is missing — the "
            "artifacts zone lost a pinned copy; fix: restore the file or "
            "rebuild the registry")
    path = Path(ev["path"])
    if not path.is_file():
        raise EvidenceError(
            f"pinned source path '{ev['path']}' is gone — machine_verified "
            "evidence must stay re-checkable; fix: restore the artifact at "
            "the pinned path or rebuild the registry")
    actual = sha256_file(path)
    if actual != ev["sha256"]:
        raise EvidenceError(
            f"pinned artifact '{ev['path']}' changed after the fact: pinned "
            f"{ev['sha256']}, current {actual} — the evidence a decision "
            "rested on was edited afterwards; fix: investigate the change, "
            "then re-pin with a fresh evidence object")
