"""Stratum — a strategy version recorder on an immutable, git-backed ledger.

Boundary statement: a standalone lineage unit. It never imports the host
engine, any sibling service, or any third-party package; it is consumed
only as a subprocess CLI (``python -m stratum``) and through hash
references to order artifacts. Storage lives under its own root
(default ``work/stratum/registry.git``) and shares no port, file, or
write channel with anything else in the repository.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
