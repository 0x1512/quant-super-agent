"""RateGovernor — the single client-side choke point for outbound LLM calls.

The rate-discipline core of LLM-LOOP-LIVE-01 (spec §2): every outbound
request must pass through one governor that enforces

* a TOKEN BUCKET sized by the calibrated caps — sustained rate never
  exceeds ``qpm_cap`` requests/minute, with an initial burst equal to
  the concurrency cap;
* AIMD on the concurrency limit — a success steps +1 in-flight (up to
  ``max_in_flight``), a 429 halves it (floor 1);
* Retry-After respect — a server-provided window is authoritative and
  is never shortened by the local backoff cap; without a header the
  governor backs off exponentially;
* a CIRCUIT BREAKER — any rolling 5-minute window whose 429 rate
  exceeds 20% (with a minimum sample), or 3 consecutive 429s, trips
  the breaker: concurrency drops to 1 and stays hot. A second trip
  while already hot sets the graceful-abort flag; ``acquire_slot``
  then raises :class:`CircuitOpen` so the caller can stop launching
  work while keeping everything already completed (checkpoint
  semantics belong to the caller).

Determinism contract: all timing decisions derive from an injectable
``clock``; the blocking shell sleeps through an injectable ``sleeper``.
Tests drive both with fake objects — no real sleeping, no network, no
threads required. The caps can be overridden from the P0 calibration
JSON via :func:`caps_from_calibration` (explicit argument >
calibration > conservative defaults).

Pure logic, stdlib only.
"""
from __future__ import annotations

import time
from collections import deque
from email.utils import parsedate_to_datetime
from threading import Condition
from typing import Any, Callable, Mapping

# Conservative default caps (LLM-LOOP-LIVE-01 §2), set from the
# EnvSmith gateway ledger of 2026-12-02: the shared gateway's per-source
# budget is 50 req/60s with a 40/min soft-overflow band, halved by the
# spec's ×0.5 rule → QPM_cap=20; the upstream 1302 face trips on
# 22+ concurrent in-flight streams, so max_in_flight=4 stays far below
# the trigger band (the P0 probe LADDER may still climb to 8 — the cap
# application takes min(calibration, default) unless explicitly forced
# via CLI). Provider-official QPM/concurrency numbers are UNPUBLISHED —
# these defaults are measured, not documented.
DEFAULT_QPM_CAP = 20.0
DEFAULT_MAX_IN_FLIGHT = 4

#: where the default caps come from (goes into run manifests)
DEFAULT_CAPS_SOURCE = ("env-smith-default-20261202: gateway measurement "
                       "(50 rpm / 40-min-soft per source, x0.5 = 20 QPM; "
                       "in-flight 4 of 20-source soft-16 band); provider "
                       "official limits unpublished")

#: HTTP statuses that count as throttle signals with equal weight: the
#: gateway absorbs upstream 429/1302 into cooldown+failover, so the
#: client sees 503 (batch-overload, instant), 502 (all providers
#: failed) and 504 (wall-clock) instead — each carries Retry-After.
THROTTLE_STATUS_CODES = (429, 502, 503, 504)

#: throttle-incident timeline bound (artifacts must stay finite)
THROTTLE_LOG_MAX = 1000

# Circuit breaker (spec §2: any 5-min window with >20% 429s, or 3
# consecutive 429s, must trip the breaker).
BREAKER_WINDOW_S = 300.0
BREAKER_429_RATE = 0.20
BREAKER_MIN_EVENTS = 5          # minimum sample before a window is judged
CONSECUTIVE_429_LIMIT = 3

AIMD_STEP = 1                   # success: +1 concurrent slot
BACKOFF_BASE_S = 1.0            # exponential fallback when no Retry-After
BACKOFF_CAP_S = 60.0            # caps the SELF-computed backoff only
MAX_BACKOFF_EXPONENT = 6        # 1,2,4,8,16,32,64→capped
POLL_INTERVAL_S = 0.05          # re-poll while waiting on a slot release


class CircuitOpen(RuntimeError):
    """The breaker tripped twice: the run should stop gracefully.

    The governor owns the signal; the caller owns the checkpoint (keep
    whatever already finished, launch nothing new).
    """


