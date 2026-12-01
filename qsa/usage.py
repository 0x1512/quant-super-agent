"""LLM usage ledger — Phase 2 §2.3 (dim 7): one JSONL line per completed
LLM call, written next to run.log, so an agent run's model spend can be
audited (which layer, which model, how many tokens, how long) and the
fast/strong routing can be tuned on evidence instead of vibes.

Design constraints, all load-bearing:

* stdlib only (red line 1) — one file, one append per call.
* **A field the model endpoint does not report is recorded as ``None`` —
  never estimated.** Token counts that were never sent must not be
  invented into existence; an ``estimated`` field is forbidden by the
  §2.3 contract.
* Same treatment as ``results.tsv`` (OQ-5 default): a worktree FILE, not
  a store table — the writer is whoever holds the lease (the fencing
  protocol already guarantees the single writer), and every row carries
  ``worker`` + ``order_id`` so a resumed run's rows remain attributable.
* ``run.log`` keeps its exact Phase 1 format: the ledger is a PARALLEL
  append-only audit file, not a mutation of the existing log.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from qsa.llm import BaseLLM, LLMError
from qsa.snapshot import canonical_json

__all__ = [
    "USAGE_FILENAME",
    "USAGE_FIELDS",
    "UsageLedger",
    "open_usage",
    "sum_usage",
]

USAGE_FILENAME = "usage.jsonl"

#: The ledger's fixed field set (§2.3). ``layer`` is the routing tier
#: ("fast" | "strong"), ``model`` the concrete model name, ``escalated``
#: the §2.4 escalation flag (true = this call escalated FAST→STRONG).
#: ``worker`` / ``order_id`` attribute the row to the lease holder that
#: wrote it.
USAGE_FIELDS = ("layer", "model", "prompt_tokens", "completion_tokens",
                "total_tokens", "cached_tokens", "latency_s", "escalated",
                "worker", "order_id")


class UsageLedger:
    """Wraps an LLM (any :class:`qsa.llm.BaseLLM`) and appends one
    ``usage.jsonl`` line per completed call.

    The wrapped LLM must expose ``last_usage`` after a successful
    ``complete()`` (the Phase 2 contract on :class:`OpenAICompatLLM` and
    the offline ``provider.RuleLLM``). A call that RAISES produces no
    ledger row — usage is an audit of what actually happened, and an
    errored call consumed nothing measurable.
    """

    def __init__(self, llm: BaseLLM, path: Path, *, worker: str = "-",
                 order_id: str = "-",
                 clock: Callable[[], float] | None = None) -> None:
        self.llm = llm
        self.path = Path(path)
        self.worker = worker
        self.order_id = order_id
        self.clock = clock
        self.calls = 0

    def complete(self, system: str, user: str) -> str:
        out = self.llm.complete(system, user)
        self.calls += 1
        usage = getattr(self.llm, "last_usage", None)
        if usage is None:
            # The adapter did not report usage for this call: record
            # exactly that (None fields) instead of guessing.
            layer = getattr(self.llm, "layer", "unknown")
            model = getattr(self.llm, "model",
                            getattr(self.llm, "name", "unknown"))
            usage = {"layer": layer, "model": model}
        row = {field: usage.get(field) for field in USAGE_FIELDS[:7]}
        # §2.4 escalation flag: a routing FACT, not a measurement — a
        # call either escalated or it did not, so a missing flag is
        # False (the row IS the record of this call). Contrast token
        # fields above, where a missing value stays None (never
        # invented).
        row["escalated"] = bool(usage.get("escalated"))
        row["worker"] = self.worker
        row["order_id"] = self.order_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(canonical_json(row).decode("utf-8") + "\n")
        return out


def open_usage(llm: BaseLLM, work: Path, *, worker: str = "-",
               order_id: str = "-",
               clock: Callable[[], float] | None = None) -> UsageLedger:
    """The one construction point: ``<work>/work/usage.jsonl`` (next to
    ``run.log``), so every loop that owns ``work`` gets a spend ledger
    for free."""
    return UsageLedger(llm, Path(work) / "work" / USAGE_FILENAME,
                       worker=worker, order_id=order_id, clock=clock)


def sum_usage(path: Path) -> dict:
    """Summarize a ``usage.jsonl``: overall call count plus per-layer
    token totals. Torn trailing lines are skipped (the results.tsv
    discipline: only the unterminated tail fragment is dropped), and a
    ``None`` token field contributes nothing — it was never reported, so
    it is neither counted nor invented."""
    totals: dict[str, dict] = {}
    calls = 0
    path = Path(path)
    if not path.exists():
        return {"calls": 0, "layers": {}}
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    if lines and lines[-1] != "":
        lines = lines[:-1]  # torn trailing fragment: skip, prefix intact
    for raw in lines:
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            raise LLMError(f"corrupt usage ledger line: {raw[:80]!r}")
        if not isinstance(row, dict):
            raise LLMError("usage ledger line is not an object")
        calls += 1
        layer = str(row.get("layer", "unknown"))
        bucket = totals.setdefault(
            layer, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                    "total_tokens": 0, "cached_tokens": 0, "latency_s": 0.0})
        bucket["calls"] += 1
        for field in ("prompt_tokens", "completion_tokens", "total_tokens",
                      "cached_tokens"):
            value = row.get(field)
            if isinstance(value, (int, float)):
                bucket[field] += int(value)
        latency = row.get("latency_s")
        if isinstance(latency, (int, float)):
            bucket["latency_s"] += float(latency)
    return {"calls": calls, "layers": totals}
