"""Quant Super Agent — roles + adversarial review (v0.4).

Machine-checkable research evidence: hypothesis cards, experiment cards,
immutable data snapshots, a mechanical admission gate, a deterministic
forge emulation so the full `order -> cards -> gate -> PR` lifecycle runs
offline in seconds, and (v0.3) a gated research loop: experiment registry,
multiple-testing deflation, sandboxed LLM factor mining under budget, and
real-data ingestion. v0.4 adds ablatable quant roles and a bull/bear
adversarial review gate before admission.

Zero third-party dependencies: Python >= 3.10 standard library only.
"""

# Versioning policy (user directive 2026-12-01): ALL versions stay in the
# 0.x line (0.2.0 -> 0.3.0 -> ...) until the owner explicitly approves the
# 1.0.0 release. Historical internal milestone labels (v1.3.x / v1.4.0) in
# older docs/docstrings are R&D narrative, NOT release versions; they get
# cleaned up in the v0.3.0 docs pass. Canonical release version lives in
# pyproject.toml and must match __version__.
__version__ = "0.2.0"

from .admission import evaluate  # noqa: F401  (re-exported for convenience)
from . import checkpoint  # noqa: F401  (SUPERAGENT_PLAN #2: --resume)
