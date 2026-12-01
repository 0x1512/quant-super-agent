"""Router — v0.3.0 Phase 1: the THIN decision plane (dimension 3).

Two eras live in this file:

* ``route`` (legacy, SUPERAGENT_PLAN #6) — spawn one detached task per
  spec, each in its own work dir; concurrent runs are byte-identical to
  sequential ones because every run is a pure function of (goal, data).
  Kept intact: existing tests and the JSONL order-book path are frozen
  (Phase 1 adds a parallel plane, no migration).

* ``Router`` (new) — the v0.3.0 physical-isolation decision object.
  The G-1 pilot lesson (PILOT-ISSUES #1: a model re-queued work against
  an explicit operator instruction, because its tool surface had no
  permission layering) is translated into CONSTRUCTION, not discipline:

  1. ``RouterToolbox`` registers ONLY four read/dispatch capabilities —
     store read-only queries, blackboard recall, thread-subscription
     lookup, dispatch submit. No backtest, no sandbox, no forge, no
     code-write tool is registered OR reachable as an attribute.
  2. ``Router.decide`` may only call the toolbox; it holds no store
     write function and no execution surface (asserted by tests via
     name-set intersection, getattr, and dir() export-surface checks).
  3. Thread-subscription DIRECT: a message whose thread_id is bound in
     ``thread_subscriptions`` goes straight to the holding worker — the
     router's decide() is NOT CALLED (``decide_count`` stays 0).
     Only unbound threads reach the decision plane.

  The router still never admits, settles or decides a fork (不拍板零
 执行 unchanged): "decide" here means picking a dispatch, not picking
  a research direction.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from . import tasks as T

ROOT = Path(__file__).resolve().parents[1]

# The forbidden capability list (dimension 3 acceptance): the router's
# toolbox must not register NOR expose any of these names — the physical
# zero-execution guarantee that tests pin by three independent checks.
FORBIDDEN_TOOLS = (
    "backtest", "run_backtest", "sandbox", "run_sandbox",
    "forge", "factorforge", "write_code", "write_file",
    "save_checkpoint", "set_order_summary", "acquire_lease",
    "heartbeat", "bind_thread", "enqueue_outbox", "record_trigger",
    "execute", "exec", "eval",
)

# The ONLY capabilities the toolbox may register (the whitelist).
ROUTER_TOOL_WHITELIST = (
    "store_query",        # read-only store queries (orders/leases/triggers)
    "blackboard_recall",  # cross-session memory recall (read)
    "subscription_lookup",# thread_subscriptions lookup (read)
    "dispatch_submit",    # submit/forward an order to a worker (the one write)
)


class RouterToolbox:
    """The router's ENTIRE capability surface, whitelist-constructed.

    ``register`` refuses any name outside ROUTER_TOOL_WHITELIST, so a
    forbidden tool cannot sneak in by a typo, a rename or a future
    patch — the construction itself is the permission system.
    """

    def __init__(self) -> None:
        self._tools: dict[str, Callable] = {}

    def register(self, name: str, fn: Callable) -> None:
        if name not in ROUTER_TOOL_WHITELIST:
            raise PermissionError(
                f"router toolbox refuses {name!r}: not on the whitelist "
                f"{ROUTER_TOOL_WHITELIST} — the router is a read+dispatch "
                f"plane by construction")
        self._tools[name] = fn

    def get(self, name: str) -> Callable | None:
        return self._tools.get(name)

    def names(self) -> set[str]:
        return set(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools


class _StoreReadOnly:
    """A read-only VIEW of the store handed to the router.

    Only query methods are exposed; every write method (leases, orders,
    outbox, triggers, checkpoints) is absent from this object's surface,
    so even a confused router cannot reach one through its toolbox.
    """

    def __init__(self, store) -> None:
        self._store = store

    def order(self, order_id: str):
        return self._store.get_order(order_id)

    def pending_triggers(self, thread_id: str | None = None):
        return self._store.pending_triggers(thread_id)

    def current_lease(self, order_id: str):
        return self._store.current_lease(order_id)


class Router:
    """The thin decision plane: read context, pick a dispatch, no hands.

    ``decide_count`` counts decision-plane invocations. The thread-direct
    path (a bound subscription) bypasses ``decide`` entirely, so its
    assertion is exact: direct delivery MUST leave decide_count at its
    prior value (0 in the acceptance test).
    """

    def __init__(self, store=None, *, toolbox: RouterToolbox | None = None,
                 blackboard_recall: Callable | None = None,
                 dispatch: Callable | None = None) -> None:
        self.decide_count = 0
        self.dispatched: list[dict] = []
        self.toolbox = toolbox or RouterToolbox()
        if store is not None:
            self.toolbox.register("store_query", _StoreReadOnly(store))
        if blackboard_recall is not None:
            self.toolbox.register("blackboard_recall", blackboard_recall)
        if dispatch is not None:
            self.toolbox.register("dispatch_submit", dispatch)

    # ------------------------------------------------------------ surface
    def subscription_lookup(self, thread_id: str, store=None) -> dict | None:
        """Thread-bound? (read-only; the DIRECT path checks this first)."""
        if store is not None:
            sub = store.lookup_subscription(thread_id)
            if sub is not None:
                return sub
        fn = self.toolbox.get("subscription_lookup")
        return fn(thread_id) if fn else None

    def deliver(self, message: dict, *, store=None) -> dict:
        """The ONE entry point for inbound messages.

        * thread bound in thread_subscriptions -> DIRECT to the holder;
          decide() is never called (decide_count unchanged).
        * unbound -> the decision plane (decide_count += 1) picks a
          dispatch from the toolbox's whitelisted capabilities.
        """
        thread_id = str(message.get("thread_id", ""))
        sub = self.subscription_lookup(thread_id, store=store)
        if sub is not None:
            return self._direct(message, sub)
        return self.decide(message)

    def _direct(self, message: dict, sub: dict) -> dict:
        """Straight to the holding worker. NO decision, NO toolbox call
        beyond the subscription lookup already done."""
        card = {"via": "thread_direct", "worker_id": sub["worker_id"],
                "order_id": sub["order_id"], "message": message}
        fn = self.toolbox.get("dispatch_submit")
        if fn is not None:
            fn(card)
        self.dispatched.append(card)
        return card

    def decide(self, message: dict) -> dict:
        """The decision plane: read-only context in, ONE dispatch out.
        This is the ONLY method that counts toward decide_count."""
        self.decide_count += 1
        fn = self.toolbox.get("dispatch_submit")
        card: dict[str, Any] = {"via": "router_decide",
                                "message": message}
        if fn is not None:
            fn(card)
        self.dispatched.append(card)
        return card


def _argv_for(spec: dict) -> list[str]:
    import sys
    argv = [sys.executable, str(ROOT / "examples" / "run_offense.py"),
            "--work", str(spec["work"])]
    if spec.get("full"):
        argv.append("--full")
    if spec.get("resume"):
        argv.append("--resume")
    if spec.get("goal"):
        argv += ["--goal", spec["goal"]]
    argv += spec.get("extra_args", [])
    return argv


def route(specs: list[dict], root: str | None = None,
          wait: bool = True) -> list[dict]:
    """Spawn one task per spec (each in its own work dir); optionally
    wait for all to reach a terminal state. Returns the task cards."""
    if not specs:
        return []
    cards = [T.start(_argv_for(s), root=root) for s in specs]
    if not wait:
        return cards
    out = []
    for c in cards:
        card, _ = T.wait(c["id"], timeout=0, root=root)
        out.append(card)
    return out


def main(argv: list[str] | None = None) -> int:            # pragma: no cover
    import sys
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2 or args[0] != "--specs":
        print('usage: python -m qsa.router --specs specs.json '
              '[--root work]')
        return 2
    specs = json.loads(Path(args[1]).read_text("utf-8"))
    root = None
    if "--root" in args:
        root = args[args.index("--root") + 1]
    cards = route(specs, root=root)
    for c in cards:
        print(f"{c['id']}  {c['state']:<10} exit={c.get('exit_code')}")
    return 0 if all(c.get("state") == "settled" for c in cards) else 1


if __name__ == "__main__":
    raise SystemExit(main())
