"""Evoloop — v0.3.0 Phase 2 (dimension 6): the bounded evolution inner loop.

Three direction slots advance in LOCKSTEP (single-threaded, round-
synchronized — slot0 → slot1 → slot2 is one round). This is deliberate
(red line 3): every results.tsv row is uniquely decided by
``(round, slot)``, so a replay is byte-identical; real concurrency lives
in ``qsa/parallel``/``qsa/dispatch`` (whose "identical to serial" contract
is already pinned by tests) and order-level concurrency lives in the
daemon/queue planes. The "3 slots" of the design are logical concurrency —
direction diversity against anchoring — not CPU threads.

Per round, per slot: propose a hypothesis (a ``failure_brief`` MUST have
been built first — constructive enforcement, missing brief raises before
any generation), run the candidate through the SAME kernel as every other
candidate (``factorforge.evaluate_specs`` → ``sandbox.run_factor`` →
``offense.evaluate``), and judge the net gain mechanically off the
structured ``oos_ic`` field (never log scraping — audit E-2).

Failure gradients (all budgets mechanical):

* stall (``STALL_ROUNDS=3`` rounds without net gain, ``MIN_GAIN=1e-4``)
  → fork ONCE per slot (new lineage, brief REBUILT) → stall again → kill
  into the graveyard v2 tiers (a single implementation death is
  ``parked``/``thin``, never a family ban);
* syntax/runtime errors → bounded repair (≤ ``MAX_REPAIRS_PER_LINEAGE=2``
  per lineage, ≤ ``MAX_REPAIRS_PER_ORDER=4`` per order), exhaustion kills
  the lineage; a ``sandbox.SandboxError`` safety refusal is repaired ZERO
  times — the sandbox is a boundary, not a negotiation;
* all three counters of :class:`LoopBudget` (rounds / wall clock /
  llm calls) are hard stops: touching the ceiling forces
  ``settlement_forced`` — which still walks the admission verdict gate.
  The budget ends the loop, never the verify discipline.

Lease relationship (Phase 1 write-fencing's first production caller):
the evoloop worker IS the order's lease holder. Every round starts with
``store.heartbeat``; a ``LeaseLostError`` kills the worker immediately —
zero further writes of any kind, results.tsv included (a stale token's
delayed line must be impossible). Round end performs the two fenced
writes: ``set_order_summary`` (progress) and ``save_checkpoint_fenced``
(resume point). The append-only ledger lives at
``<worktree>/results.tsv`` — a worktree file, not a seventh store table
(the six-table schema is the frozen Phase 1 surface).

非实盘 boundary (red line 4): this loop explores FACTOR CANDIDATES in a
research sandbox; nothing here places orders or touches a broker.

    Determinism (red line 3): the clock is injected, the ledger is
    append-only with fixed formatting, slot order is sorted, and both
    the generator and the repairer are injected callables — offline the
    loop is a pure function of (inputs, callables, clock).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import admission, graveyard, sandbox
from .factorforge import WINDOWS, evaluate_specs
from .store import LeaseLostError, Store   # noqa: F401 (re-export convenience)

# ------------------------------------------------------------------ knobs
MIN_GAIN = 1e-4                  # net-gain epsilon (design OQ-2 default)
STALL_ROUNDS = 3                 # rounds without net gain before the fork
MAX_FORKS_PER_SLOT = 1           # forks per slot lineage-chain
MAX_REPAIRS_PER_LINEAGE = 2      # syntax/runtime repairs per lineage
MAX_REPAIRS_PER_ORDER = 4        # order-level repair ceiling
MAX_REFILL_FACTOR = 2            # refill ceiling = factor × initial slots
DEFAULT_MAX_SLOTS = 3            # the 3 direction slots
NOTE_MAX = 200                   # results.tsv note column cap

DIRECTIONS = ("momentum", "reversal", "volume-shock",
              "liquidity", "volatility")

EVENTS = ("hypothesis", "fork", "kill", "score", "repair",
          "repair_exhausted", "settlement_forced", "settled", "lease_lost")

LEDGER_COLUMNS = ("round", "slot", "event", "code_hash", "score", "note")


# ----------------------------------------------------------------- budget
class LoopBudget:
    """The hard-stop counters of §1.6. ``budget.py`` stays the thesis
    E[IR] estimator; THIS class is the loop guard (rounds / wall clock /
    llm calls), all on an injected clock."""

    def __init__(self, max_rounds: int, wall_clock_s: float | None = None,
                 max_llm_calls: int | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        if int(max_rounds) < 0:
            raise ValueError("max_rounds must be >= 0")
        self.max_rounds = int(max_rounds)
        self.wall_clock_s = wall_clock_s
        self.max_llm_calls = max_llm_calls
        self.clock = clock or time.time
        self.started_at = self.clock()
        self.rounds_used = 0
        self.llm_calls = 0

    def count_llm_call(self) -> None:
        self.llm_calls += 1

    def exhausted(self) -> str | None:
        """Which ceiling was touched, or None. Fixed check order
        (rounds → wall → llm_calls) keeps the settlement note
        deterministic when two ceilings trip in the same instant."""
        if self.rounds_used >= self.max_rounds:
            return "rounds"
        if (self.wall_clock_s is not None
                and self.clock() - self.started_at >= self.wall_clock_s):
            return "wall"
        if (self.max_llm_calls is not None
                and self.llm_calls >= self.max_llm_calls):
            return "llm_calls"
        return None


# ----------------------------------------------------------------- ledger
def _cell(text: Any) -> str:
    """TSV-safe, note-capped cell text (no tabs/newlines may sneak in)."""
    out = str(text).replace("\t", " ").replace("\r", " ").replace("\n", " ")
    return out[:NOTE_MAX]


def _note_field(note: str, key: str) -> "str | None":
    """Structured extraction from a ``key=value;key=value`` note cell.
    The note column is the ledger's structured-extras surface; consumers
    (Layer2 spin detection, explain) read it BY FIELD NAME, never by
    substring scan (audit E-2)."""
    for part in str(note).split(";"):
        if part.startswith(key + "="):
            return part.split("=", 1)[1]
    return None


def _score_text(score: float | None) -> str:
    return "-" if score is None else format(float(score), ".10g")


class ResultsLedger:
    """The append-only anti-rollback ledger (§1.5).

    One ``write()`` call per row, ``\n``-terminated, header first — the
    loop contains NO truncate/rewrite path anywhere. Crash tolerance:
    ``rows()`` drops only an unterminated trailing fragment (the prefix
    bytes stay untouched), so a resumed worker continues a byte-identical
    prefix. Not a store table: the writer is whoever holds the lease
    (the fencing protocol already guarantees the single writer).
    """

    def __init__(self, path: "str | Path") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("\t".join(LEDGER_COLUMNS) + "\n",
                                 encoding="utf-8")

    def append(self, round_no: int, slot: Any, event: str, *,
               code_hash: str = "-", score: float | None = None,
               note: str = "") -> None:
        if event not in EVENTS:
            raise ValueError(f"illegal ledger event {event!r} "
                             f"(one of {EVENTS})")
        line = "\t".join((str(round_no), str(slot), event,
                          _cell(code_hash), _score_text(score),
                          _cell(note))) + "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)                     # ONE write call per row

    def raw_rows(self) -> list[dict[str, str]]:
        """Structurally parsed rows (csv module by column, never grep).
        An incomplete trailing line (crash mid-write) is skipped; the
        prefix bytes are preserved on disk regardless."""
        text = self.path.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            text = text[:text.rfind("\n") + 1]
        reader = csv.DictReader(
            io.StringIO(text), fieldnames=list(LEDGER_COLUMNS),
            delimiter="\t")
        out = []
        for row in reader:
            if row.get("round") in (None, "round"):
                continue                        # header
            out.append(row)
        return out

    def line_count(self) -> int:
        """Data-line cursor (header excluded) — the checkpoint cursor."""
        return len(self.raw_rows())


# ------------------------------------------------------------------ slots
@dataclass
class SlotState:
    """One direction slot (§1.2). ``status`` ∈ alive|forked|killed|settled."""
    slot_id: int
    family: str
    lineage: int = 0
    best_score: float | None = None
    stall_count: int = 0
    repairs_used: int = 0
    forks_used: int = 0
    refills_used: int = 0
    status: str = "alive"
    code: str | None = None
    best_row: dict[str, Any] | None = None
    history: list[str] = field(default_factory=list)

    def as_snapshot(self) -> dict[str, Any]:
        return {"slot_id": self.slot_id, "family": self.family,
                "lineage": self.lineage, "best_score": self.best_score,
                "stall_count": self.stall_count,
                "repairs_used": self.repairs_used,
                "forks_used": self.forks_used,
                "refills_used": self.refills_used, "status": self.status}


def direction_for(slot_id: int, lineage: int) -> str:
    """Deterministic direction family for a slot's lineage: slot 0/1/2
    start on different families (anti-anchoring diversity), a fork or
    refill moves to the next family in rotation."""
    return DIRECTIONS[(slot_id + lineage) % len(DIRECTIONS)]


# ------------------------------------------------------- failure brief (§1.4)
def build_failure_brief(graveyard_path: "str | Path",
                        blackboard: Any = None) -> dict[str, Any]:
    """The negative-constraint brief every new hypothesis MUST carry.

    graveyard.load() → banned families are excluded outright, parked
    cells may return only with a different implementation (the autopsy's
    closest margin rides along), thin cells carry the data-plane revive
    hint; blackboard structured failure entries (data_pitfall /
    decay_event / order_note) are summarized in. ``digest`` = the first
    16 hex of sha256 over the canonical JSON — the hypothesis ledger row
    pins it. Callers who skip this construction do not get a softer
    prompt, they get a ValueError out of :meth:`EvolutionLoop.run_round`.
    """
    yard = graveyard.load(Path(graveyard_path))
    banned, parked, thin = [], [], []
    for cell in sorted(yard["cells"]):
        rec = yard["cells"][cell]
        tier = rec.get("tier")
        if tier == "banned":
            banned.append(cell)
        elif tier == "parked":
            margins = [i.get("autopsy", {}).get("closest_margin")
                       for i in rec.get("implementations", {}).values()
                       if isinstance(i.get("autopsy"), dict)]
            margin = next((m for m in margins if m is not None), None)
            parked.append({"cell": cell, "autopsy_margin": margin})
        elif tier == "thin":
            thin.append({"cell": cell,
                         "revive_hint": "re-judgeable if the data plane grows"})
    board = []
    if blackboard is not None:
        for e in blackboard.entries():
            if e.get("kind") in ("data_pitfall", "decay_event", "order_note"):
                board.append({"kind": e["kind"], "title": e.get("title", ""),
                              "body": e.get("body", "")[:NOTE_MAX]})
    brief = {"banned": banned, "parked": parked, "thin": thin,
             "board": board}
    canon = json.dumps(brief, sort_keys=True, ensure_ascii=False,
                       separators=(",", ":"))
    brief["digest"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]
    return brief


def _note_brief_digest(brief: dict[str, Any] | None) -> str:
    return str((brief or {}).get("digest", ""))


class LeaseBusyError(RuntimeError):
    """Another worker holds a LIVE lease on the order — this worker
    must not run (the atomic ``taken`` result of ``takeover_lease``,
    judged by the caller — audit F-2 discipline)."""


def acquire_worker_lease(store: Store, order_id: str, worker_id: str, *,
                         ttl_s: float,
                         worktree: "str | Path") -> int:
    """The evoloop worker's lease bootstrap. Branches on the ATOMIC
    ``taken`` result: a live lease raises :class:`LeaseBusyError` (never
    a false takeover), a fresh/expired lease returns the caller's new
    monotonic fencing token."""
    res = store.takeover_lease(order_id, worker_id, ttl_s=ttl_s,
                               worktree_path=str(worktree))
    if not res["taken"]:
        raise LeaseBusyError(
            f"order {order_id!r} lease is live and held by "
            f"{res.get('holder')!r} (token {res.get('token')})")
    return res["token"]


# ------------------------------------------------------------- the loop
class EvolutionLoop:
    """The dimension-6 inner loop over one order's candidate directions.

    ``generate_fn(brief, family) -> str`` and
    ``repair_fn(code, error_class, error_text, brief) -> str`` are the
    injected model faces (offline: deterministic templates; gateway:
    the STRONG tier per the design's tier table). Each invocation counts
    one llm call against :class:`LoopBudget` — the offline loop and the
    online loop share the same accounting.
    """

    def __init__(self, worktree: "str | Path", generate_fn: Callable,
                 repair_fn: Callable | None = None, *,
                 inputs: dict[str, Any] | None = None,
                 basis: list[dict[str, Any]] | None = None,
                 max_rounds: int = 10, wall_clock_s: float | None = None,
                 max_llm_calls: int | None = None,
                 clock: Callable[[], float] | None = None,
                 min_gain: float = MIN_GAIN,
                 max_slots: int = DEFAULT_MAX_SLOTS,
                 graveyard_path: "str | Path | None" = None,
                 blackboard: Any = None,
                 settle_gate: Callable | None = None,
                 store: Store | None = None, order_id: str = "evo-offline",
                 worker_id: str = "evoloop-worker",
                 fencing_token: int | None = None,
                 lease_ttl_s: float = 300.0) -> None:
        self.worktree = Path(worktree)
        self.worktree.mkdir(parents=True, exist_ok=True)
        self.generate_fn = generate_fn
        self.repair_fn = repair_fn
        self.inputs = inputs or {}
        self.basis = basis
        self.min_gain = float(min_gain)
        self.max_slots = int(max_slots)
        self.budget = LoopBudget(max_rounds, wall_clock_s, max_llm_calls,
                                 clock)
        self.clock = self.budget.clock
        self.graveyard_path = (Path(graveyard_path) if graveyard_path
                               else self.worktree / "graveyard.json")
        self.blackboard = blackboard
        self.settle_gate = settle_gate or default_settle_gate
        self.ledger = ResultsLedger(self.worktree / "results.tsv")
        self.slots: dict[int, SlotState] = {}
        self.round_no = 0
        self.order_repairs = 0
        self.settlement: dict[str, Any] | None = None
        # lease plane (optional: offline tests may drive the bare loop)
        self.store = store
        self.order_id = order_id
        self.worker_id = worker_id
        self.fencing_token = fencing_token
        self.lease_ttl_s = lease_ttl_s
        self._checkpoint_seq = 0
        for i in range(self.max_slots):
            self.slots[i] = SlotState(i, direction_for(i, 0))

    # ------------------------------------------------------ lease plane
    def _heartbeat(self) -> None:
        """Round-start renewal. LeaseLostError propagates: the worker
        kills itself and writes NOTHING further (results.tsv included)."""
        if self.store is None:
            return
        self.store.heartbeat(self.order_id, self.worker_id,
                             fencing_token=self.fencing_token,
                             ttl_s=self.lease_ttl_s)

    def _fence_round(self, summary: dict[str, Any]) -> None:
        """The two round-end fenced writes (§1.7). Raises LeaseLostError
        on a lost lease — after which this worker never writes again.

        The summary carries a worker-reported ``budget`` block (Phase 2
        dim 9): the live LoopBudget counters, so the watchdog Layer1 W3
        rule can RECONSTRUCT the budget and call ``exhausted()`` — the
        same judgment object, read through structured fields, no
        log-scraping (audit E-2). Additive keys only: every Phase 2 M1
        summary key is preserved verbatim.
        """
        if self.store is None:
            return
        b = self.budget
        summary = dict(summary)
        summary.setdefault("budget", {
            "max_rounds": b.max_rounds, "rounds_used": b.rounds_used,
            "wall_clock_s": b.wall_clock_s,
            "elapsed_s": b.clock() - b.started_at,
            "max_llm_calls": b.max_llm_calls, "llm_calls": b.llm_calls})
        self.store.set_order_summary(self.order_id, summary,
                                     worker_id=self.worker_id,
                                     fencing_token=self.fencing_token)
        self._checkpoint_seq = max(self._checkpoint_seq, self.round_no)
        self.store.save_checkpoint_fenced(
            self.order_id, self._checkpoint_seq, "evoloop",
            {"round": self.round_no,
             "worktree": str(self.worktree),
             "slots": [s.as_snapshot()
                       for s in sorted(self.slots.values(),
                                       key=lambda s: s.slot_id)],
             "ledger_lines": self.ledger.line_count()},
            worker_id=self.worker_id, fencing_token=self.fencing_token)

    # ------------------------------------------------------- candidates
    def _code_hash(self, code: str) -> str:
        return hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]

    def _propose(self, slot: SlotState, brief: dict[str, Any]) -> None:
        """New hypothesis for the slot. brief is REQUIRED — a caller
        without one is a prompt-discipline bug, so it raises (§1.4)."""
        if not brief or not brief.get("digest"):
            raise ValueError(
                "failure_brief missing before a new hypothesis — "
                "run_round requires a built brief (§1.4 constructive "
                "enforcement, graveyard/blackboard read first)")
        self.budget.count_llm_call()
        slot.code = self.generate_fn(brief, slot.family)
        self.ledger.append(self.round_no, slot.slot_id, "hypothesis",
                           code_hash=self._code_hash(slot.code),
                           note=f"family={slot.family};"
                                f"lineage={slot.lineage};"
                                f"brief={brief['digest']}")

    def _run_candidate(self, slot: SlotState, code: str) -> dict[str, Any]:
        """Sandbox + residual scoring via the shared kernel
        (factorforge.evaluate_specs — reuse, not re-implement)."""
        spec = {"id": f"evo-s{slot.slot_id}-L{slot.lineage}",
                "family": slot.family, "source": "evoloop",
                "desc": f"evoloop {slot.family} lineage {slot.lineage}",
                "code": code,
                "code_fp": hashlib.sha256(code.encode()).hexdigest()[:8],
                "fills": ["none"]}
        rows = evaluate_specs([spec], self.inputs, self.basis)
        return rows[0] if rows else {"ok": False}

    def _classify(self, code: str) -> tuple[str, Any]:
        """(class, detail) for a candidate's failure mode, mechanically:
        compile() → syntax; AST whitelist refusal → 'refused' (zero
        repairs, the boundary holds); sandbox execution failure →
        runtime (repairable)."""
        try:
            compile(code, "<candidate>", "exec")
        except (SyntaxError, ValueError) as exc:
            return "syntax", exc
        try:
            sandbox.check_code(code)
        except sandbox.SandboxError as exc:
            return "refused", exc
        try:
            sandbox.run_factor(code, self.inputs.get("closes", {}),
                               sorted(self.inputs.get("closes", {})),
                               self.inputs.get("dates", []),
                               volumes=self.inputs.get("volumes"),
                               opens=self.inputs.get("opens"))
        except sandbox.SandboxError as exc:
            return "runtime", exc
        return "clean", None

    # ------------------------------------------------------- kill / fork
    def _graveyard_kill(self, slot: SlotState, reasons: list[str]) -> str:
        """Record the death in graveyard v2 tiers (never a family ban):
        a judged implementation death is ``fail`` → parked (revivable
        with a new implementation); an unjudgeable death (no score ever)
        records thin (data-plane bound)."""
        yard = graveyard.load(self.graveyard_path)
        implementation = f"{slot.family}-L{slot.lineage}"
        judged = bool(slot.best_row and slot.best_row.get("oos_ic") is not None)
        verdict = "fail" if judged else None
        tier = graveyard.record_verdict(
            yard, slot.family, implementation, verdict, reasons,
            slot.best_row or {}, gate_version="evoloop", loop=self.round_no)
        graveyard.save(self.graveyard_path, yard)
        return tier

    def _kill(self, slot: SlotState, note: str,
              reasons: list[str]) -> None:
        tier = self._graveyard_kill(slot, reasons)
        self.ledger.append(self.round_no, slot.slot_id, "kill",
                           note=f"{note};tier={tier}")
        slot.status = "killed"
        slot.code = None
        slot.history.append(f"r{self.round_no}:killed:{note}")

    def _refill_dead_slots(self, brief: dict[str, Any]) -> None:
        """Dead slots come back with a NEW direction next round, bounded
        by MAX_REFILL (2× initial slots) so kill-all-refill cannot churn
        the budget forever; refill exhaustion is an honest path to an
        early (negative) settlement."""
        ceiling = self.max_slots * MAX_REFILL_FACTOR
        for slot in sorted(self.slots.values(), key=lambda s: s.slot_id):
            if slot.status != "killed":
                continue
            if sum(s.refills_used for s in self.slots.values()) >= ceiling:
                break                              # refill budget spent
            slot.refills_used += 1
            slot.lineage += 1                      # fresh lineage: fresh budgets
            slot.family = direction_for(slot.slot_id, slot.lineage)
            slot.stall_count = 0
            slot.repairs_used = 0
            slot.forks_used = 0
            slot.best_row = None
            slot.best_score = None
            slot.status = "alive"
            slot.history.append(f"r{self.round_no}:refill:{slot.family}")
            self._propose(slot, brief)

    def _fork(self, slot: SlotState, brief: dict[str, Any]) -> None:
        """The forced fork: lineage+1, direction rotates, stall and
        repair budgets reset for the new lineage, and the negative-
        constraint brief is REBUILT (not reused) before the new
        hypothesis."""
        slot.forks_used += 1
        slot.lineage += 1
        slot.family = direction_for(slot.slot_id, slot.lineage)
        slot.stall_count = 0
        slot.repairs_used = 0
        slot.code = None
        slot.status = "forked"
        slot.history.append(f"r{self.round_no}:fork:{slot.family}")
        self.ledger.append(self.round_no, slot.slot_id, "fork",
                           note=f"family={slot.family};lineage={slot.lineage}")
        rebuilt = build_failure_brief(self.graveyard_path, self.blackboard)
        self._propose(slot, rebuilt)

    # ------------------------------------------------------ slot advance
    def _score_and_stall(self, slot: SlotState, row: dict[str, Any],
                         brief: dict[str, Any]) -> None:
        ic = row.get("oos_ic")
        gained = (isinstance(ic, (int, float)) and not isinstance(ic, bool)
                  and slot.best_score is not None
                  and ic > slot.best_score + self.min_gain)
        first = (isinstance(ic, (int, float)) and not isinstance(ic, bool)
                 and slot.best_score is None)
        if gained or first:
            slot.best_score = float(ic)
            slot.best_row = row
            slot.stall_count = 0
            self.ledger.append(self.round_no, slot.slot_id, "score",
                               code_hash=self._code_hash(slot.code or ""),
                               score=float(ic),
                               note=f"gain={'true' if (gained or first) else 'false'};"
                                    f"family={slot.family}")
            return
        slot.stall_count += 1
        self.ledger.append(self.round_no, slot.slot_id, "score",
                           code_hash=self._code_hash(slot.code or ""),
                           score=ic if isinstance(ic, (int, float))
                           else None,
                           note=f"gain=false;stall={slot.stall_count};"
                                f"family={slot.family}")
        if slot.stall_count >= STALL_ROUNDS:
            if slot.forks_used < MAX_FORKS_PER_SLOT:
                self._fork(slot, brief)            # takes effect THIS round:
                # the fork event + its rebuilt-brief hypothesis land in the
                # trigger round; the new lineage's first evaluation is the
                # next advance (stall budget starts clean, per §1.2).
            else:
                self._kill(slot, "stalled", [
                    f"no net gain over {slot.best_score} for "
                    f"{STALL_ROUNDS} rounds"])

    def _repair_gradient(self, slot: SlotState, cls: str, detail: Any,
                         brief: dict[str, Any]) -> None:
        """Bounded syntax/runtime repair ladder; exhaustion sends the
        slot down the §1.2 stall path (fork if the slot still has its
        fork, else kill)."""
        while True:
            if (self.repair_fn is None
                    or slot.repairs_used >= MAX_REPAIRS_PER_LINEAGE
                    or self.order_repairs >= MAX_REPAIRS_PER_ORDER):
                self.ledger.append(self.round_no, slot.slot_id,
                                   "repair_exhausted",
                                   note=f"class={cls};"
                                        f"order_repairs={self.order_repairs}")
                if slot.forks_used < MAX_FORKS_PER_SLOT:
                    self._fork(slot, brief)   # stall path: fork if it has one
                else:
                    self._kill(slot, f"repair_exhausted:{cls}", [
                        f"{cls} error not repaired within budget"])
                return
            slot.repairs_used += 1
            self.order_repairs += 1
            self.budget.count_llm_call()
            fixed = self.repair_fn(slot.code or "", cls, str(detail), brief)
            self.ledger.append(self.round_no, slot.slot_id, "repair",
                               code_hash=self._code_hash(fixed),
                               note=f"class={cls}")
            slot.code = fixed
            outcome = self._classify(fixed)
            if outcome[0] == "clean":
                row = self._run_candidate(slot, fixed)
                self._score_and_stall(slot, row, brief)
                return
            if outcome[0] == "refused":
                self._kill(slot, "refused:sandbox", [
                    f"sandbox refusal after repair: {outcome[1]}"])
                return
            cls, detail = outcome                  # next ladder rung

    def _advance_once(self, slot: SlotState, brief: dict[str, Any]) -> None:
        """One evaluation attempt for the slot: a slot without a
        candidate proposes one and immediately runs it — the fresh
        hypothesis gets its first shot in the very round it was born."""
        if slot.code is None:
            self._propose(slot, brief)
        outcome = self._classify(slot.code)
        if outcome[0] == "clean":
            self._score_and_stall(slot, self._run_candidate(slot, slot.code),
                                  brief)
        elif outcome[0] == "refused":
            # the safety boundary gets ZERO repairs (G-1 isomorph:
            # model discretion never touches the safety plane)
            self._kill(slot, "refused:sandbox",
                       [f"sandbox refusal: {outcome[1]}"])
        else:
            self._repair_gradient(slot, outcome[0], outcome[1], brief)

    # ------------------------------------------------------------ rounds
    def run_round(self, failure_brief: dict[str, Any] | None) -> dict:
        """One lockstep round: refill → slots in id order → fenced writes.

        ``failure_brief`` is REQUIRED (None or digest-less → ValueError
        BEFORE anything is generated or written).
        """
        if not failure_brief or not failure_brief.get("digest"):
            raise ValueError(
                "run_round: failure_brief missing — the negative-constraint "
                "brief is constructed (graveyard + blackboard), not prompted")
        self.round_no += 1
        self.budget.rounds_used = self.round_no
        self._heartbeat()                          # LeaseLostError → suicide
        self._refill_dead_slots(failure_brief)
        for slot in sorted(self.slots.values(), key=lambda s: s.slot_id):
            if slot.status != "alive":
                continue
            self._advance_once(slot, failure_brief)
        # "forked" is a trigger-round observation (the ledger's event=fork
        # row is the durable record); the slot keeps advancing next round.
        for slot in self.slots.values():
            if slot.status == "forked":
                slot.status = "alive"
        alive = [s.as_snapshot() for s in sorted(self.slots.values(),
                                                 key=lambda s: s.slot_id)]
        best = max((s.best_score for s in self.slots.values()
                    if s.best_score is not None), default=None)
        summary = {"order_id": self.order_id, "round": self.round_no,
                   "slots": alive, "best_score": best,
                   "ledger_lines": self.ledger.line_count()}
        self._fence_round(summary)                 # raises LeaseLostError
        return summary

    # -------------------------------------------------------- settlement
    def settle(self, *, forced: str | None = None) -> dict[str, Any]:
        """The settlement endpoint (§1.6). Budget ceilings call this with
        ``forced=<which>`` — the loop stops, the verdict gate does NOT:
        every surviving candidate walks ``settle_gate`` (the same
        mechanical admission evaluation the verify gate uses) and only a
        passing verdict is recorded verified. No survivors = an honest
        negative settlement."""
        if forced:
            self.ledger.append(self.round_no, "-", "settlement_forced",
                               note=f"budget:{forced}")
            for slot in self.slots.values():
                if slot.status == "alive":
                    slot.status = "settled"
        verified, negative = [], 0
        for slot in sorted(self.slots.values(), key=lambda s: s.slot_id):
            if slot.status not in ("alive", "settled"):
                continue                       # killed lines are not survivors
            if slot.best_row is None or slot.best_score is None:
                continue
            verdict, reasons = self.settle_gate(slot.best_row)
            if verdict == "pass":
                verified.append({"slot": slot.slot_id,
                                 "family": slot.family,
                                 "lineage": slot.lineage,
                                 "oos_ic": slot.best_score})
                self.ledger.append(self.round_no, slot.slot_id, "settled",
                                   code_hash=self._code_hash(slot.code or ""),
                                   score=slot.best_score,
                                   note="verdict=pass;verified=true")
            else:
                negative += 1
                self.ledger.append(self.round_no, slot.slot_id, "settled",
                                   code_hash=self._code_hash(slot.code or ""),
                                   score=slot.best_score,
                                   note="verdict=" + (verdict or "inconclusive")
                                        + ";verified=false;reason="
                                        + (reasons[0] if reasons else "-"))
        if not verified and not any(r["event"] == "settled"
                                    for r in self.ledger.raw_rows()):
            self.ledger.append(self.round_no, "-", "settled",
                               note="negative:no surviving candidate")
        self.settlement = {"forced": forced, "verified": verified,
                           "negative": negative,
                           "rounds_used": self.round_no,
                           "llm_calls": self.budget.llm_calls}
        return self.settlement

    # --------------------------------------------------------------- run
    def run(self, *, brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """Round until a budget ceiling forces settlement. ``brief`` may
        be injected (tests); the default builds it fresh every round —
        the graveyard moves under the loop's feet and the next round's
        hypotheses must see it."""
        while True:
            stop = self.budget.exhausted()
            if stop:
                return self.settle(forced=stop)
            self.run_round(brief if brief is not None
                           else build_failure_brief(self.graveyard_path,
                                                    self.blackboard))

    # ------------------------------------------------------------ resume
    def resume_from_checkpoint(self) -> dict[str, Any] | None:
        """Rebuild slot state after a takeover (§1.7). The checkpoint is
        the fast path; the LEDGER is the factual source: when the ledger
        holds fewer lines than the checkpoint's cursor (a rolled-back
        worktree), state is rebuilt FROM THE LEDGER — the ledger can
        never under-report its way into fake progress. The takeover
        boundary is recorded as a ``lease_lost`` row (the NEW worker
        writes it; the dead predecessor wrote nothing — its token no
        longer authorizes any write)."""
        if self.store is None:
            return None
        cp = self.store.load_checkpoint(self.order_id)
        snap = json.loads(cp["snapshot_json"]) if cp else None
        # the LEDGER belongs to the ORDER (it lives in the leased
        # worktree, persisted by the checkpoint): a resuming worker
        # continues THAT ledger, not one in its own directory.
        if snap and snap.get("worktree"):
            self.worktree = Path(snap["worktree"])
            self.ledger = ResultsLedger(self.worktree / "results.tsv")
        ledger_lines = self.ledger.line_count()
        if snap and ledger_lines >= snap.get("ledger_lines", 0):
            for s in snap.get("slots", []):
                slot = self.slots.get(s["slot_id"])
                if slot is not None:
                    for k, v in s.items():
                        setattr(slot, k, v)
                    slot.code = None          # code is rebuilt by propose
            self.round_no = snap.get("round", 0)
            self._checkpoint_seq = cp["seq"]
        else:
            self._rebuild_from_ledger()
        # the takeover boundary is a ledger row on the NEXT round (the
        # new worker writes it; the dead predecessor wrote nothing) —
        # round_no itself stays "completed rounds", run_round advances it
        self.ledger.append(self.round_no + 1, "-", "lease_lost",
                           note=f"resume:predecessor lost lease;"
                                f"token={self.fencing_token}")
        return snap

    def _rebuild_from_ledger(self) -> None:
        """Ledger-first state rebuild (the honest slow path)."""
        max_round = 0
        for row in self.ledger.raw_rows():
            try:
                round_no = int(row["round"])
            except (TypeError, ValueError):
                continue                       # order-level row (slot '-')
            max_round = max(max_round, round_no)
            try:
                slot_id = int(row["slot"])
            except (TypeError, ValueError):
                continue                       # order-level row (slot '-')
            slot = self.slots.get(slot_id)
            if slot is None:
                continue
            if row["event"] == "hypothesis":
                slot.family = (_note_field(row["note"], "family")
                               or slot.family)
                try:
                    slot.lineage = int(_note_field(row["note"], "lineage")
                                       or slot.lineage)
                except ValueError:
                    pass
                slot.status = "alive"
            elif row["event"] == "kill":
                slot.status = "killed"
            elif row["event"] == "score" and row["score"] != "-":
                try:
                    v = float(row["score"])
                except ValueError:
                    continue
                if slot.best_score is None or v > slot.best_score:
                    slot.best_score = v
                    slot.stall_count = 0
                else:
                    slot.stall_count += 1
        self.round_no = max_round               # completed rounds per ledger


# --------------------------------------------------------- settlement gate
def default_settle_gate(row: dict[str, Any]) -> tuple[str | None, list[str]]:
    """The verify-gate's own verdict engine (qsa.admission is the single
    source of verdict truth that qsa.verify recomputes against): the
    Stage-2 pre-registered thresholds, evaluated mechanically. Fast-lane
    rows without every required metric settle honest-negative — a
    missing metric is NEVER a judgement call (FIB 14)."""
    derived = dict(row)
    derived["n_dates"] = row.get("n_months")
    train, oos = row.get("train_ic"), row.get("oos_ic")
    if (isinstance(train, (int, float)) and not isinstance(train, bool)
            and train > 0
            and isinstance(oos, (int, float)) and not isinstance(oos, bool)):
        derived["ic_decay_ratio"] = oos / train
    return admission.evaluate(admission.STAGE2_ADMISSION, derived)
