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
import os
from pathlib import Path
from typing import Callable

from qsa.llm import BaseLLM, LLMError
from qsa.snapshot import canonical_json

__all__ = [
    "USAGE_FILENAME",
    "USAGE_FIELDS",
    "PRICE_TABLE_ENV",
    "UsageLedger",
    "open_usage",
    "sum_usage",
    "load_price_table",
    "price_for",
    "cost_usd_for",
]

USAGE_FILENAME = "usage.jsonl"

#: Env var holding the PATH to the price table JSON (§2.3): a file
#: mapping model name → {"in_per_1k": x, "out_per_1k": y}. Unset → no
#: table → every row's ``cost_usd`` is null (the report says 价格表未配
#: 置，成本不估 — a gap is recorded, never estimated into existence).
PRICE_TABLE_ENV = "QSA_PRICE_TABLE"

#: The ledger's fixed field set (§2.3). ``layer`` is the routing tier
#: ("fast" | "strong"), ``model`` the concrete model name, ``escalated``
#: the §2.4 escalation flag (true = this call escalated FAST→STRONG).
#: ``worker`` / ``order_id`` attribute the row to the lease holder that
#: wrote it.
USAGE_FIELDS = ("layer", "model", "prompt_tokens", "completion_tokens",
                "total_tokens", "cached_tokens", "latency_s", "escalated",
                "worker", "order_id")


# ----------------------------------------------------------- price table
def load_price_table(path: "str | Path") -> dict[str, dict[str, float]]:
    """Load the §2.3 price table: ``{"<model>": {"in_per_1k": x,
    "out_per_1k": y}}`` (USD per 1k tokens). A CONFIGURED table that
    cannot be read/parsed is a hard error (fail loud, the costs-v2
    discipline: ambiguity is refused, not papered over) — while an
    UNCONFIGURED run simply has no table and costs stay null."""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LLMError(f"price table not found: {p}") from exc
    except json.JSONDecodeError as exc:
        raise LLMError(f"price table is not valid JSON: {p} ({exc})") from exc
    if not isinstance(raw, dict):
        raise LLMError("price table must be a JSON object keyed by model")
    table: dict[str, dict[str, float]] = {}
    for model, price in raw.items():
        if not isinstance(price, dict):
            raise LLMError(f"price entry for {model!r} must be an object")
        for key in ("in_per_1k", "out_per_1k"):
            value = price.get(key)
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or value < 0):
                raise LLMError(
                    f"price {model!r}.{key} must be a non-negative number")
        table[str(model)] = {"in_per_1k": float(price["in_per_1k"]),
                             "out_per_1k": float(price["out_per_1k"])}
    return table


def price_for(table: dict[str, dict[str, float]] | None,
              model: object) -> dict[str, float] | None:
    """The price entry for a model, or None (unconfigured/unlisted)."""
    if not table:
        return None
    return table.get(str(model))


def cost_usd_for(usage: dict, table: dict[str, dict[str, float]] | None
                 ) -> float | None:
    """Per-call cost in USD, or None. None is the honest answer whenever
    an ingredient is missing — no table, no price for this model, or a
    token count the endpoint never reported (§2.3: 宁可空缺不编数)."""
    price = price_for(table, usage.get("model"))
    if price is None:
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if (not isinstance(prompt, (int, float)) or isinstance(prompt, bool)
            or not isinstance(completion, (int, float))
            or isinstance(completion, bool)):
        return None
    # sum BEFORE dividing: keeps exact decimal-friendly floats for the
    # canned token counts tests pin (e.g. (50+30)/1000 == 0.08).
    return (prompt * price["in_per_1k"]
            + completion * price["out_per_1k"]) / 1000.0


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
                 clock: Callable[[], float] | None = None,
                 price_table: dict[str, dict[str, float]] | None = None) -> None:
        self.llm = llm
        self.path = Path(path)
        self.worker = worker
        self.order_id = order_id
        self.clock = clock
        # §2.3 price table: explicit argument wins; otherwise the env
        # PATH (a configured-but-broken path fails LOUD here, before any
        # ledger row exists); unset → None → every cost_usd stays null.
        if price_table is not None:
            self.price_table = price_table
        elif os.environ.get(PRICE_TABLE_ENV, "").strip():
            self.price_table = load_price_table(os.environ[PRICE_TABLE_ENV])
        else:
            self.price_table = None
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
        # §2.3 cost accounting: from the price table + the REPORTED
        # tokens only — a missing price or a missing token field stays
        # null (never estimated into existence).
        row["cost_usd"] = cost_usd_for(usage, self.price_table)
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
               clock: Callable[[], float] | None = None,
               price_table: dict[str, dict[str, float]] | None = None
               ) -> UsageLedger:
    """The one construction point: ``<work>/work/usage.jsonl`` (next to
    ``run.log``), so every loop that owns ``work`` gets a spend ledger
    for free. ``price_table`` follows :class:`UsageLedger` (explicit
    dict → env path → none)."""
    return UsageLedger(llm, Path(work) / "work" / USAGE_FILENAME,
                       worker=worker, order_id=order_id, clock=clock,
                       price_table=price_table)


def sum_usage(path: Path) -> dict:
    """Summarize a ``usage.jsonl``: overall call count plus per-layer
    token/cost totals. Torn trailing lines are skipped (the results.tsv
    discipline: only the unterminated tail fragment is dropped), and a
    ``None`` token field contributes nothing — it was never reported, so
    it is neither counted nor invented. Costs aggregate the same way:
    reported ``cost_usd`` sums, null/absent ones are counted as
    ``cost_null_rows`` (the honest "成本不估" surface), and §2.4
    escalations are counted per layer."""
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
                    "total_tokens": 0, "cached_tokens": 0, "latency_s": 0.0,
                    "cost_usd": 0.0, "cost_null_rows": 0, "escalated": 0})
        bucket["calls"] += 1
        for field in ("prompt_tokens", "completion_tokens", "total_tokens",
                      "cached_tokens"):
            value = row.get(field)
            if isinstance(value, (int, float)):
                bucket[field] += int(value)
        latency = row.get("latency_s")
        if isinstance(latency, (int, float)):
            bucket["latency_s"] += float(latency)
        # §2.3 cost aggregation: only REPORTED costs sum; a null cost is
        # counted as unknown (报告标「价格表未配置，成本不估」) — it is
        # neither counted as spend nor invented into one. Rows from a
        # pre-cost ledger (no cost_usd key at all) count as unknown too.
        cost = row.get("cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            bucket["cost_usd"] += float(cost)
        else:
            bucket["cost_null_rows"] += 1
        if row.get("escalated"):
            bucket["escalated"] += 1
    return {"calls": calls, "layers": totals}
