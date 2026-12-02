"""RateGovernor tests — the rate-discipline core as deterministic logic.

Every timing decision is driven by an injected fake clock and a fake
sleeper that advances that clock, so the whole AIMD/breaker incident
timeline replays without a single real sleep:

* token bucket — calibrated burst, then rate-bound refills;
* AIMD — success steps +1 (bounded by the cap), 429 halves (floor 1);
* Retry-After — the server window is authoritative (never shortened by
  the local backoff cap); without a header, exponential backoff capped
  locally; the header parser handles seconds, HTTP-date and garbage;
* circuit breaker — a rolling 5-min window over a minimum sample with
  >20% 429s, or a consecutive-429 streak, trips to 1 in-flight; a trip
  while already hot raises the graceful-abort signal via acquire_slot;
* calibration override — cli > calibration JSON > defaults, with
  provenance, and invalid values falling back instead of poisoning.
"""
import unittest
from datetime import datetime, timezone

from qsa.rategovernor import (
    BACKOFF_BASE_S,
    BACKOFF_CAP_S,
    DEFAULT_MAX_IN_FLIGHT,
    DEFAULT_QPM_CAP,
    POLL_INTERVAL_S,
    CircuitOpen,
    RateGovernor,
    caps_from_calibration,
    retry_after_seconds,
)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