def retry_after_seconds(value: Any, *, now: float | None = None) -> float | None:
    """Parse a ``Retry-After`` header value into seconds.

    Accepts delay-seconds (``"7"``) and HTTP-date forms; anything the
    server sent that we cannot parse returns ``None`` — the caller then
    falls back to its own exponential backoff instead of guessing.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:      # naive date means UTC by RFC 7231
        from datetime import timezone
        when = when.replace(tzinfo=timezone.utc)
    if now is None:
        now = time.time()
    from datetime import datetime, timezone
    delta = (when - datetime.fromtimestamp(now, tz=timezone.utc)).total_seconds()
    return max(0.0, delta)


def caps_from_calibration(
    calibration: Mapping[str, Any] | None = None, *,
    qpm_cap: float | None = None,
    max_in_flight: int | None = None,
) -> tuple[float, int, dict[str, str]]:
    """Resolve the rate caps with recorded provenance.

    Precedence: explicit argument (CLI) > calibration JSON > defaults.
    A calibration value is capped at the default (take the MIN) — a
    ladder run through an unusually quiet period must not raise the
    standing cap above the measured-safe default; an explicit CLI value
    is a human decision and is honored verbatim. Invalid values fall
    back exactly like missing ones — a broken or zeroed calibration
    file must never silently produce a cap the governor cannot honor.

    Returns ``(qpm_cap, max_in_flight, provenance)`` where provenance
    maps each cap name to ``"cli" | "calibration" |
    "calibration-capped" | "default"``.
    """
    provenance: dict[str, str] = {}

    def pick(name: str, override: Any, raw: Any, default: Any,
             cast: Callable[[Any], Any], lo: float) -> tuple[Any, str]:
        try:
            value = cast(override)
            if value is not None and value == value and value >= lo:
                return value, "cli"            # explicit: honored verbatim
        except (TypeError, ValueError):
            pass
        try:
            value = cast(raw)
            if value is not None and value == value and value >= lo:
                if value > default:            # calibration may only lower
                    return default, "calibration-capped"
                return value, "calibration"
        except (TypeError, ValueError):
            pass
        return default, "default"

    qpm, provenance["qpm_cap"] = pick(
        "qpm_cap", qpm_cap,
        (calibration or {}).get("qpm_cap"), DEFAULT_QPM_CAP, float, 1e-9)
    mif, provenance["max_in_flight"] = pick(
        "max_in_flight", max_in_flight,
        (calibration or {}).get("max_in_flight"), DEFAULT_MAX_IN_FLIGHT,
        lambda v: int(v), 1)
    return qpm, int(mif), provenance


class RateGovernor:
    """Token bucket + AIMD + Retry-After + circuit breaker, in one object.

    The blocking shell is :meth:`acquire_slot` / :meth:`release_slot`
    (one pair per outbound call, exception-safe via the caller's
    ``finally``); the AIMD/breaker state machine lives in the pure
    ``record_*`` methods, which take an explicit ``now`` so tests can
    replay entire incident timelines deterministically.
    """

    def __init__(self, qpm_cap: float = DEFAULT_QPM_CAP,
                 max_in_flight: int = DEFAULT_MAX_IN_FLIGHT, *,
                 clock: Callable[[], float] | None = None,
                 sleeper: Callable[[float], None] | None = None,
                 breaker_window_s: float = BREAKER_WINDOW_S,
                 breaker_429_rate: float = BREAKER_429_RATE,
                 breaker_min_events: int = BREAKER_MIN_EVENTS,
                 consecutive_429_limit: int = CONSECUTIVE_429_LIMIT,
                 breaker_enabled: bool = True) -> None:
        qpm_cap = float(qpm_cap)
        max_in_flight = int(max_in_flight)
        if not qpm_cap > 0:
            raise ValueError("qpm_cap must be > 0")
        if max_in_flight < 1:
            raise ValueError("max_in_flight must be >= 1")
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._rate_per_s = qpm_cap / 60.0
        self.qpm_cap = qpm_cap
        self.max_in_flight = max_in_flight
        self.in_flight_cap = max_in_flight
        # token bucket: burst capacity equals the concurrency cap — the
        # calibrated burst is exactly one full concurrent wave.
        self._bucket_capacity = float(max_in_flight)
        self._tokens = float(max_in_flight)
        self._last_refill = self._clock()
        self._active = 0
        self.retry_after_until = 0.0
        self._events: deque[tuple[float, bool]] = deque()
        # incident timeline: every throttle signal, with the HTTP status
        # verbatim (429/502/503/504 — the gateway's real congestion face)
        self._throttle_log: deque[dict[str, Any]] = deque(
            maxlen=THROTTLE_LOG_MAX)
        self._consecutive_throttles = 0
        self.breaker_open = False
        self.aborted = False
        self.breaker_events: list[dict[str, Any]] = []
        self.breaker_window_s = float(breaker_window_s)
        self.breaker_429_rate = float(breaker_429_rate)
        self.breaker_min_events = int(breaker_min_events)
        self.consecutive_429_limit = int(consecutive_429_limit)
        self.breaker_enabled = bool(breaker_enabled)
        self._successes = 0
        self._throttled = 0
        self._errors = 0
        self._cond = Condition()

    # ---------------------------------------------------- pure decisions
    def _refill(self, now: float) -> None:
        """Lazy token-bucket refill (called with the lock held)."""
        elapsed = max(0.0, now - self._last_refill)
        if elapsed > 0:
            self._tokens = min(self._bucket_capacity,
                               self._tokens + elapsed * self._rate_per_s)
        self._last_refill = now

    def next_delay(self, now: float) -> float:
        """Seconds until ``acquire_slot`` may commit at time ``now``.

        ``0.0`` means ready. While a concurrency slot is the only
        missing resource the answer is :data:`POLL_INTERVAL_S` — the
        wait is event-driven (some holder must ``release_slot``), so
        the governor polls instead of pretending to know the future.
        """
        with self._cond:
            return self._next_delay_locked(now)

    def _next_delay_locked(self, now: float) -> float:
        """Lock-held core of :meth:`next_delay` (Condition locks are
        NOT reentrant — never call the public method under the lock)."""
        self._refill(now)
        delay = 0.0
        if now < self.retry_after_until:
            delay = self.retry_after_until - now
        if self._tokens < 1.0:
            delay = max(delay, (1.0 - self._tokens) / self._rate_per_s)
        if self._active >= self.in_flight_cap:
            delay = max(delay, POLL_INTERVAL_S)
        return delay

    def record_success(self, now: float | None = None) -> None:
        """AIMD +1 on a clean call; disarms the breaker once the
        concurrency limit has climbed back above 1."""
        now = self._clock() if now is None else now
        with self._cond:
            self._successes += 1
            self._consecutive_throttles = 0
            self._events.append((now, False))
            self._purge(now)
            self.in_flight_cap = min(self.max_in_flight,
                                     self.in_flight_cap + AIMD_STEP)
            if self.breaker_open and self.in_flight_cap >= 2:
                self.breaker_open = False   # re-armed: one strike used

    def record_rate_limited(self, retry_after_s: float | None = None,
                            now: float | None = None,
                            status: int | None = None) -> None:
        """AIMD halve + backoff on a throttle signal; feeds the breaker
        accounting.

        Every status in :data:`THROTTLE_STATUS_CODES` (429 and the
        gateway faces 502/503/504) comes through here with EQUAL
        WEIGHT — the gateway absorbs upstream 429/1302 into cooldown
        and failover, so 502/503/504 are the congestion signals a
        client actually sees, each carrying Retry-After.

        Backoff policy: the server's ``Retry-After`` is authoritative —
        the governor waits at least that long (never capped). Without a
        header it backs off exponentially from :data:`BACKOFF_BASE_S`,
        capped at :data:`BACKOFF_CAP_S`. The incident timeline keeps
        the HTTP status VERBATIM.
        """
        now = self._clock() if now is None else now
        with self._cond:
            self._throttled += 1
            self._consecutive_throttles += 1
            self._events.append((now, True))
            self._purge(now)
            self._throttle_log.append({
                "now": now, "status": status,
                "retry_after_s": retry_after_s,
                "in_flight_cap": self.in_flight_cap})
            self.in_flight_cap = max(1, self.in_flight_cap // 2)
            # 1,2,4,8,16,32, then the local cap (64 → 60): exponent is
            # ceiling-capped at MAX_BACKOFF_EXPONENT
            exponent = min(self._consecutive_throttles - 1,
                           MAX_BACKOFF_EXPONENT)
            self_backoff = min(BACKOFF_BASE_S * (2.0 ** exponent),
                               BACKOFF_CAP_S)
            server = None
            if retry_after_s is not None:
                server = max(0.0, float(retry_after_s))
            delay = max(self_backoff, server) if server is not None \
                else self_backoff
            self.retry_after_until = max(self.retry_after_until,
                                         now + delay)
            if self.breaker_enabled:
                self._evaluate_breaker(now)

    def record_error(self, now: float | None = None) -> None:
        """A transport failure OUTSIDE the throttle face (e.g. HTTP 500,
        DNS, timeout): counted, no AIMD penalty (only successes and
        throttle signals drive the concurrency loop), no breaker effect."""
        now = self._clock() if now is None else now
        with self._cond:
            self._errors += 1
            self._events.append((now, False))
            self._purge(now)

    def _purge(self, now: float) -> None:
        """Drop events older than the breaker window (lock held)."""
        horizon = now - self.breaker_window_s
        while self._events and self._events[0][0] < horizon:
            self._events.popleft()

    def _evaluate_breaker(self, now: float) -> None:
        """Trip policy (lock held): hot window or a throttle streak.

        First trip → concurrency 1, breaker hot. A trip while hot →
        the graceful-abort flag goes up (the run's callers stop).
        """
        hot_window = False
        if len(self._events) >= self.breaker_min_events:
            n_throttled = sum(1 for _, is_throttle in self._events
                              if is_throttle)
            hot_window = (n_throttled / len(self._events)) \
                > self.breaker_429_rate
        streak = self._consecutive_throttles >= self.consecutive_429_limit
        if not (hot_window or streak):
            return
        repeat = self.breaker_open
        self.in_flight_cap = 1
        self.breaker_open = True
        self.breaker_events.append({
            "now": now, "trip": len(self.breaker_events) + 1,
            "trigger": "throttle_streak" if streak and not hot_window
            else "window_rate",
            "window_events": len(self._events),
            "window_throttled": sum(1 for _, is_throttle in self._events
                                    if is_throttle),
            "consecutive_throttles": self._consecutive_throttles,
            "abort": repeat})
        if repeat:
            self.aborted = True

    # --------------------------------------------------- blocking shell
    def acquire_slot(self) -> None:
        """Block until one outbound call may start; raises
        :class:`CircuitOpen` once the governor has aborted the run.

        Sleeps happen OUTSIDE the lock; the check+commit is atomic, so
        concurrent callers can never both consume the same token/slot.
        """
        while True:
            with self._cond:
                if self.aborted:
                    raise CircuitOpen(
                        "breaker tripped twice — governor aborted the run")
                delay = self._next_delay_locked(self._clock())
                if delay <= 0.0:
                    self._tokens = max(0.0, self._tokens - 1.0)
                    self._active += 1
                    return
            self._sleep(delay)

    def release_slot(self) -> None:
        """Release the slot held by one finished outbound call."""
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    # ------------------------------------------------------ introspection
    def stats(self) -> dict[str, Any]:
        """Snapshot for run manifests and throttle logs (no key material)."""
        with self._cond:
            now = self._clock()
            self._refill(now)
            by_status: dict[str, int] = {}
            for entry in self._throttle_log:
                key = str(entry["status"])
                by_status[key] = by_status.get(key, 0) + 1
            return {
                "qpm_cap": self.qpm_cap,
                "max_in_flight": self.max_in_flight,
                "in_flight_cap": self.in_flight_cap,
                "active": self._active,
                "tokens": round(self._tokens, 6),
                "successes": self._successes,
                "throttled": self._throttled,
                "throttled_by_status": by_status,
                "transport_errors": self._errors,
                "consecutive_throttles": self._consecutive_throttles,
                "breaker_open": self.breaker_open,
                "breaker_trips": len(self.breaker_events),
                "breaker_events": [dict(e) for e in self.breaker_events],
                "aborted": self.aborted,
                "retry_after_until": self.retry_after_until,
                "throttle_log": [dict(e) for e in self._throttle_log],
            }
