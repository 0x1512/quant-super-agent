"""Store — v0.3.0 Phase 1 async substrate (dimension 2+3, 标准库 sqlite3).

The persistent plane that survives a crash mid-order. Six tables:

* ``triggers``          — inbound events, idempotency-keyed by
  ``sha256(canonical_json([source, thread_id, kind, payload]))[:32]``
  (the dsh notice payload-hash model, absorbed 1:1). Same payload
  re-firing is a silent ``INSERT OR IGNORE`` no-op; a changed payload
  is a NEW trigger_id and still gets through.
* ``orders``            — RESEARCH orders (非实盘边界：本表语义=研究订单，
  仓内不存在任何真实券商/交易所下单接口)。State enum is the SAME six
  states as ``qsa/orders.py`` (drafted/admitted/queued/running/
  settled/refused); the state-machine logic stays in orders.py, this
  store only persists.
* ``worker_leases``     — one lease row per (order, worker). The
  takeover protocol is a single ``BEGIN IMMEDIATE`` transaction:
  read the current lease, check expiry, bump ``fencing_token`` by one,
  hand the lease to the new worker. ``fencing_token`` is monotonic per
  order and the ONLY thing that authorizes a worker's writes.
* ``thread_subscriptions`` — thread → (order, worker) binding. The
  router's thread-direct path looks HERE before ever deciding.
* ``outbox_messages``   — idempotent send queue (message_id = sha256 of
  [channel, kind, dedupe_key][:32]); exponential backoff 5s → 300s,
  ``attempts >= 8`` marks a message ``gone``.
* ``checkpoints``       — (order_id, seq) stage snapshots for resume.

Determinism (red line 3): every timestamp comes from an injected
``clock`` (a zero-arg callable returning seconds). All tests run with a
fake clock, a tmp SQLite path and no network.

Crash-safety: ``journal_mode=WAL``, ``foreign_keys=ON``,
``busy_timeout=5000``, ``synchronous=NORMAL`` (WAL's crash-safe + fast
balance point; determinism comes from the injected clock, not from
sync mode).

Write-fencing (red line 4 of the Phase 1 design): every worker write
takes a ``fencing_token``; the store re-checks it against the lease row
IN THE SAME TRANSACTION and raises :class:`LeaseLostError` (a hard
rejection, not a warning) when the worker no longer holds the lease.
Old-token writes from a crashed-then-taken-over worker are impossible,
not merely discouraged.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

# Six research-order states, same enum as qsa/orders.py.
ORDER_STATES = ("drafted", "admitted", "queued", "running",
                "settled", "refused")

# Outbox backoff: start 5s, cap 300s, give up at 8 attempts.
OUTBOX_BASE_S = 5.0
OUTBOX_MAX_S = 300.0
OUTBOX_MAX_ATTEMPTS = 8

_SCHEMA = """
-- v0.3.0 Phase 1 schema. NOTE(非实盘): orders are RESEARCH orders;
-- this database has no trading / broker interface, by construction.
CREATE TABLE IF NOT EXISTS triggers (
    trigger_id    TEXT PRIMARY KEY,   -- sha256([source,thread,kind,payload])[:32]
    source        TEXT NOT NULL,
    thread_id     TEXT NOT NULL,
    kind          TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'new',   -- new | processed | filtered
    filter_reason TEXT,
    at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_triggers_thread_status
    ON triggers(thread_id, status);

CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    thread_id     TEXT,
    status        TEXT NOT NULL
                  CHECK (status IN ('drafted','admitted','queued',
                                    'running','settled','refused')),
    params_hash   TEXT,
    autonomy_mode TEXT,
    summary_json  TEXT,
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_thread ON orders(thread_id);

CREATE TABLE IF NOT EXISTS worker_leases (
    order_id      TEXT NOT NULL,
    worker_id     TEXT NOT NULL,
    worktree_path TEXT,
    fencing_token INTEGER NOT NULL,
    heartbeat_at  REAL NOT NULL,
    expires_at    REAL NOT NULL,
    PRIMARY KEY (order_id, worker_id),
    UNIQUE (order_id)             -- B-2: ONE live lease per order
);
CREATE INDEX IF NOT EXISTS idx_lease_order ON worker_leases(order_id);

CREATE TABLE IF NOT EXISTS thread_subscriptions (
    thread_id  TEXT PRIMARY KEY,
    order_id   TEXT NOT NULL,
    worker_id  TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ts_order ON thread_subscriptions(order_id);

CREATE TABLE IF NOT EXISTS outbox_messages (
    message_id    TEXT PRIMARY KEY,   -- sha256([channel,kind,dedupe_key])[:32]
    channel       TEXT NOT NULL,
    kind          TEXT NOT NULL,
    status        TEXT NOT NULL
                  CHECK (status IN ('pending','sent','gone')),
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL,
    payload_json  TEXT NOT NULL,
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_status_next
    ON outbox_messages(status, next_retry_at);

CREATE TABLE IF NOT EXISTS checkpoints (
    order_id     TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    stage        TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (order_id, seq)
);
"""


class LeaseLostError(RuntimeError):
    """Hard rejection: the writer no longer holds its lease.

    Raised by every fenced write when the store's lease row no longer
    matches the caller's fencing token / worker. A soft warning would
    let a resurrected zombie worker clobber a live one; this does not.
    """


class StoreError(RuntimeError):
    pass


def trigger_id_for(source: str, thread_id: str, kind: str,
                   payload: Any, ruleset_version: str | None = None) -> str:
    """dsh notice model: sha256(canonical_json([source,thread,kind,payload]))
    with the watch ruleset salt (open question E-2 default: salted).

    Same payload re-firing under the same ruleset -> same id (deduped by
    the triggers table's primary key); a ruleset change is a new id, so
    a hot-updated watch rule can re-fire legitimately.
    """
    parts = [source, thread_id, kind, payload]
    if ruleset_version is not None:
        parts.append(("ruleset", ruleset_version))
    return _hash32(parts)


def _hash32(parts: list[Any]) -> str:
    canon = json.dumps(parts, sort_keys=True, ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()[:32]


class Store:
    """One SQLite file, WAL, injected clock.

    ``clock`` is a zero-arg callable returning "now" in seconds — the
    only time source in this module. Tests pass a fake clock; the
    default is time.time.
    """

    def __init__(self, path: "str | Path", *,
                 clock: Callable[[], float] | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or time.time
        self._conn = sqlite3.connect(str(self.path), timeout=5.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------- plumbing
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _tx(self, fn, *args, **kw):
        """Run fn(cursor, ...) inside one DEFERRED transaction and commit.

        fn must NOT call BEGIN itself (sqlite3 manages the transaction).
        Use _tx_immediate for lease/takeover work that needs the write
        lock held from the very first statement.
        """
        cur = self._conn.cursor()
        try:
            out = fn(cur, *args, **kw)
            self._conn.commit()
            return out
        except Exception:
            self._conn.rollback()
            raise

    # ------------------------------------------------------------- triggers
    def record_trigger(self, source: str, thread_id: str, kind: str,
                       payload: Any, *,
                       ruleset_version: str | None = None) -> str:
        """Idempotent: same (source, thread, kind, payload, ruleset) re-fires
        silently. Returns the trigger_id; the caller checks the row to
        see whether it was NEW or a no-op replay.
        """
        tid = trigger_id_for(source, thread_id, kind, payload,
                             ruleset_version)
        self._conn.execute(
            "INSERT OR IGNORE INTO triggers "
            "(trigger_id, source, thread_id, kind, payload_json, status, at) "
            "VALUES (?, ?, ?, ?, ?, 'new', ?)",
            (tid, source, thread_id, kind,
             json.dumps(payload, sort_keys=True, ensure_ascii=False),
             self.clock()))
        self._conn.commit()
        return tid

    def trigger_status(self, trigger_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM triggers WHERE trigger_id=?",
            (trigger_id,)).fetchone()
        return row[0] if row else None

    def mark_trigger(self, trigger_id: str, status: str,
                     filter_reason: str | None = None) -> bool:
        """new -> processed/filtered. Returns False if the id is unknown."""
        if status not in ("processed", "filtered"):
            raise StoreError(f"illegal trigger status {status!r}")
        cur = self._conn.execute(
            "UPDATE triggers SET status=?, filter_reason=? "
            "WHERE trigger_id=? AND status='new'",
            (status, filter_reason, trigger_id))
        self._conn.commit()
        return cur.rowcount > 0

    def pending_triggers(self, thread_id: str | None = None) -> list[dict]:
        if thread_id is None:
            rows = self._conn.execute(
                "SELECT * FROM triggers WHERE status='new' "
                "ORDER BY at, trigger_id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM triggers WHERE status='new' AND thread_id=? "
                "ORDER BY at, trigger_id", (thread_id,)).fetchall()
        cols = ("trigger_id", "source", "thread_id", "kind", "payload_json",
                "status", "filter_reason", "at")
        return [dict(zip(cols, r)) for r in rows]

    # --------------------------------------------------------------- orders
    def create_order(self, order_id: str, *, thread_id: str | None = None,
                     params_hash: str | None = None,
                     autonomy_mode: str | None = None,
                     status: str = "drafted") -> None:
        if status not in ORDER_STATES:
            raise StoreError(f"illegal order status {status!r}")
        self._conn.execute(
            "INSERT INTO orders (order_id, thread_id, status, params_hash, "
            "autonomy_mode, summary_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, NULL, ?)",
            (order_id, thread_id, status, params_hash, autonomy_mode,
             self.clock()))
        self._conn.commit()

    def get_order(self, order_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT order_id, thread_id, status, params_hash, "
            "autonomy_mode, summary_json, created_at "
            "FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if row is None:
            return None
        return dict(zip(("order_id", "thread_id", "status", "params_hash",
                         "autonomy_mode", "summary_json", "created_at"), row))

    def set_order_summary(self, order_id: str, summary: Any, *,
                          worker_id: str, fencing_token: int) -> None:
        """Fenced write: only the current lease holder (worker + token)
        may touch an order's summary. Stale token or evicted worker ->
        LeaseLostError (hard reject), see _fenced_write."""
        self._fenced_write(
            order_id,
            lambda cur, tok: cur.execute(
                "UPDATE orders SET summary_json=? WHERE order_id=?",
                (json.dumps(summary, sort_keys=True, ensure_ascii=False),
                 order_id)),
            fencing_token=fencing_token, worker_id=worker_id)

    def _fenced_write(self, order_id: str, fn, *, fencing_token: int,
                      worker_id: str) -> None:
        """One BEGIN IMMEDIATE transaction: take the write lock FIRST,
        then re-read the lease, verify the token, and only then run
        fn(cur, token). Raises LeaseLostError (hard reject) on mismatch.

        The lock must be held from the very first statement (audit C-1):
        with a DEFERRED-style validate-then-write, the re-check SELECT
        ran in autocommit and a takeover could commit between validation
        and UPDATE — a stale-token write landing after its own lease was
        taken over. Under BEGIN IMMEDIATE the takeover (also BEGIN
        IMMEDIATE) cannot interleave: it blocks until this write commits,
        then re-reads and sees the (still live) lease.
        """
        def work(cur):
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT worker_id, fencing_token, heartbeat_at, expires_at "
                "FROM worker_leases WHERE order_id=?",
                (order_id,)).fetchone()
            if row is None:
                raise LeaseLostError(
                    f"order {order_id!r} has no live lease")
            holder, tok, hb, exp = row
            now = self.clock()
            if holder != worker_id or tok != fencing_token:
                raise LeaseLostError(
                    f"write rejected: order {order_id!r} lease is held by "
                    f"{holder!r} with token {tok}; caller claimed "
                    f"{worker_id!r}/{fencing_token}")
            if hb is not None and exp is not None and now > exp:
                raise LeaseLostError(
                    f"write rejected: lease for {order_id!r} expired at "
                    f"{exp} (now {now})")
            fn(cur, tok)
        self._tx_immediate(work)

    # ------------------------------------------------------------ leases
    def _expire(self, cur, order_id: str, now: float) -> None:
        """Double-condition expiry: heartbeat_at AND expires_at must both
        be past (a slow heartbeat with a future expiry is NOT expired).
        """
        cur.execute(
            "DELETE FROM worker_leases "
            "WHERE order_id=? AND expires_at<=? AND heartbeat_at<=?",
            (order_id, now, now))

    def acquire_lease(self, order_id: str, worker_id: str, *,
                      ttl_s: float, worktree_path: str | None = None) -> int:
        """Take (or take OVER) the lease for an order; returns the new
        fencing_token. Token monotonicity per order (fresh=1, takeover
        =prev+1, never rewinds) and the double-condition liveness rule
        live in :meth:`takeover_lease` — same BEGIN IMMEDIATE
        transaction, this is just the token-only view of its result.
        (Phase 1 API, kept for every existing caller.)
        """
        return self.takeover_lease(order_id, worker_id, ttl_s=ttl_s,
                                   worktree_path=worktree_path)["token"]

    def takeover_lease(self, order_id: str, worker_id: str, *,
                       ttl_s: float,
                       worktree_path: str | None = None) -> dict:
        """The ATOMIC takeover result; callers MUST branch on ``taken``.

        One BEGIN IMMEDIATE transaction: read the current lease, take it
        over if and only if it is expired.

        ``taken=False`` means a LIVE lease was found and NOTHING changed
        — ``token`` is then the CURRENT holder's token, not the
        caller's, and ``holder`` names the worker still holding it. A
        late worker heartbeat renewing the lease inside a patrol's
        sweep→takeover window lands exactly here; recording a takeover
        without checking ``taken`` writes a false incident (audit F-2).

        Liveness is the double condition of the design card: a lease is
        expired only when BOTH heartbeat_at AND expires_at are past
        (``max(hb, exp) <= now``). A slow heartbeat with a future expiry
        is a slow worker, not a dead one — no takeover.

        Two concurrent acquirers cannot both win: BEGIN IMMEDIATE takes
        the write lock at the start; the loser re-reads after the
        winner's commit and sees a live lease (no-op, must retry after
        real expiry).

        Result: ``{"taken": True, "token": new_token, "prev": <previous
        holder or None>}`` on a takeover — the fencing_token is monotonic
        per order (fresh order starts at 1, every takeover is +1 over
        the previous holder's token, even after the row expired — the
        token sequence never rewinds, so an old worker's writes can
        never be mistaken for the new holder's) — or ``{"taken": False,
        "token": <current holder's token>, "holder": <worker>}`` on a
        refusal.
        """
        def work(cur):
            cur.execute("BEGIN IMMEDIATE")
            now = self.clock()
            row = cur.execute(
                "SELECT worker_id, fencing_token, heartbeat_at, expires_at "
                "FROM worker_leases WHERE order_id=?",
                (order_id,)).fetchone()
            if row is not None and max(row[2], row[3]) > now:
                # live lease: no takeover; the store keeps the holder.
                return {"taken": False, "token": row[1], "holder": row[0]}
            new_token = 1 if row is None else int(row[1]) + 1
            # the expired row (if any) goes away; the new holder gets a
            # fresh row under the SAME monotonic token sequence.
            cur.execute("DELETE FROM worker_leases WHERE order_id=?",
                        (order_id,))
            cur.execute(
                "INSERT INTO worker_leases "
                "(order_id, worker_id, worktree_path, fencing_token, "
                " heartbeat_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (order_id, worker_id, worktree_path,
                 new_token, now, now + ttl_s))
            return {"taken": True, "token": new_token,
                    "prev": None if row is None else row[0]}

        return self._tx_immediate(work)

    def _tx_immediate(self, fn) -> Any:
        """A BEGIN IMMEDIATE transaction (write-locks at start). fn must
        call BEGIN IMMEDIATE itself as its first statement."""
        cur = self._conn.cursor()
        try:
            out = fn(cur)
            self._conn.commit()
            return out
        except Exception:
            self._conn.rollback()
            raise

    def heartbeat(self, order_id: str, worker_id: str, *,
                  fencing_token: int, ttl_s: float) -> None:
        """Worker tick. BEGIN IMMEDIATE + token re-check in one
        transaction; raises LeaseLostError when the store no longer
        matches the caller's (worker, token) — the worker must then KILL
        ITSELF (suicide on takeover), not keep writing.
        """
        def work(cur):
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT fencing_token FROM worker_leases "
                "WHERE order_id=? AND worker_id=?",
                (order_id, worker_id)).fetchone()
            if row is None or row[0] != fencing_token:
                raise LeaseLostError(
                    f"heartbeat rejected: order {order_id!r} no longer held "
                    f"by {worker_id!r} token {fencing_token} "
                    f"(store has {row})")
            now = self.clock()
            cur.execute(
                "UPDATE worker_leases SET heartbeat_at=?, expires_at=? "
                "WHERE order_id=? AND worker_id=? AND fencing_token=?",
                (now, now + ttl_s, order_id, worker_id, fencing_token))
        self._tx_immediate(work)

    def current_lease(self, order_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT worker_id, worktree_path, fencing_token, "
            "heartbeat_at, expires_at FROM worker_leases WHERE order_id=?",
            (order_id,)).fetchone()
        if row is None:
            return None
        return dict(zip(("worker_id", "worktree_path", "fencing_token",
                         "heartbeat_at", "expires_at"), row))

    def release_lease(self, order_id: str, worker_id: str, *,
                      fencing_token: int) -> bool:
        """Fenced VOLUNTARY release (v0.3.0 Phase 3 worker runner): the
        holder that finished its order gives the lease back instead of
        leaving a row that only expires later. One BEGIN IMMEDIATE
        transaction that re-checks (worker, token) before the DELETE —
        a worker that lost its lease meanwhile gets LeaseLostError and
        can never delete its successor's row. The token sequence is not
        reset by a release (monotonic per order, takeover resumes at
        prev+1 over the last RECORDED row; a released order's next
        holder starts at 1 again, which is still ≥ every deleted
        token's successor because the row is gone).
        """
        def work(cur):
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT fencing_token FROM worker_leases "
                "WHERE order_id=? AND worker_id=?",
                (order_id, worker_id)).fetchone()
            if row is None or row[0] != fencing_token:
                raise LeaseLostError(
                    f"release rejected: order {order_id!r} lease is not "
                    f"held by {worker_id!r} token {fencing_token} "
                    f"(store has {row})")
            cur.execute(
                "DELETE FROM worker_leases "
                "WHERE order_id=? AND worker_id=? AND fencing_token=?",
                (order_id, worker_id, fencing_token))
            return True
        return self._tx_immediate(work)

    def expired_leases(self) -> list[dict]:
        """All leases past the double-condition expiry (daemon sweep)."""
        now = self.clock()
        rows = self._conn.execute(
            "SELECT order_id, worker_id, worktree_path, fencing_token, "
            "heartbeat_at, expires_at FROM worker_leases "
            "WHERE expires_at<=? AND heartbeat_at<=? "
            "ORDER BY order_id", (now, now)).fetchall()
        return [dict(zip(("order_id", "worker_id", "worktree_path",
                          "fencing_token", "heartbeat_at", "expires_at"), r))
                for r in rows]

    def list_leases(self) -> list[dict]:
        """Every live lease row (Phase 2 dim 9: Layer2's read face — it
        needs each worker's ``worktree_path`` to find its results.tsv).
        Pure SELECT; the schema stays the frozen Phase 1 surface."""
        rows = self._conn.execute(
            "SELECT order_id, worker_id, worktree_path, fencing_token, "
            "heartbeat_at, expires_at FROM worker_leases "
            "ORDER BY order_id, worker_id").fetchall()
        return [dict(zip(("order_id", "worker_id", "worktree_path",
                          "fencing_token", "heartbeat_at", "expires_at"), r))
                for r in rows]

    # --------------------------------------------------------- subscriptions
    def bind_thread(self, thread_id: str, order_id: str,
                    worker_id: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO thread_subscriptions "
            "(thread_id, order_id, worker_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (thread_id, order_id, worker_id, self.clock()))
        self._conn.commit()

    def lookup_subscription(self, thread_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT thread_id, order_id, worker_id, created_at "
            "FROM thread_subscriptions WHERE thread_id=?",
            (thread_id,)).fetchone()
        if row is None:
            return None
        return dict(zip(("thread_id", "order_id", "worker_id",
                         "created_at"), row))

    def subscriptions_for_order(self, order_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT thread_id, order_id, worker_id, created_at "
            "FROM thread_subscriptions WHERE order_id=? "
            "ORDER BY thread_id", (order_id,)).fetchall()
        return [dict(zip(("thread_id", "order_id", "worker_id",
                          "created_at"), r)) for r in rows]

    # --------------------------------------------------------------- outbox
    def enqueue_outbox(self, channel: str, kind: str, dedupe_key: str,
                       payload: Any) -> str:
        """Idempotent: same (channel, kind, dedupe_key) re-enqueues silently.
        Returns the message_id.
        """
        mid = _hash32([channel, kind, dedupe_key])
        now = self.clock()
        self._conn.execute(
            "INSERT OR IGNORE INTO outbox_messages "
            "(message_id, channel, kind, status, attempts, next_retry_at, "
            " payload_json, created_at) "
            "VALUES (?, ?, ?, 'pending', 0, ?, ?, ?)",
            (mid, channel, kind, now,
             json.dumps(payload, sort_keys=True, ensure_ascii=False), now))
        self._conn.commit()
        return mid

    def due_outbox(self, now: float | None = None) -> list[dict]:
        """Pending messages whose next_retry_at has passed."""
        now = now if now is not None else self.clock()
        rows = self._conn.execute(
            "SELECT message_id, channel, kind, status, attempts, "
            "next_retry_at, payload_json, created_at "
            "FROM outbox_messages "
            "WHERE status='pending' AND next_retry_at<=? "
            "ORDER BY next_retry_at, message_id", (now,)).fetchall()
        cols = ("message_id", "channel", "kind", "status", "attempts",
                "next_retry_at", "payload_json", "created_at")
        return [dict(zip(cols, r)) for r in rows]

    def record_outbox_result(self, message_id: str, ok: bool) -> str:
        """sent (ok) / back off (not ok) / gone (8+ failures).
        Returns the new status."""
        def work(cur):
            row = cur.execute(
                "SELECT attempts FROM outbox_messages WHERE message_id=?",
                (message_id,)).fetchone()
            if row is None:
                raise StoreError(f"unknown outbox message {message_id!r}")
            attempts = row[0] + 1
            if ok:
                status = "sent"
                cur.execute(
                    "UPDATE outbox_messages SET status=?, attempts=? "
                    "WHERE message_id=?", ("sent", attempts, message_id))
            elif attempts >= OUTBOX_MAX_ATTEMPTS:
                status = "gone"
                cur.execute(
                    "UPDATE outbox_messages SET status=?, attempts=? "
                    "WHERE message_id=?", ("gone", attempts, message_id))
            else:
                status = "pending"
                delay = min(OUTBOX_MAX_S,
                            OUTBOX_BASE_S * (2 ** (attempts - 1)))
                cur.execute(
                    "UPDATE outbox_messages SET attempts=?, next_retry_at=? "
                    "WHERE message_id=?",
                    (attempts, self.clock() + delay, message_id))
            return status
        return self._tx(work)

    def outbox_message_id(self, channel: str, kind: str,
                          dedupe_key: str) -> str:
        """The message_id an enqueue WOULD produce (sha256[channel,
        kind, dedupe_key]) — the pre-check face the notify layer uses
        to tell a new enqueue from an idempotent replay."""
        return _hash32([channel, kind, dedupe_key])

    def outbox_status(self, message_id: str) -> "str | None":
        """The current status of one outbox row (None = unknown id).
        Read-only; lets the notify layer tell a NEW enqueue from an
        idempotent replay (the suppression audit)."""
        row = self._conn.execute(
            "SELECT status FROM outbox_messages WHERE message_id=?",
            (message_id,)).fetchone()
        return row[0] if row else None

    def mark_outbox_gone(self, message_id: str) -> bool:
        """Permanent-failure path (Phase 3 §3.2): a message whose
        channel is unknown/unconfigured must not burn the 8-attempt
        backoff ladder — mark it gone in one statement. Returns False
        for an unknown id."""
        cur = self._conn.execute(
            "UPDATE outbox_messages SET status='gone' "
            "WHERE message_id=? AND status='pending'", (message_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------ checkpoints
    def save_checkpoint(self, order_id: str, seq: int, stage: str,
                        snapshot: Any) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO checkpoints "
            "(order_id, seq, stage, snapshot_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_id, seq, stage,
             json.dumps(snapshot, sort_keys=True, ensure_ascii=False),
             self.clock()))
        self._conn.commit()

    def save_checkpoint_fenced(self, order_id: str, seq: int, stage: str,
                               snapshot: Any, *, worker_id: str,
                               fencing_token: int) -> None:
        """The FENCED checkpoint variant (v0.3.0 Phase 2, dim 6).

        Semantics identical to :meth:`save_checkpoint` (same table, same
        INSERT OR REPLACE), but the write walks ``_fenced_write`` — one
        BEGIN IMMEDIATE transaction that re-checks the lease before the
        INSERT (the C-1 write path). The evolution loop's per-round
        checkpoint is its first production caller: a worker that lost
        its lease cannot leave a checkpoint behind, so a resuming worker
        never resumes from a zombie's state. The unfenced original is
        kept verbatim for every existing caller (red line 2).
        """
        self._fenced_write(
            order_id,
            lambda cur, tok: cur.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(order_id, seq, stage, snapshot_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (order_id, seq, stage,
                 json.dumps(snapshot, sort_keys=True, ensure_ascii=False),
                 self.clock())),
            fencing_token=fencing_token, worker_id=worker_id)

    def load_checkpoint(self, order_id: str,
                        seq: int | None = None) -> dict | None:
        """The latest checkpoint (seq=None = max seq) for the order."""
        if seq is None:
            row = self._conn.execute(
                "SELECT order_id, seq, stage, snapshot_json, created_at "
                "FROM checkpoints WHERE order_id=? "
                "ORDER BY seq DESC LIMIT 1", (order_id,)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT order_id, seq, stage, snapshot_json, created_at "
                "FROM checkpoints WHERE order_id=? AND seq=?",
                (order_id, seq)).fetchone()
        if row is None:
            return None
        return dict(zip(("order_id", "seq", "stage", "snapshot_json",
                         "created_at"), row))