class FakeSleeper:
    """Records every sleep and moves the fake clock forward; optional
    one-shot actions fire after each sleep (e.g. a slot release from
    another "thread")."""

    def __init__(self, clock: FakeClock, actions=None) -> None:
        self.clock = clock
        self.sleeps: list[float] = []
        self.actions = list(actions or [])

    def __call__(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.clock.advance(dt)
        if self.actions:
            self.actions.pop(0)()


def governor(clock, sleeper=None, **kw) -> RateGovernor:
    kw.setdefault("clock", clock)
    if sleeper is not None:
        kw.setdefault("sleeper", sleeper)
    return RateGovernor(**kw)


class TestTokenBucket(unittest.TestCase):
    def test_burst_equals_concurrency_cap(self):
        clock = FakeClock()
        gov = governor(clock, qpm_cap=60.0, max_in_flight=4)
        for _ in range(4):                 # calibrated burst: one full wave
            gov.acquire_slot()
            gov.release_slot()
        stats = gov.stats()
        self.assertEqual(stats["active"], 0)
        self.assertEqual(stats["successes"], 0)   # bucket ≠ AIMD accounting

    def test_refill_is_rate_bound(self):
        clock = FakeClock()
        sleeper = FakeSleeper(clock)
        gov = governor(clock, sleeper, qpm_cap=60.0, max_in_flight=4)
        for _ in range(4):
            gov.acquire_slot()
            gov.release_slot()
        gov.acquire_slot()                 # burst spent → must wait 1s
        self.assertEqual(sleeper.sleeps, [1.0])
        self.assertEqual(gov.stats()["active"], 1)

    def test_next_delay_reports_each_component(self):
        clock = FakeClock()
        gov = governor(clock, qpm_cap=60000.0, max_in_flight=2)
        self.assertEqual(gov.next_delay(0.0), 0.0)
        for _ in range(2):                 # slot-bound once the cap is held
            gov.acquire_slot()
        self.assertEqual(gov.next_delay(0.0), POLL_INTERVAL_S)
        for _ in range(2):
            gov.release_slot()             # free the slots for the next leg
        gov.record_rate_limited(retry_after_s=5.0, now=10.0)
        self.assertAlmostEqual(gov.next_delay(10.0), 5.0)
        self.assertEqual(gov.next_delay(15.0), 0.0)


class TestAIMD(unittest.TestCase):
    def test_success_steps_up_bounded_by_cap(self):
        gov = governor(FakeClock(), max_in_flight=4, breaker_enabled=False)
        for _ in range(6):
            gov.record_success(now=1.0)
        self.assertEqual(gov.in_flight_cap, 4)
        self.assertEqual(gov.stats()["successes"], 6)

    def test_429_halves_with_floor_one(self):
        gov = governor(FakeClock(), max_in_flight=8, breaker_enabled=False)
        for expected in (4, 2, 1, 1):
            gov.record_rate_limited(now=1.0)
            self.assertEqual(gov.in_flight_cap, expected)

    def test_success_resets_the_429_streak(self):
        # breaker_min_events lifted above this timeline's length so the
        # STREAK rule is isolated from the (correctly aggressive)
        # rolling-window rule, which owns its own test below.
        gov = governor(FakeClock(), max_in_flight=4, breaker_min_events=100)
        gov.record_rate_limited(now=1.0)
        gov.record_rate_limited(now=2.0)
        gov.record_success(now=3.0)
        gov.record_rate_limited(now=4.0)
        gov.record_rate_limited(now=5.0)
        self.assertFalse(gov.breaker_open)     # streak broken at 2 < 3
        self.assertEqual(gov.stats()["consecutive_429"], 2)


class TestRetryAfter(unittest.TestCase):
    def test_server_window_is_authoritative(self):
        gov = governor(FakeClock(), breaker_enabled=False)
        gov.record_rate_limited(retry_after_s=500.0, now=0.0)
        # far beyond the local 60s backoff cap: the server wins
        self.assertGreater(gov.next_delay(BACKOFF_CAP_S), 0.0)
        self.assertEqual(gov.next_delay(500.0), 0.0)

    def test_exponential_backoff_without_header(self):
        gov = governor(FakeClock(), breaker_enabled=False)
        gov.record_rate_limited(now=0.0)                  # 1s
        self.assertAlmostEqual(gov.next_delay(0.0), BACKOFF_BASE_S)
        gov.record_rate_limited(now=0.0)                  # 2s
        self.assertAlmostEqual(gov.next_delay(0.0), 2.0 * BACKOFF_BASE_S)
        for _ in range(5):                                # 4,8,16,32,60 (cap)
            gov.record_rate_limited(now=0.0)
        self.assertAlmostEqual(gov.next_delay(0.0), BACKOFF_CAP_S)

    def test_retry_after_header_parsing(self):
        epoch = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        self.assertEqual(retry_after_seconds("7"), 7.0)
        self.assertEqual(retry_after_seconds(" 7 "), 7.0)
        self.assertEqual(retry_after_seconds("0"), 0.0)
        self.assertEqual(retry_after_seconds("-5"), 0.0)   # clamped, not trusted
        self.assertEqual(retry_after_seconds(
            "Thu, 01 Jan 2026 00:00:30 GMT", now=epoch), 30.0)
        self.assertIsNone(retry_after_seconds("soon"))
        self.assertIsNone(retry_after_seconds(None))
        self.assertIsNone(retry_after_seconds(""))


class TestCircuitBreaker(unittest.TestCase):
    def test_window_rate_trips_to_one_in_flight(self):
        gov = governor(FakeClock(), max_in_flight=4)
        for i in range(4):
            gov.record_success(now=float(i))
        gov.record_rate_limited(now=4.0)
        gov.record_rate_limited(now=5.0)     # 2/6 = 33% > 20% (6 ≥ 5 sample)
        self.assertEqual(gov.in_flight_cap, 1)
        self.assertTrue(gov.breaker_open)
        self.assertFalse(gov.aborted)
        self.assertEqual(gov.stats()["breaker_trips"], 1)
        self.assertEqual(gov.breaker_events[0]["trigger"], "window_rate")

    def test_small_sample_alone_does_not_trip(self):
        gov = governor(FakeClock(), max_in_flight=4, consecutive_429_limit=99)
        for i in range(4):
            gov.record_rate_limited(now=float(i))
        self.assertFalse(gov.breaker_open)   # 4 < minimum window sample
        gov.record_rate_limited(now=4.0)     # 5th event: window judged hot
        self.assertTrue(gov.breaker_open)

    def test_consecutive_streak_trips(self):
        gov = governor(FakeClock(), max_in_flight=4)
        for i in range(3):
            gov.record_rate_limited(now=float(i))
        self.assertTrue(gov.breaker_open)
        self.assertEqual(gov.breaker_events[0]["trigger"], "429_streak")

    def test_success_rearms_after_one_trip(self):
        gov = governor(FakeClock(), max_in_flight=4)
        for i in range(3):
            gov.record_rate_limited(now=float(i))
        gov.record_success(now=10.0)         # cap 1 → 2: re-armed
        self.assertFalse(gov.breaker_open)

    def test_second_trip_raises_graceful_abort(self):
        clock = FakeClock()
        sleeper = FakeSleeper(clock)
        gov = governor(clock, sleeper, max_in_flight=4)
        for i in range(3):
            gov.record_rate_limited(now=float(i))
        gov.record_success(now=10.0)         # strike one used, re-armed
        for i in range(3):
            gov.record_rate_limited(now=20.0 + i)
        self.assertTrue(gov.aborted)
        self.assertEqual(gov.breaker_events[-1]["abort"], True)
        with self.assertRaises(CircuitOpen):
            gov.acquire_slot()

    def test_breaker_can_be_disabled_for_probe_instruments(self):
        gov = governor(FakeClock(), breaker_enabled=False)
        for i in range(10):
            gov.record_rate_limited(now=float(i))
        self.assertFalse(gov.breaker_open)
        self.assertFalse(gov.aborted)


class TestAcquireLoop(unittest.TestCase):
    def test_release_slot_returns_the_slot(self):
        gov = governor(FakeClock(), max_in_flight=2)
        gov.acquire_slot()
        self.assertEqual(gov.stats()["active"], 1)
        gov.release_slot()
        self.assertEqual(gov.stats()["active"], 0)

    def test_acquire_waits_for_a_slot_release(self):
        clock = FakeClock()
        gov = RateGovernor(60000.0, 1, clock=clock)   # rate ~unbounded
        # the release lands inside the FIRST real wait of the waiter
        # sleeper — i.e. acquire must poll, not guess, a slot return
        waiter = FakeSleeper(clock, actions=[lambda: gov.release_slot()])
        gov._sleep = waiter
        gov.acquire_slot()          # burst token: commits without sleeping
        self.assertEqual(waiter.sleeps, [])
        gov.acquire_slot()          # slot held → poll until the release
        self.assertEqual(waiter.sleeps, [POLL_INTERVAL_S])
        self.assertEqual(gov.stats()["active"], 1)

    def test_rate_bound_acquire_sleeps_exactly_the_refill(self):
        clock = FakeClock()
        sleeper = FakeSleeper(clock)
        gov = RateGovernor(60.0, 4, clock=clock, sleeper=sleeper)
        for _ in range(4):
            gov.acquire_slot()
            gov.release_slot()
        gov.acquire_slot()
        self.assertEqual(sleeper.sleeps, [1.0])

    def test_threads_share_the_governor_safely(self):
        import threading
        gov = RateGovernor(3_600_000.0, 8)            # real clock, huge rate
        errors: list[Exception] = []

        def worker() -> None:
            try:
                for _ in range(50):
                    gov.acquire_slot()
                    gov.release_slot()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(gov.stats()["active"], 0)


class TestValidationAndCaps(unittest.TestCase):
    def test_invalid_constructor_args_rejected(self):
        with self.assertRaises(ValueError):
            RateGovernor(0.0, 4)
        with self.assertRaises(ValueError):
            RateGovernor(30.0, 0)

    def test_calibration_overrides_defaults(self):
        qpm, mif, prov = caps_from_calibration(
            {"qpm_cap": 12, "max_in_flight": 2})
        self.assertEqual((qpm, mif), (12.0, 2))
        self.assertEqual(prov, {"qpm_cap": "calibration",
                                "max_in_flight": "calibration"})

    def test_cli_beats_calibration_beats_defaults(self):
        qpm, _, prov = caps_from_calibration(
            {"qpm_cap": 12}, qpm_cap=24.0)
        self.assertEqual(qpm, 24.0)
        self.assertEqual(prov["qpm_cap"], "cli")
        _, mif, prov = caps_from_calibration({"max_in_flight": 3})
        self.assertEqual(mif, 3)
        self.assertEqual(prov["max_in_flight"], "calibration")
        qpm, mif, prov = caps_from_calibration(None)
        self.assertEqual((qpm, mif),
                         (DEFAULT_QPM_CAP, DEFAULT_MAX_IN_FLIGHT))
        self.assertEqual(set(prov.values()), {"default"})

    def test_invalid_calibration_falls_back(self):
        qpm, mif, prov = caps_from_calibration(
            {"qpm_cap": 0, "max_in_flight": -3})
        self.assertEqual((qpm, mif),
                         (DEFAULT_QPM_CAP, DEFAULT_MAX_IN_FLIGHT))
        self.assertEqual(set(prov.values()), {"default"})
        qpm, _, _ = caps_from_calibration({"qpm_cap": "not-a-number"})
        self.assertEqual(qpm, DEFAULT_QPM_CAP)

    def test_partial_calibration_keeps_valid_key(self):
        _, mif, prov = caps_from_calibration({"qpm_cap": None,
                                              "max_in_flight": 5})
        self.assertEqual(mif, 5)
        self.assertEqual(prov["max_in_flight"], "calibration")
        self.assertEqual(prov["qpm_cap"], "default")

    def test_governor_builds_from_calibrated_caps(self):
        qpm, mif, _ = caps_from_calibration({"qpm_cap": 6, "max_in_flight": 2})
        gov = RateGovernor(qpm, mif, clock=FakeClock())
        self.assertEqual(gov.qpm_cap, 6.0)
        self.assertEqual(gov.in_flight_cap, 2)
        gov.acquire_slot()      # calibrated burst serves both immediately
        gov.acquire_slot()
        self.assertEqual(gov.stats()["active"], 2)


if __name__ == "__main__":
    unittest.main()
