"""Regression tests: pre-acceptance Codex startup failures fail over.

Incident 2026-10-28: an initialization/protocol failure on the selected
account escaped as 502 codex_provider_error even though other healthy
accounts existed, because pool failover accepted only rate_limited /
usage_limit codes. Related: profiles configured max_concurrent_turns=2
while the adapter enforces a single-turn lock, turning every second
admitted request into a rapid generic 502.

Contract under test (audited 2026-10-28, Astra max):
- A confirmed pre-acceptance protocol failure (initialize, thread/start,
  zero-byte turn/start write) releases the lease, marks the profile
  UNAVAILABLE for bounded metadata-refresh recovery, and retries another
  healthy account within the same request.
- Accepted, ambiguous, or output-seen failures are NEVER replayed.
"""

import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_provider import ProtocolError
from lmo.codex_runtime import PooledCodexAdapter, _LeasedStream
from tests.test_codex_provider import FakeTransport

MODEL = "gpt-6.1-sol"
CLOCK = 1000.0


class Adapter:
    """Adapter whose app-server raises pre-acceptance startup failures.

    ``startup_failures`` controls how many initial chat_completions calls
    raise an unaccepted ProtocolError (the initialize/thread-start family);
    later calls succeed. Metadata refresh always succeeds so pool recovery
    can be exercised.
    """

    def __init__(self, startup_failures=0, events=None):
        self.transport = FakeTransport(events)
        self.startup_failures = startup_failures
        self.chat_calls = 0

    def read_profile_metadata(self, *, reset_transport=False, deadline=None):
        return (
            NS(authenticated=True),
            (MODEL,),
            NS(remaining_fraction=0.9, reset_at=None),
        )

    def chat_completions(self, request, *, stream=False):
        self.chat_calls += 1
        if self.chat_calls <= self.startup_failures:
            raise ProtocolError("app-server response timed out")
        if stream:
            return iter([{"type": "turn.completed"}])
        return {"model": MODEL, "choices": [{"message": {"content": "ok"}}]}


def build_pool(*accounts, capacity=1):
    """accounts: sequence of (profile_id, adapter)."""
    profiles = []
    for index, (profile_id, adapter) in enumerate(accounts):
        profiles.append(
            AccountProfile(
                profile_id,
                "g",
                priority=index,
                max_concurrent_turns=capacity,
                entitled_models=frozenset({MODEL}),
                quota=QuotaSnapshot(0.9),
                last_refresh=CLOCK - 10.0,
            )
        )
    pool = AccountPool("p", "g", profiles, state_ttl_seconds=300)
    resources = {
        profile_id: NS(adapter=adapter, transport=adapter.transport)
        for profile_id, adapter in accounts
    }
    return pool, PooledCodexAdapter(NS(upstream_model=MODEL), pool, resources)


