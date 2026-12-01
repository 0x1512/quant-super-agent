"""Worker runner — v0.3.0 Phase 3 (§1.2): one order, one lease, one run.

The THIN execution layer the CLI's ``qsa ask`` promises: acquire the
order's worker lease, resume from the checkpoint if a predecessor left
one, drive the Phase 2 :class:`~qsa.evoloop.EvolutionLoop` (verify-gate
settlement semantics untouched), settle the research order in the
hash-chained book, write the §4 HTML brief (deliver/<oid>/brief.html —
the default ``write_brief`` face since M4; injected faces replace it),
hand the result to the channels face, and release the lease. This
module OWNS no research logic of its own — generate/repair go through
the Phase 2 §2.4 tier table (STRONG for code generation and repair,
``provider.decision_llm`` for the JSON decision face), the loop, the
gate and the ledger are the existing modules.

RESEARCH-ONLY (red line 4): this runner explores FACTOR CANDIDATES in
the sandbox; there is no broker/exchange interface anywhere in this
file or its imports. "订单" is a research order, not a trade.

Lease discipline (Phase 1 fencing, unchanged): the worker IS the lease
holder. ``LeaseLostError`` from any heartbeat/fenced write kills the
runner — zero further writes of any kind (results.tsv included), and a
finished runner releases its lease with the fenced
``store.release_lease`` so a healthy workshop leaves no rows that only
expire later.

Daemon relationship (OQ-2 default): ``daemon._default_config`` is NOT
touched — a worker runs when explicitly invoked:

    qsa worker --order ORD-xxxx --root work       # this module's CLI face
    qsa ask "<一句话>" --now                       # foreground ask
    or a user daemon config that declares a worker service explicitly.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Any, Callable

from . import evoloop, provider, sandbox as sandbox_mod
from . import snapshot as snapshot_mod
from . import usage as usage_mod
from .evoloop import (EvolutionLoop, LeaseBusyError,  # noqa: F401 (re-export)
                      acquire_worker_lease, build_failure_brief,
                      default_settle_gate)
from .orders import OrderBook, OrderError
from .replication import group_monthly_returns
from .store import LeaseLostError, Store   # noqa: F401 (re-export convenience)

LEASE_TTL_S = 900.0        # a worker round is minutes; TTL covers a stall
WORKTREE_DIRNAME = "worktrees"


# ------------------------------------------------------------- data plane
def inputs_from_snapshot(snapshot_dir: "str | Path") -> dict[str, Any]:
    """The loop's inputs from a fingerprinted snapshot directory — the
    same loaders every other consumer uses (no private format)."""
    d = Path(snapshot_dir)
    closes = snapshot_mod.load_closes(d)
    dates = sorted({x for tk in closes for x in closes[tk]})
    return {"closes": closes, "dates": dates,
            "opens": snapshot_mod.load_opens(d),
            "volumes": snapshot_mod.load_volumes(d)}


# ------------------------------------------------- the model faces (§2.4)
def offline_generate(brief: dict[str, Any], family: str) -> str:
    """The offline template face: deterministic, zero network, sandbox-
    clean (the same shape the evoloop test fixtures pin)."""
    del brief, family                          # one template, fully offline
    return (
        "def factor(closes, tickers, dates, i):\n"
        "    out = {}\n"
        "    for tk in tickers:\n"
        "        row = closes.get(tk, {})\n"
        "        vals = []\n"
        "        for d in dates:\n"
        "            v = row.get(d)\n"
        "            if v is not None:\n"
        "                vals.append(v)\n"
        "        if len(vals) >= 2 and vals[-2]:\n"
        "            out[tk] = vals[-1] / vals[-2] - 1\n"
        "    return out\n")


def offline_repair(code: str, error_class: str, error_text: str,
                   brief: dict[str, Any]) -> str:
    """The offline repair face: the known-good template (bounded by the
    loop's repair budget; this face never invents a new strategy)."""
    del code, error_class, error_text, brief
    return offline_generate({}, "-")


def llm_generate_fn(worktree: "str | Path", *, worker_id: str = "-",
                    order_id: str = "-", clock: Callable | None = None
                    ) -> Callable:
    """The gateway generate face: STRONG tier per the §2.4 tier table
    (code generation is the deep-output face), wrapped in the spend
    ledger (usage.jsonl next to run.log, the Phase 2 face)."""
    engine = provider.get_llm(layer="strong")
    ledger = usage_mod.open_usage(engine, worktree, worker=worker_id,
                                  order_id=order_id, clock=clock)

    def generate(brief: dict[str, Any], family: str) -> str:
        system = ("You are the FactorAnalyst. Write ONE sandbox-safe "
                  "cross-sectional factor as a python function "
                  "factor(closes, tickers, dates, i) -> {ticker: value}. "
                  "Return ONLY code, no prose.")
        user = (f"family={family}; forbidden directions this round: "
                f"{brief.get('banned')}; parked cells: {brief.get('parked')}; "
                f"brief digest {brief.get('digest')}")
        return ledger.complete(system, user)

    return generate


def llm_repair_fn(worktree: "str | Path", *, worker_id: str = "-",
                  order_id: str = "-", clock: Callable | None = None
                  ) -> Callable:
    engine = provider.get_llm(layer="strong")
    ledger = usage_mod.open_usage(engine, worktree, worker=worker_id,
                                  order_id=order_id, clock=clock)

    def repair(code: str, error_class: str, error_text: str,
               brief: dict[str, Any]) -> str:
        system = ("You repair sandbox-refused factor code. Return ONLY "
                  "the full repaired python function, no prose.")
        user = (f"error_class={error_class}; error={error_text[:300]}; "
                f"code:\n{code}")
        return ledger.complete(system, user)

    return repair


# ---------------------------------------------------------- the settle gate
class _CodeBank:
    """code_fp -> code, filled by the generate/repair wrapper — the
    settle gate's mechanical memory of what the loop actually proposed
    (no log scraping; the loop's own ledger rows carry code_fp)."""

    def __init__(self) -> None:
        self._by_fp: dict[str, str] = {}

    def register(self, code: str) -> None:
        if code:
            self._by_fp[hashlib.sha256(code.encode()).hexdigest()[:8]] = code

    def get(self, fp: str | None) -> "str | None":
        return self._by_fp.get(fp or "")


def spread_settle_gate(inputs: dict[str, Any] | None,
                       bank: _CodeBank) -> Callable:
    """The worker's default settle gate. The THRESHOLDS are
    ``default_settle_gate``'s (STAGE2, untouched); the ONE metric the
    fast lane omits — ``top_minus_bottom`` — is supplied mechanically
    by re-running the candidate's own code through the sandbox and the
    standard :func:`replication.group_monthly_returns` convention
    (G5 − G1, the same spread factorzoo/matrix report). Supplying a
    required metric is not relaxing a gate: a candidate that cannot be
    re-run still settles inconclusive → honest negative."""

    def gate(row: dict[str, Any]) -> "tuple[str | None, list[str]]":
        enriched = dict(row)
        if enriched.get("top_minus_bottom") is None and inputs:
            code = bank.get(row.get("code_fp"))
            if code:
                try:
                    sig = sandbox_mod.run_factor(
                        code, inputs["closes"], sorted(inputs["closes"]),
                        inputs["dates"], volumes=inputs.get("volumes"),
                        opens=inputs.get("opens"))
                    groups = group_monthly_returns(
                        inputs["closes"], inputs["dates"], sig, n_groups=5)
                    g1, g5 = groups.get("G1"), groups.get("G5")
                    enriched["top_minus_bottom"] = (
                        (g5 - g1) if (g1 is not None and g5 is not None)
                        else None)
                except sandbox_mod.SandboxError:
                    pass                       # un-runnable: gate decides
        return default_settle_gate(enriched)

    return gate


# ---------------------------------------------------------------- the run
def run_order(root: "str | Path", order_id: str, *, store: Store | None = None,
              worker_id: str = "worker-1", max_rounds: int = 3,
              lease_ttl_s: float = LEASE_TTL_S, clock: Callable | None = None,
              inputs: dict[str, Any] | None = None,
              basis: list[dict[str, Any]] | None = None,
              snapshot_dir: "str | Path | None" = None,
              blackboard: Any = None,
              generate_fn: Callable | None = None,
              repair_fn: Callable | None = None,
              settle_gate: Callable | None = None,
              write_brief: Callable | None = None,
              notify: Callable | None = None,
              worktree: "str | Path | None" = None) -> dict[str, Any]:
    """Run one admitted research order to settlement. Returns a status
    dict; exit-code mapping is the CLI's business, not this module's.

    ``write_brief(root=..., order_id=..., results=..., worktree=...)``
    and ``notify(kind=..., order_id=..., payload=...)`` are the Phase 3
    seams (§4 brief / §3 order_done): injected by tests, defaulted by
    the later milestones — the settle path calls them in that order,
    BEFORE the lease release, so a notification can never outlive the
    worker that owned the result.
    """
    root = Path(root)
    own_store = store is None
    store = store or Store(root / "qsa.db", clock=clock)
    try:
        return _run_order(root, order_id, store=store, worker_id=worker_id,
                          max_rounds=max_rounds, lease_ttl_s=lease_ttl_s,
                          clock=clock, inputs=inputs, basis=basis,
                          snapshot_dir=snapshot_dir, blackboard=blackboard,
                          generate_fn=generate_fn, repair_fn=repair_fn,
                          settle_gate=settle_gate, write_brief=write_brief,
                          notify=notify, worktree=worktree)
    finally:
        if own_store:
            store.close()


def _run_order(root: Path, order_id: str, *, store: Store, worker_id: str,
               max_rounds: int, lease_ttl_s: float,
               clock: Callable | None, inputs: dict[str, Any] | None,
               basis: list[dict[str, Any]] | None,
               snapshot_dir: "str | Path | None", blackboard: Any,
               generate_fn: Callable | None, repair_fn: Callable | None,
               settle_gate: Callable | None, write_brief: Callable | None,
               notify: Callable | None,
               worktree: "str | Path | None") -> dict[str, Any]:
    book = OrderBook(root / "orders.jsonl")
    o = book.orders.get(order_id)
    if o is None:
        raise OrderError(f"unknown order {order_id}")
    if o["state"] == "settled":
        return {"status": "already_settled", "order_id": order_id}
    if o["state"] not in ("admitted", "running"):
        raise OrderError(
            f"{order_id}: state={o['state']} — a worker runs ADMITTED "
            f"orders (drafted needs admit; settled/refused are terminal)")
    if o["state"] == "admitted":
        book.start(order_id)          # frozen params re-checked by start()

    if notify is None:
        # §3.3 moment ① default: the settle path funnels into the
        # configured channels (缺省仅 LocalJSONL，绝不外发) through the
        # outbox's idempotent enqueue. An injected notify replaces it.
        from . import channels                    # lazy: no import cycle
        notify = channels.make_notifier(store, root, clock=clock)

    wt = Path(worktree) if worktree else root / WORKTREE_DIRNAME / order_id
    # -- lease (Phase 1 face): a live lease means a colleague is on it
    try:
        token = acquire_worker_lease(store, order_id, worker_id,
                                     ttl_s=lease_ttl_s, worktree=wt)
    except LeaseBusyError as exc:
        return {"status": "busy", "order_id": order_id, "reason": str(exc)}
    # thread bindings follow the lease holder (design §1.2: the worker
    # row updates the binding it inherited from ask)
    for sub in store.subscriptions_for_order(order_id):
        store.bind_thread(sub["thread_id"], order_id, worker_id)

    bank = _CodeBank()
    if generate_fn is None or repair_fn is None:
        gen0 = generate_fn or llm_generate_fn(
            wt, worker_id=worker_id, order_id=order_id, clock=clock)
        rep0 = repair_fn or llm_repair_fn(
            wt, worker_id=worker_id, order_id=order_id, clock=clock)
    else:
        gen0, rep0 = generate_fn, repair_fn

    def gen(brief: dict[str, Any], family: str) -> str:
        code = gen0(brief, family)
        bank.register(code)
        return code

    def rep(code: str, cls: str, text: str, brief: dict[str, Any]) -> str:
        fixed = rep0(code, cls, text, brief)
        bank.register(fixed)
        return fixed

    if inputs is None and snapshot_dir is not None:
        inputs = inputs_from_snapshot(snapshot_dir)
    loop = EvolutionLoop(
        wt, gen, rep, inputs=inputs, basis=basis, max_rounds=max_rounds,
        clock=clock, blackboard=blackboard,
        settle_gate=settle_gate or spread_settle_gate(inputs, bank),
        store=store, order_id=order_id, worker_id=worker_id,
        fencing_token=token, lease_ttl_s=lease_ttl_s)
    # resume only when a predecessor actually left a checkpoint — a
    # fresh order must not open with a phantom lease_lost row
    if store.load_checkpoint(order_id) is not None:
        loop.resume_from_checkpoint()

    status: dict[str, Any]
    try:
        settlement = loop.run()
        results = {"verdict": ("verified" if settlement["verified"]
                               else "honest-negative"),
                   "oos_ic": (max((v["oos_ic"] for v in settlement["verified"]),
                                  default=None)),
                   "n_verified": len(settlement["verified"]),
                   "n_negative": settlement["negative"],
                   "forced": settlement["forced"],
                   "rounds_used": settlement["rounds_used"],
                   "llm_calls": settlement["llm_calls"],
                   "worker_id": worker_id, "worktree": str(wt)}
        book.settle(order_id, results)
        b = loop.budget
        store.set_order_summary(order_id, {
            "order_id": order_id, "verdict": results["verdict"],
            "best_score": results["oos_ic"], "round": loop.round_no,
            "worktree": str(wt),
            "budget": {"max_rounds": b.max_rounds,
                       "rounds_used": b.rounds_used,
                       "wall_clock_s": b.wall_clock_s,
                       "elapsed_s": b.clock() - b.started_at,
                       "max_llm_calls": b.max_llm_calls,
                       "llm_calls": b.llm_calls}},
            worker_id=worker_id, fencing_token=token)
        brief_path = None
        if write_brief is None:
            # §4 default (F-e closed here): the brief face rides the
            # settle path — collect + render + deliver/<oid>/brief.html,
            # the FIFTH deliverable file the worker seam promises. An
            # injected write_brief (tests, custom faces) replaces it.
            from .researchreport import write_brief as _default_write_brief
            write_brief = _default_write_brief
        brief_path = write_brief(root=root, order_id=order_id,
                                 results=results, worktree=wt)
        if notify is not None:
            notify(kind="order_done", order_id=order_id,
                   payload={"verdict": results["verdict"],
                            "oos_ic": results["oos_ic"],
                            "n_verified": results["n_verified"],
                            "brief": brief_path})
        try:
            store.release_lease(order_id, worker_id, fencing_token=token)
        except LeaseLostError:
            pass                       # already lost: nothing to release
        status = {"status": "settled", "order_id": order_id,
                  "settlement": settlement, "results": results,
                  "brief": brief_path, "fencing_token": token}
    except LeaseLostError:
        # suicide protocol: zero further writes of any kind (results.tsv
        # included) — the successor owns this order now
        status = {"status": "lease_lost", "order_id": order_id,
                  "fencing_token": token}
    return status


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="qsa worker",
        description="thin per-order worker runner (research-only)")
    ap.add_argument("--order", required=True)
    ap.add_argument("--root", default="work")
    ap.add_argument("--worker-id", default="worker-1")
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--snapshot", default=None,
                    help="snapshot dir for the data plane (default: none)")
    a = ap.parse_args(argv)
    res = run_order(a.root, a.order, worker_id=a.worker_id,
                    max_rounds=a.max_rounds, snapshot_dir=a.snapshot)
    print(f"[worker] {a.order}: {res['status']}"
          + (f" verdict={res['results']['verdict']}"
             if res.get("results") else ""))
    if res["status"] == "busy":
        print(f"[worker] {res.get('reason', '')}", file=sys.stderr)
        return 3
    return 0 if res["status"] in ("settled", "already_settled") else 1


if __name__ == "__main__":
    raise SystemExit(main())
