# Astrolabe

The research semantic graph service: team-scoped knowledge assets —
conclusions, hypotheses, constraints, taboos, goals — with lineage
edges, a caliber rule for every number, and a byte-replayable verify.
It is the "which direction is worth drilling" memory face for agents:
it never takes part in any admission decision.

Semantically modeled on publicly restatable mechanics of a few internal
research-asset tools; the implementation is independent and carries
zero code from them.

## Boundary (read this first)

* **Standalone lineage unit.** No import of the host engine, of sibling
  services, or of any third-party package — pure standard library.
* **Subprocess CLI seam, nothing else.** Consumers spawn
  `python -m astrolabe …` and read canonical JSON from stdout. There is
  no library-import integration path, no HTTP face, no embedded calls.
* **Own storage root.** Default `work/astrolabe/` (gitignored): an
  append-only `events.jsonl` (the single authority), a derived
  `graph.json`, and a static `meta.json` identity. No port, no file,
  no write channel is shared with anything else.
* **Hash references only.** Assets pin their source artifacts by
  sha256 (origin + cite); the graph never recomputes a backtest, never
  recounts experiments, and never re-derives gate mathematics — it
  stores distilled knowledge and the hashes that prove where it came
  from.

## The caliber rule

Any asset whose fields carry numeric values must carry the caliber
four-piece — `as_of`, `unit`, `precision_tier`, `sample_window` — as
non-empty strings. A number without its caliber may not enter the
graph, through either entry path. Ingest derives the four-piece from
the card's own structured fields (`settled_at` as of, `window` as the
sample window, `verbatim` precision, metrics named by key); manual
`add` must pass `--caliber` explicitly. Extra caliber keys are refused,
as is a caliber on a number-free asset.

## Distillation mapping (written dead in `schema.py`)

| source | asset |
|---|---|
| hypothesis card (`schema: hypothesis`) | `hypothesis` (text-only, no caliber needed) |
| experiment card, `verdict: pass` | `conclusion` |
| experiment card, `verdict: fail` | `taboo` + a `contradicts` edge to its hypothesis |
| experiment card, `verdict: inconclusive` | skipped (counted, never guessed) |
| experiment card, `verdict` absent or null | skipped (counted; zero-knowledge — no settlement conclusion, no knowledge claim; not a pin) |
| order create row with `params.settle_if` | `constraint` (`<order>:settle`) |
| order create row with `params.metric` | `goal` (`<order>:goal`) |
| anything else | skipped (counted) |

Gate admission blocks and experiment counters belong to the engine's
own ledgers and are deliberately NOT copied into the graph — a
hypothesis asset carries its mechanism and falsifiable condition, and
cites the card by hash.

## Lifecycle — four states, three edges

`active → refuted` (note required), `active → superseded` (a live
successor required; appends a `supersedes` edge), and `→ archived`
(terminal) from every non-archived state. Refuted knowledge is never
deleted: the asset stays in the graph with its state and the history
stays in the event stream. An asset's type is immutable by
construction — no event vocabulary carries a type or field mutation,
so negative knowledge cannot be silently relabeled.

## Ingest — fingerprint side-channel, read-only, idempotent

`ingest --source-glob <glob>` (repeatable; default is the measured
work-tree layout) reads the structured JSON layer only. Every source
file is fingerprinted (mtime + sha256) before and after the read; any
observed mutation refuses the whole ingest and self-incriminates, and
the mtime is discarded — the persistent face stores only the content
fingerprint (path + sha256), never a wall-clock value. A re-ingest
over unchanged sources appends zero events (idempotent); a source that
changed since its pin is refused outright — corrections flow through
the lifecycle edges, not through silent re-extraction. Path spellings
(`./a/x.json`, `a//x.json`) normalize onto one fingerprint, and digests
normalize to lowercase before any comparison.

## Verify

`astrolabe verify` replays the event stream and byte-compares the
derived graph (naming the first differing JSON field on drift), then
checks meta identity, caliber integrity, edge references (every
lineage endpoint must exist), and re-pins every machine-pinned source
(an artifact edited after the fact FAILS; a moved source is reported
as an unchecked warning). Exit codes: `0` success, `1`
usage/environment, `2` mechanism refusal. Every refusal is two-element
on stderr: what was refused, how to fix it.

## Commands

```
ingest    distill structured source files (read-only, idempotent)
add       register one asset by hand (same caliber gate as ingest)
refute    active -> refuted (note required, history kept)
supersede active -> superseded by a live successor
archive   -> archived (terminal)
inventory counts, state distribution, gap list (open hypotheses)
search    field matching; hits carry their evidence level
lineage   multi-hop traversal (never crosses team keyspaces)
verify    full-store self-check
```

`--team` is required everywhere except `verify` — team keyspaces are
isolated, and a foreign asset is invisible, never shared. Write
commands require `--actor`. Single-writer assumption: concurrent
writers are not coordinated in v0.1; `verify` is the gate that catches
any resulting drift.

## Anti-drift clauses (what this package must never grow)

* no experiment counting, no admission arithmetic, no settle
  procedures — numeric bookkeeping belongs to the engine's own ledgers;
  this package stores knowledge memory only and cites artifacts by
  hash;
* no reading of the host engine or of sibling services, and no
  import-based integration in any direction (enforced mechanically by
  the repo's service isolation test);
* no HTTP face, no graph database, no free-text/LLM extraction layer in
  v0.1 — the structured JSON layer is the whole world.
