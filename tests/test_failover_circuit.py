from concurrent.futures import ThreadPoolExecutor
import unittest

from lmo.failover import FailureClass, FailureReason, FailureScope, classify_status_failure
from lmo.failover_circuit import (
    CircuitKey,
    CircuitRegistry,
    CircuitScope,
    CircuitState,
)


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        return self.value


class FlakyClock(FakeClock):
    def __init__(self):
        super().__init__()
        self.failure = None

    def monotonic(self):
        if self.failure == "nan":
            return float("nan")
        if self.failure == "raise":
            raise RuntimeError("clock unavailable")
        return super().monotonic()


class CircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.registry = CircuitRegistry(
            failure_threshold=2,
            window_seconds=10.0,
            cooldown_seconds=5.0,
            monotonic=self.clock.monotonic,
        )
        self.model = CircuitKey.model("azure", "luna")
        self.endpoint = CircuitKey.failure_domain("azure", "azure-primary")
        self.account = CircuitKey.account("azure", "account-a", "luna")

    def _failure(self, status):
        return classify_status_failure(status)

    def _record(self, key, failure):
        lease = self.registry.acquire(key)
        self.assertIsNotNone(lease)
        self.registry.release(lease, failure)

    def test_opens_at_threshold(self):
        self._record(self.model, self._failure(500))
        self.assertEqual(self.registry.state(self.model), CircuitState.CLOSED)
        self._record(self.model, self._failure(500))
        self.assertEqual(self.registry.state(self.model), CircuitState.OPEN)
        decision = self.registry.try_acquire(self.model)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "model_circuit_open")

    def test_only_one_half_open_probe_under_concurrency(self):
        self._record(self.model, self._failure(500))
        self._record(self.model, self._failure(500))
        self.clock.value = 5.0

        with ThreadPoolExecutor(max_workers=8) as executor:
            decisions = list(executor.map(lambda _item: self.registry.try_acquire(self.model), range(32)))

        leases = [decision.lease for decision in decisions if decision.allowed]
        self.assertEqual(len(leases), 1)
        self.assertEqual(sum(not decision.allowed for decision in decisions), 31)
        self.registry.release(leases[0], None)

    def test_successful_probe_closes_circuit(self):
        self._record(self.model, self._failure(500))
        self._record(self.model, self._failure(500))
        self.clock.value = 5.0
        lease = self.registry.acquire(self.model)
        self.assertIsNotNone(lease)
        self.registry.release(lease, None)
        self.assertEqual(self.registry.state(self.model), CircuitState.CLOSED)
        self.assertTrue(self.registry.acquire(self.model))

    def test_failed_probe_reopens_circuit(self):
        self._record(self.model, self._failure(500))
        self._record(self.model, self._failure(500))
        self.clock.value = 5.0
        lease = self.registry.acquire(self.model)
        self.registry.release(lease, self._failure(500))
        self.assertEqual(self.registry.state(self.model), CircuitState.OPEN)
        self.assertFalse(self.registry.try_acquire(self.model).allowed)

    def test_model_and_endpoint_circuits_are_independent(self):
        lease = self.registry.acquire((self.model, self.endpoint))
        self.assertIsNotNone(lease)
        self.registry.release(lease, self._failure(500))
        self._record(self.model, self._failure(500))
        self.assertEqual(self.registry.state(self.model), CircuitState.OPEN)
        self.assertEqual(self.registry.state(self.endpoint), CircuitState.CLOSED)
        endpoint_lease = self.registry.acquire(self.endpoint)
        self.assertIsNotNone(endpoint_lease)
        self.registry.release(endpoint_lease, None)

    def test_client_disconnect_does_not_increment_failure_count(self):
        lease = self.registry.acquire((self.model, self.endpoint))
        failure = FailureClass(
            reason=FailureReason.CLIENT_DISCONNECT,
            scope=FailureScope.NONE,
            client_disconnect=True,
        )
        self.registry.release(lease, failure)
        self.assertEqual(self.registry.state(self.model), CircuitState.CLOSED)
        self.assertEqual(self.registry.state(self.endpoint), CircuitState.CLOSED)
        self.assertEqual(self.registry.metrics()["failures"], 0)

    def test_connection_failure_updates_only_endpoint_circuit(self):
        lease = self.registry.acquire((self.model, self.endpoint))
        self.registry.release(lease, FailureClass(
            reason=FailureReason.CONNECTION_ERROR,
            scope=FailureScope.FAILURE_DOMAIN,
            retryable=True,
        ))
        self._record(self.endpoint, FailureClass(
            reason=FailureReason.CONNECTION_ERROR,
            scope=FailureScope.FAILURE_DOMAIN,
            retryable=True,
        ))
        self.assertEqual(self.registry.state(self.model), CircuitState.CLOSED)
        self.assertEqual(self.registry.state(self.endpoint), CircuitState.OPEN)

    def test_rate_limit_uses_hold_down_without_breaker_count(self):
        lease = self.registry.acquire((self.model, self.account))
        self.registry.release(lease, FailureClass(
            reason=FailureReason.RATE_LIMIT,
            scope=FailureScope.MODEL,
            status_code=429,
            retry_after_ms=5000,
        ))
        self.assertEqual(self.registry.state(self.model), CircuitState.CLOSED)
        self.assertFalse(self.registry.try_acquire(self.model).allowed)
        self.assertFalse(self.registry.try_acquire(self.account).allowed)
        self.assertEqual(self.registry.metrics()["failures"], 0)

    def test_multi_key_admission_is_atomic(self):
        self._record(self.endpoint, self._failure(503))
        self._record(self.endpoint, self._failure(503))
        decision = self.registry.try_acquire((self.model, self.endpoint))
        self.assertFalse(decision.allowed)
        # The model was not left half-open by the denied endpoint admission.
        self.assertEqual(self.registry.state(self.model), CircuitState.CLOSED)

    def test_snapshot_contains_only_bounded_public_fields(self):
        self._record(self.model, self._failure(500))
        snapshot = self.registry.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0]["scope"], CircuitScope.MODEL.value)
        self.assertEqual(len(snapshot[0]["key_hash"]), 64)
        self.assertNotIn("luna", repr(snapshot))

    def test_failure_domain_key_is_shared_across_models(self):
        luna_endpoint = CircuitKey.failure_domain("azure", "shared-endpoint", "luna")
        terra_endpoint = CircuitKey.failure_domain("azure", "shared-endpoint", "terra")

        self.assertEqual(luna_endpoint, terra_endpoint)

    def test_half_open_failure_reopens_immediately_after_history_expires(self):
        registry = CircuitRegistry(
            failure_threshold=3,
            window_seconds=1.0,
            cooldown_seconds=5.0,
            monotonic=self.clock.monotonic,
        )
        for _item in range(3):
            lease = registry.acquire(self.model)
            registry.release(lease, self._failure(500))
        self.clock.value = 5.0
        probe = registry.acquire(self.model)
        self.assertIsNotNone(probe)

        registry.release(probe, self._failure(500))

        self.assertEqual(registry.state(self.model), CircuitState.OPEN)
        self.assertEqual(registry.snapshot_for(self.model)["open_until"], 10.0)

    def test_multi_key_capacity_denial_has_no_partial_insertions(self):
        registry = CircuitRegistry(
            max_entries=2,
            failure_threshold=1,
            window_seconds=10.0,
            cooldown_seconds=5.0,
            monotonic=self.clock.monotonic,
        )
        blocker = CircuitKey.model("azure", "blocker")
        first_new = CircuitKey.model("azure", "first-new")
        second_new = CircuitKey.model("azure", "second-new")
        blocker_lease = registry.acquire(blocker)
        registry.release(blocker_lease, self._failure(500))

        decision = registry.try_acquire((first_new, second_new))

        self.assertFalse(decision.allowed)
        self.assertIsNone(decision.lease)
        self.assertEqual(len(registry.snapshot()), 1)
        self.assertEqual(registry.snapshot_for(blocker)["state"], CircuitState.OPEN.value)

    def test_expired_failure_history_does_not_strand_capacity(self):
        registry = CircuitRegistry(
            max_entries=1,
            failure_threshold=3,
            window_seconds=1.0,
            cooldown_seconds=5.0,
            monotonic=self.clock.monotonic,
        )
        old = CircuitKey.model("azure", "old")
        fresh = CircuitKey.model("azure", "fresh")
        old_lease = registry.acquire(old)
        registry.release(old_lease, self._failure(500))
        self.clock.value = 2.0

        decision = registry.try_acquire(fresh)

        self.assertTrue(decision.allowed)
        self.assertIsNotNone(decision.lease)
        self.assertEqual(len(registry.snapshot()), 1)
        registry.release(decision.lease, None)

    def test_half_open_release_with_nan_clock_clears_probe_and_recovers(self):
        clock = FlakyClock()
        registry = CircuitRegistry(
            failure_threshold=1,
            window_seconds=10.0,
            cooldown_seconds=5.0,
            monotonic=clock.monotonic,
        )
        key = CircuitKey.model("azure", "nan-clock")
        first = registry.acquire(key)
        registry.release(first, self._failure(500))
        clock.value = 5.0
        probe = registry.acquire(key)
        self.assertIsNotNone(probe)
        clock.failure = "nan"

        registry.release(probe, self._failure(500))
        registry.release(probe, self._failure(500))

        self.assertFalse(registry.snapshot_for(key)["probe_in_flight"])
        self.assertEqual(registry.state(key), CircuitState.OPEN)
        clock.failure = None
        clock.value = 10.0
        self.assertIsNotNone(registry.acquire(key))

    def test_half_open_release_with_raising_clock_clears_probe_and_recovers(self):
        clock = FlakyClock()
        registry = CircuitRegistry(
            failure_threshold=1,
            window_seconds=10.0,
            cooldown_seconds=5.0,
            monotonic=clock.monotonic,
        )
        key = CircuitKey.model("azure", "raising-clock")
        first = registry.acquire(key)
        registry.release(first, self._failure(500))
        clock.value = 5.0
        probe = registry.acquire(key)
        self.assertIsNotNone(probe)
        clock.failure = "raise"

        registry.release(probe, self._failure(500))
        registry.release(probe, self._failure(500))

        self.assertFalse(registry.snapshot_for(key)["probe_in_flight"])
        self.assertEqual(registry.state(key), CircuitState.OPEN)
        clock.failure = None
        clock.value = 10.0
        self.assertIsNotNone(registry.acquire(key))


if __name__ == "__main__":
    unittest.main()
