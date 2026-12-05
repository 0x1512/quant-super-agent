"""Astrolabe — the research semantic graph service.

Boundary statement: a standalone lineage unit. It never imports the
host engine, any sibling service, or any third-party package; it is
consumed only as a subprocess CLI (``python -m astrolabe``) and through
hash references to research artifacts. Storage lives under its own root
(default ``work/astrolabe/``) and shares no port, file, or write
channel with anything else in the repository.

The graph is a memory face, not a gate face: it holds team knowledge
(what concluded, what hypothesized, what constrained, what taboo, what
goal) so an agent can judge research direction — it never takes part
in any admission decision.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
