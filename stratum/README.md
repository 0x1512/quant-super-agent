# Stratum

A strategy version recorder: strategy assets as **immutable strata** — every
version is a content deposit pinned by sha256, every lifecycle decision is a
hash-chained event, and the whole ledger lives in a self-contained git-backed
registry that replays deterministically on any machine.

Semantically modeled on publicly restatable mechanics of a few internal
research-asset tools; the implementation is independent and carries zero code
from them.

## Boundary (read this first)

* **Standalone lineage unit.** No import of the host engine, of sibling
  services, or of any third-party package — stdlib plus a `git` binary only.
* **Subprocess CLI seam, nothing else.** Consumers spawn
  `python -m stratum …` and read canonical JSON from stdout. There is no
  library-import integration path, no HTTP face, no embedded calls.
* **Own storage root.** Default `work/stratum/registry.git` (gitignored).
  No port, no file, no write channel is shared with anything else.
* **Hash references only.** Evidence pins order artifacts by sha256; the
  registry never recomputes a backtest, never scores a strategy, and never
  holds gate math — bytes and lifecycle are its entire world.

## Quickstart

```bash
python -m stratum --team alpha --actor alice \
  register mom-core --note "core momentum family"
python -m stratum --team alpha --actor alice \
  new-version mom-core --content spec-v1.txt --note "initial spec"
python -m stratum --team alpha --actor alice \
  activate mom-core --evidence '{"uri": "orders://O-2999-0001",
  "path": "work/cards/E-2999-0001.json", "sha256": "<64 hex>"}'
python -m stratum --team alpha list
python -m stratum --team alpha export --canonical
python -m stratum --team alpha events
python -m stratum --registry work/stratum/registry.git verify
```

Global flags `--config/--registry/--team/--actor` work at both the main and
the sub-command position; the sub-command position wins.

## Lifecycle — six states, six edges, config-driven

`draft → registered → active → deprecated → archived`, with `quarantined`
side-tracking from any non-quarantined state and `release` replaying the
pre-quarantine state from the event history. An unknown id is implicitly in
`draft`; `register` promotes it. Everything (states, edges, per-edge
requirements) lives in `config/statemachine.json` — the code only enforces
what the config declares, and anything outside the whitelist is refused with
the legal successors listed.

| edge | from | to | requires |
|---|---|---|---|
| `register` | draft (implicit) | registered | note |
| `activate` | registered | active | evidence |
| `deprecate` | active | deprecated | note |
| `archive` | deprecated | archived | none |
| `quarantine` | any non-quarantined | quarantined | note |
| `release` | quarantined | origin (replayed) | evidence |
| `new_version` | any persisted state | (state unchanged) | none |

Timed transitions (`quarantine_auto_archive_days`) are **frozen OFF** for
v0.1 — the config slot exists, any non-null value fails closed at load.

## Evidence — two check levels, default machine_verified

An evidence object pins one artifact: `{uri, path, sha256, check_level}`.

* `machine_verified` (default): path must exist and its recomputed sha256
  must equal the pin — a mismatch blocks the operation; the artifact bytes
  are additionally staged into the registry's `artifacts/` zone. Verify
  re-checks every pin forever, so an artifact edited after a decision is
  detected after the fact.
* `placeholder`: warn and pass through — never stripped from events or
  exports, so unverified evidence can never masquerade as verified.

Semantic truth stays with the submitter: the registry verifies bytes, not
backtests.

## Determinism — the three git nails

The same event history produces the same `git rev-parse HEAD` and
byte-identical read faces on every machine:

1. committer identity is a fixed service constant (the machine's own git
   config is never read); the author is the `--actor`;
2. every git subprocess runs with global/system config disabled, hooks
   disabled, gpg signing off, autocrlf off, and an explicit branch;
3. commit dates derive from the event sequence (fixed logical epoch +
   `seq` seconds, UTC offset literals) — never from a clock.

The `.git` directory itself makes no byte-level promise; the invariant is
HEAD plus the two read faces (`export --canonical`, `events`). Exactly one
commit lands per event; `.locks/` (single-writer lock) is excluded from the
worktree checks via `.git/info/exclude`.

## Verify

`stratum verify` is the full-repo self-check: four-zone structure, event
chain, replay-vs-snapshot byte diff (with the first differing byte offset),
version blob hashes, evidence re-pinning, the per-commit git contract, and
worktree cleanliness. Exit codes: `0` success, `1` usage/environment,
`2` mechanism refusal. Every refusal is two-element on stderr: what was
refused, how to fix it.

## Anti-drift clauses (what this package must never grow)

* no experiment counting, no admission arithmetic, no settle procedures —
  numeric bookkeeping belongs to the engine's own ledgers; this package
  stores asset memory only and cites artifacts by hash;
* no reading of the host engine or of sibling services, and no import-based
  integration in any direction (enforced mechanically by the repo's service
  isolation test);
* no content rewriting — versions are deposits; corrections are new
  versions; a byte-identical re-deposit is refused as faked progress;
* ids are unique and never reused, not even after archiving.
