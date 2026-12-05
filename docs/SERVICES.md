# Services

Two standalone service packages live at the repository root alongside
the engine package. Each is a separate lineage unit: own storage root,
own CLI, zero third-party dependencies, zero imports in any direction
(enforced mechanically by `tests/test_service_isolation.py`). The only
seams are **hash references** and the **subprocess CLI** — consumers
spawn `python -m <service>` and read canonical JSON from stdout.
Neither service takes part in any admission decision: they are memory
faces, not gate faces.

| service | what it remembers | storage root (gitignored) |
|---|---|---|
| [astrolabe](../astrolabe/README.md) | the research semantic graph: conclusions, hypotheses, constraints, taboos, goals, and their lineage, team-scoped | `work/astrolabe/` |
| [stratum](../stratum/README.md) | the strategy version ledger: immutable version deposits, whitelist lifecycle, evidence pins, git-backed determinism | `work/stratum/registry.git/` |

Both were semantically modeled on publicly restatable mechanics of a
few internal research-asset tools; the implementations are independent
and carry zero code from them.

## Shared discipline

* **Isolation.** No port, file, or write channel is shared with the
  engine, with each other, or with anything else. A static gate scans
  every service source for cross-package bare words, non-stdlib
  imports, dynamic import machinery, a frozen anti-drift vocabulary,
  and internal path literals.
* **Determinism.** No wall clock, no random, no absolute-path
  dependence in any persistent face. The same operation sequence
  leaves byte-identical storage files on any machine, and the demos
  run twice with byte-identical output in CI (`.github/workflows/services.yml`).
* **Canonical JSON on stdout.** Human chatter goes to stderr; every
  refusal is two-element there: what was refused, how to fix it.
  Exit codes: `0` success, `1` usage/environment, `2` mechanism refusal.
* **Team keyspaces.** All queries and writes are team-scoped via a
  required `--team` flag; a foreign keyspace is invisible, never
  shared, and multi-hop traversals cannot leak across teams.
* **Hash pins.** Evidence and origins pin artifacts by sha256;
  `verify` re-checks every pin forever, so an artifact edited after a
  decision is detected after the fact.

## Quickstart

```bash
# astrolabe: distill the work tree's structured layer into the graph
python -m astrolabe --team alpha --actor alice ingest
python -m astrolabe --team alpha inventory
python -m astrolabe --team alpha search --query momentum
python -m astrolabe --team alpha lineage --id E-3002
python -m astrolabe verify

# stratum: deposit a strategy version and walk the whitelist lifecycle
python -m stratum --team alpha --actor alice register mom-core --note "core family"
python -m stratum --team alpha --actor alice new-version mom-core --content spec.txt
python -m stratum --team alpha export --canonical
python -m stratum verify
```

Deterministic demos: `examples/run_astrolabe_demo.py` and
`examples/run_stratum_demo.py` (each defaults to a private temporary
work root, deleted on success; a pinned `--work` root is never reused).