class StartupFailoverTests(unittest.TestCase):
    def test_preacceptance_startup_failure_fails_over_buffered(self):
        sick = Adapter(startup_failures=1)
        healthy = Adapter()
        pool, pooled = build_pool(("sick", sick), ("healthy", healthy))
        with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
            response = pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(sick.chat_calls, 1)
        self.assertEqual(healthy.chat_calls, 1)
        self.assertEqual(pool.get("sick").state, AccountState.UNAVAILABLE)
        self.assertEqual(pool.get("sick").active_turns, 0)
        self.assertEqual(pool.get("healthy").active_turns, 0)

    def test_preacceptance_startup_failure_fails_over_stream(self):
        sick = Adapter(startup_failures=1)
        healthy = Adapter()
        pool, pooled = build_pool(("sick", sick), ("healthy", healthy))
        with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
            stream = pooled.chat_completions({"messages": []}, stream=True)
            chunks = list(stream)
        self.assertTrue(chunks)
        self.assertEqual(healthy.chat_calls, 1)
        self.assertEqual(pool.get("sick").state, AccountState.UNAVAILABLE)
        self.assertEqual(pool.get("sick").active_turns, 0)
        self.assertEqual(pool.get("healthy").active_turns, 0)

    def test_accepted_protocol_failure_is_never_replayed(self):
        # The transport marks a partial/full turn/start write accepted=True;
        # ambiguous and accepted are both excluded from replay by contract.
        sick = Adapter()
        healthy = Adapter()
        pool, pooled = build_pool(("sick", sick), ("healthy", healthy))
        accepted = ProtocolError("app-server write timed out", accepted=True)
        with patch.object(sick, "chat_completions", side_effect=accepted):
            with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
                with self.assertRaises(ProtocolError):
                    pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(healthy.chat_calls, 0)
        self.assertEqual(pool.get("sick").active_turns, 0)

    def test_output_seen_failure_is_never_replayed(self):
        sick = Adapter()
        healthy = Adapter()
        pool, pooled = build_pool(("sick", sick), ("healthy", healthy))
        seen = ProtocolError("app-server response timed out")
        seen.output_seen = True
        with patch.object(sick, "chat_completions", side_effect=seen):
            with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
                with self.assertRaises(ProtocolError):
                    pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(healthy.chat_calls, 0)

    def test_all_accounts_failing_startup_raises_with_leases_released(self):
        first = Adapter(startup_failures=99)
        second = Adapter(startup_failures=99)
        pool, pooled = build_pool(("first", first), ("second", second))
        with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
            with self.assertRaises(Exception):
                pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(pool.get("first").active_turns, 0)
        self.assertEqual(pool.get("second").active_turns, 0)
        self.assertEqual(pool.get("first").state, AccountState.UNAVAILABLE)
        self.assertEqual(pool.get("second").state, AccountState.UNAVAILABLE)

    def test_cached_startup_failure_recovers_after_refresh_backoff(self):
        sick = Adapter(startup_failures=1)
        pool, pooled = build_pool(("sick", sick))
        clock = [CLOCK]

        def monotonic():
            return clock[0]

        with patch("lmo.codex_runtime.time.monotonic", side_effect=monotonic):
            with self.assertRaises(Exception):
                pooled.chat_completions({"messages": []}, stream=False)
            self.assertEqual(pool.get("sick").state, AccountState.UNAVAILABLE)
            # Inside the five-second retry window the profile is not eligible.
            self.assertEqual(pool.eligible(MODEL, now=clock[0]), ())
            # After the bounded backoff, selection refreshes the profile and
            # the same adapter serves traffic again without an operator.
            clock[0] = CLOCK + 6.0
            response = pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(sick.chat_calls, 2)


class CapacityMismatchTests(unittest.TestCase):
    def test_capacity_one_routes_second_request_to_spare_profile(self):
        first = Adapter()
        second = Adapter()
        pool, pooled = build_pool(("first", first), ("second", second), capacity=1)
        # Hold one active turn on the preferred profile, as a live lease does.
        with pool._lock:
            pool.get("first").active_turns = 1
        with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
            response = pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(first.chat_calls, 0)
        self.assertEqual(second.chat_calls, 1)

    def test_preacceptance_startup_failure_on_capacity_two_profile_fails_over(self):
        sick = Adapter(startup_failures=1)
        healthy = Adapter()
        # Even a misconfigured capacity=2 profile must fail over on startup
        # failure instead of returning the cached 502 to the client.
        pool, pooled = build_pool(("sick", sick), ("healthy", healthy), capacity=2)
        with patch("lmo.codex_runtime.time.monotonic", return_value=CLOCK):
            response = pooled.chat_completions({"messages": []}, stream=False)
        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(healthy.chat_calls, 1)


class LeasedStreamGateTests(unittest.TestCase):
    def test_midstream_unaccepted_protocol_error_fails_over(self):
        class FailingStream:
            def __iter__(self):
                return self

            def __next__(self):
                raise ProtocolError("app-server response timed out")

        class ReplacementStream:
            def __iter__(self):
                return self

            def __next__(self):
                return {"chunk": True}

        retried = []
        released = []
        replacement_lease = NS(release=lambda error=None: None)
        stream = _LeasedStream(
            FailingStream(),
            NS(release=lambda error=None: released.append(error)),
            profile_id="sick",
            retry_factory=lambda error, failed_profile_id: (
                retried.append((failed_profile_id, error.code))
                or (ReplacementStream(), replacement_lease, "healthy")
            ),
        )
        item = next(stream)
        self.assertEqual(item, {"chunk": True})
        self.assertEqual(retried, [("sick", "protocol_error")])
        # The failing lease was released exactly once; the replacement owns
        # its own lease.
        self.assertEqual(len(released), 1)

    def test_midstream_accepted_failure_never_retries(self):
        class AcceptedStream:
            def __iter__(self):
                return self

            def __next__(self):
                raise ProtocolError("app-server response timed out", accepted=True)

        retried = []
        released = []
        stream = _LeasedStream(
            AcceptedStream(),
            NS(release=lambda error=None: released.append(error)),
            profile_id="sick",
            retry_factory=lambda *args: retried.append(args),
        )
        with self.assertRaises(ProtocolError):
            next(stream)
        self.assertEqual(retried, [])
        self.assertEqual(len(released), 1)


if __name__ == "__main__":
    unittest.main()
