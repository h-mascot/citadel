from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
import unittest

from lmo.config import FailoverBackoff, FailoverCandidate, FailoverPolicy, ModelAlias
from lmo.failover import FailureClass, FailureReason, FailureScope, derive_capability_requirements, plan_route
from lmo.failover_router import (
    CommitGuard,
    CommitState,
    FailoverRouter,
    GateDecision,
    IdempotencyRegistry,
    ReplayContract,
    RouterHooks,
    StreamChunk,
    StreamingAttempt,
)


@dataclass
class RecordingDownstream:
    statuses: list[int]
    headers: list[dict[str, str]]
    body: list[object]

    def __init__(self):
        self.statuses = []
        self.headers = []
        self.body = []

    def send_headers(self, status_code, headers):
        self.statuses.append(status_code)
        self.headers.append(dict(headers))

    def write(self, data):
        self.body.append(data)


class ClosableEvents:
    def __init__(self, values=(), error=None):
        self.values = iter(values)
        self.error = error
        self.closed = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return next(self.values)

    def close(self):
        self.closed += 1


@dataclass
class FakeClock:
    value: float = 0.0

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class StreamingTestCase(unittest.TestCase):
    def plan(self, *, candidates=("azure/terra",), ambiguous_replay="never", domains=None):
        policy = FailoverPolicy(
            mode="active",
            candidates=tuple(
                FailoverCandidate(target, ("chat_completions",))
                for target in candidates
            ),
            max_attempts=3,
            overall_deadline_ms=60_000,
            backoff=FailoverBackoff(jitter_fraction=0.0),
            ambiguous_replay=ambiguous_replay,
        )
        request = {"model": "citadel/luna", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        requirements = derive_capability_requirements("chat_completions", request)
        domain_map = domains or {target: target.split("/", 1)[0] for target in candidates}
        return plan_route(
            "citadel/luna",
            {
                "citadel/luna": ModelAlias(
                    id="citadel/luna",
                    target="azure/luna",
                    failover=policy,
                    fail_closed=False,
                )
            },
            "chat_completions",
            "trace-streaming",
            0.0,
            capability_requirements=requirements,
            candidate_capability_profiles={target: "exact_passthrough" for target in candidates},
            failure_domains={"azure/luna": "azure", **domain_map},
        )

    def execute(self, plan, dispatch, *, replay=None, registry=None):
        downstream = RecordingDownstream()
        from lmo.failover_router import GateDecision, RouterHooks

        clock = FakeClock()
        allow = lambda _context: GateDecision.allow()
        router = FailoverRouter(
            RouterHooks(
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                readiness=allow,
                throttle=allow,
                fairness=allow,
            ),
            idempotency_registry=registry,
        )
        result = router.execute_streaming(
            plan,
            {"stream": True},
            dispatch,
            downstream,
            replay_contract=replay,
        )
        return result, downstream, router

    @staticmethod
    def connection_failure():
        return FailureClass(
            reason=FailureReason.CONNECTION_ERROR,
            scope=FailureScope.FAILURE_DOMAIN,
            retryable=True,
        )

    @staticmethod
    def ambiguous_timeout():
        return FailureClass(
            reason=FailureReason.TIMEOUT,
            scope=FailureScope.NONE,
            ambiguous=True,
            accepted_response=True,
        )


class CommitGuardTests(StreamingTestCase):
    def test_commit_guard_is_monotonic_and_concurrency_safe(self):
        guard = CommitGuard()

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda _item: guard.mark_body_sent(), range(32)))
            list(executor.map(lambda _item: guard.mark_headers_sent(), range(32)))
            list(executor.map(lambda _item: guard.observe_upstream_output(), range(32)))

        self.assertEqual(guard.commitment_state, CommitState.CLIENT_BODY)
        self.assertTrue(guard.committed)
        self.assertTrue(guard.upstream_output_seen)
        self.assertFalse(guard.can_failover)

    def test_first_event_holds_downstream_headers_until_complete_chunk(self):
        downstream = RecordingDownstream()
        clock = FakeClock()
        allow = lambda _context: GateDecision.allow()
        router = FailoverRouter(
            RouterHooks(
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                readiness=allow,
                throttle=allow,
                fairness=allow,
            )
        )
        attempt = StreamingAttempt(
            events=(
                StreamChunk("data: hel", complete=False),
                StreamChunk("lo\\n\\n", complete=True),
            )
        )

        result = router.execute_streaming(
            self.plan(), {}, lambda _context: attempt, downstream
        )

        self.assertTrue(result.success)
        self.assertEqual(downstream.statuses, [200])
        self.assertEqual(downstream.body, ["data: hello\\n\\n"])


class StreamingCommitmentTests(StreamingTestCase):
    def test_connection_failure_before_upstream_acceptance_may_fail_over(self):
        calls = []

        def dispatch(context):
            calls.append(context.target)
            if len(calls) == 1:
                return StreamingAttempt(accepted=False, failure=self.connection_failure())
            return StreamingAttempt(events=(StreamChunk("data: ok\\n\\n"),))

        result, downstream, _router = self.execute(
            self.plan(candidates=("zai/glm",)), dispatch
        )

        self.assertEqual(calls, ["azure/luna", "zai/glm"])
        self.assertTrue(result.success)
        self.assertEqual(downstream.statuses, [200])
        self.assertEqual(downstream.body, ["data: ok\\n\\n"])

    def test_failure_after_downstream_headers_does_not_fail_over(self):
        calls = []

        def stream():
            yield StreamChunk("data: first\\n\\n")
            raise TimeoutError("upstream timed out")

        def dispatch(context):
            calls.append(context.target)
            return StreamingAttempt(events=stream())

        result, downstream, _router = self.execute(self.plan(), dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(downstream.statuses, [200])
        self.assertEqual(downstream.body, ["data: first\\n\\n"])
        self.assertEqual(result.attempts[0]["commitment_state"], "client_body")

    def test_failure_after_first_byte_does_not_fail_over(self):
        calls = []

        def stream():
            yield StreamChunk("data: first-byte\n\n")
            raise TimeoutError("upstream failed after first byte")

        result, downstream, _router = self.execute(
            self.plan(),
            lambda context: calls.append(context.target) or StreamingAttempt(events=stream()),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(downstream.statuses, [200])
        self.assertEqual(downstream.body, ["data: first-byte\n\n"])

    def test_mid_sse_timeout_never_emits_second_status(self):
        def stream():
            yield StreamChunk("data: first\\n\\n")
            yield StreamChunk("data: second", complete=False)
            raise TimeoutError("mid-event timeout")

        result, downstream, _router = self.execute(
            self.plan(), lambda _context: StreamingAttempt(events=stream())
        )

        self.assertFalse(result.success)
        self.assertEqual(downstream.statuses, [200])
        self.assertEqual(len(downstream.statuses), 1)

    def test_partial_tool_call_output_is_never_replayed(self):
        calls = []

        def stream():
            yield StreamChunk("data: tool", complete=False, tool_output=True)
            raise TimeoutError("tool stream timeout")

        def dispatch(context):
            calls.append(context.target)
            return StreamingAttempt(events=stream())

        result, downstream, _router = self.execute(self.plan(), dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(downstream.statuses, [504])
        self.assertTrue(result.attempts[0]["tool_output_seen"])

    def test_accepted_200_then_timeout_is_ambiguous_and_not_replayed(self):
        calls = []

        def stream():
            if False:
                yield StreamChunk("unreachable")
            raise TimeoutError("accepted upstream then EOF")

        def dispatch(context):
            calls.append(context.target)
            return StreamingAttempt(events=stream(), accepted=True)

        result, downstream, _router = self.execute(self.plan(), dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertTrue(result.failure.ambiguous)
        self.assertEqual(downstream.statuses, [504])

    def test_client_disconnect_is_not_model_failure(self):
        class DisconnectingDownstream(RecordingDownstream):
            def write(self, _data):
                raise BrokenPipeError("client closed connection")

        downstream = DisconnectingDownstream()
        calls = []
        clock = FakeClock()
        allow = lambda _context: GateDecision.allow()
        router = FailoverRouter(
            RouterHooks(
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                readiness=allow,
                throttle=allow,
                fairness=allow,
            )
        )

        closed = []

        def stream():
            try:
                yield StreamChunk("data: ok\n\n")
            finally:
                closed.append(True)

        result = router.execute_streaming(
            self.plan(), {},
            lambda context: calls.append(context.target) or StreamingAttempt(events=stream()),
            downstream,
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertTrue(result.failure.client_disconnect)
        self.assertEqual(result.failure.scope, FailureScope.NONE)
        self.assertEqual(downstream.statuses, [200])
        self.assertEqual(closed, [True])


class StreamingStatusTests(StreamingTestCase):
    def test_non_2xx_status_is_classified_before_event_consumption(self):
        for status_code in (199, 302, 399):
            with self.subTest(status_code=status_code):
                events = ClosableEvents([StreamChunk("must not be relayed")])
                result, downstream, _router = self.execute(
                    self.plan(),
                    lambda _context: StreamingAttempt(
                        events=events,
                        status_code=status_code,
                    ),
                )

                self.assertFalse(result.success)
                self.assertEqual(result.status_code, status_code)
                self.assertEqual(result.failure.reason, FailureReason.UNKNOWN)
                self.assertEqual(downstream.statuses, [status_code])
                self.assertEqual(downstream.body, [])
                self.assertEqual(events.closed, 0)

    def test_body_forbidden_success_statuses_never_relay_events(self):
        for status_code in (204, 205):
            with self.subTest(status_code=status_code):
                events = ClosableEvents([StreamChunk("must not be relayed")])
                result, downstream, _router = self.execute(
                    self.plan(),
                    lambda _context: StreamingAttempt(
                        events=events,
                        status_code=status_code,
                    ),
                )

                self.assertTrue(result.success)
                self.assertEqual(result.status_code, status_code)
                self.assertEqual(downstream.statuses, [status_code])
                self.assertEqual(downstream.body, [])
                self.assertEqual(events.closed, 0)


class IdempotencyTests(StreamingTestCase):
    def contract(
        self,
        *,
        body_hash="body-a",
        adapter_idempotent=True,
        replay_domain="azure-replay",
        target_replay_domains=None,
    ):
        return ReplayContract(
            idempotency_key="request-key",
            body_hash=body_hash,
            principal_hash="principal-hash",
            adapter_idempotent=adapter_idempotent,
            replay_domain=replay_domain,
            target_replay_domains=target_replay_domains or {
                "azure/luna": "azure-replay",
                "azure/terra": "azure-replay",
            },
        )

    def test_ambiguous_timeout_defaults_to_no_replay(self):
        calls = []

        def dispatch(context):
            calls.append(context.target)
            return StreamingAttempt(events=iter(()), accepted=True)

        result, _downstream, _router = self.execute(self.plan(), dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertTrue(result.failure.ambiguous)

    def test_replay_requires_key_body_match_and_shared_domain(self):
        calls = []

        def dispatch(context):
            calls.append(context.target)
            if len(calls) == 1:
                return StreamingAttempt(events=iter(()), accepted=True)
            return StreamingAttempt(events=(StreamChunk("data: replayed\\n\\n"),))

        plan = self.plan(
            candidates=("azure/terra",),
            ambiguous_replay="require_idempotency_key",
        )
        result, downstream, _router = self.execute(
            plan,
            dispatch,
            replay=self.contract(),
            registry=IdempotencyRegistry(),
        )

        self.assertEqual(calls, ["azure/luna", "azure/terra"])
        self.assertTrue(result.success)
        self.assertEqual(downstream.body, ["data: replayed\\n\\n"])

        mismatch_calls = []
        registry = IdempotencyRegistry()
        self.execute(
            plan,
            lambda _context: StreamingAttempt(events=iter(()), accepted=True),
            replay=self.contract(body_hash="body-a"),
            registry=registry,
        )
        mismatch_result, _downstream, _router = self.execute(
            plan,
            lambda context: mismatch_calls.append(context.target) or StreamingAttempt(events=iter(()), accepted=True),
            replay=self.contract(body_hash="body-b"),
            registry=registry,
        )
        self.assertEqual(mismatch_calls, ["azure/luna"])
        self.assertTrue(mismatch_result.failure.ambiguous)

    def test_replay_rejected_after_output_or_tool_delta(self):
        calls = []

        def stream():
            yield StreamChunk("data: tool", complete=False, tool_output=True)
            raise TimeoutError("tool delta made replay unsafe")

        result, _downstream, _router = self.execute(
            self.plan(ambiguous_replay="require_idempotency_key"),
            lambda context: calls.append(context.target) or StreamingAttempt(events=stream()),
            replay=self.contract(),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertTrue(result.attempts[0]["tool_output_seen"])

    def test_cross_provider_routes_have_no_shared_replay_domain(self):
        calls = []
        plan = self.plan(
            candidates=("zai/glm",),
            ambiguous_replay="require_idempotency_key",
        )

        result, _downstream, _router = self.execute(
            plan,
            lambda context: calls.append(context.target) or StreamingAttempt(events=iter(()), accepted=True),
            replay=self.contract(),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertTrue(result.failure.ambiguous)

    def test_ambiguous_replay_without_explicit_domain_is_denied(self):
        calls = []
        plan = self.plan(candidates=("azure/terra",), ambiguous_replay="require_idempotency_key")
        contract = self.contract(replay_domain=None)

        result, _downstream, _router = self.execute(
            plan,
            lambda context: calls.append(context.target) or StreamingAttempt(events=iter(()), accepted=True),
            replay=contract,
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertTrue(result.failure.ambiguous)

    def test_ambiguous_replay_rejects_target_domain_mismatch(self):
        calls = []
        plan = self.plan(candidates=("azure/terra",), ambiguous_replay="require_idempotency_key")
        contract = self.contract(
            target_replay_domains={
                "azure/luna": "azure-replay",
                "azure/terra": "other-replay",
            }
        )

        result, _downstream, _router = self.execute(
            plan,
            lambda context: calls.append(context.target) or StreamingAttempt(events=iter(()), accepted=True),
            replay=contract,
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertTrue(result.failure.ambiguous)

    def test_partial_ordinary_buffered_text_can_replay_with_explicit_contract(self):
        calls = []
        plan = self.plan(candidates=("azure/terra",), ambiguous_replay="require_idempotency_key")

        def dispatch(context):
            calls.append(context.target)
            if len(calls) == 1:
                def partial():
                    yield StreamChunk("data: partial", complete=False)
                    raise TimeoutError("EOF before ordinary event completed")
                return StreamingAttempt(events=partial(), accepted=True)
            return StreamingAttempt(events=(StreamChunk("data: replayed\\n\\n"),))

        result, downstream, _router = self.execute(plan, dispatch, replay=self.contract())

        self.assertEqual(calls, ["azure/luna", "azure/terra"])
        self.assertTrue(result.success)
        self.assertEqual(downstream.body, ["data: replayed\\n\\n"])

    def test_registry_eviction_keeps_live_tombstone_until_ttl(self):
        clock = FakeClock()
        registry = IdempotencyRegistry(
            max_entries=1,
            replay_window_seconds=10.0,
            monotonic=clock.monotonic,
        )
        first = self.contract(body_hash="body-a")
        second = ReplayContract(
            idempotency_key="other-key",
            body_hash="body-b",
            principal_hash="principal-hash",
            adapter_idempotent=True,
            replay_domain="azure-replay",
            target_replay_domains={"azure/luna": "azure-replay"},
        )

        self.assertTrue(registry.bind(first))
        self.assertTrue(registry.bind(second))
        self.assertFalse(registry.bind(self.contract(body_hash="body-c")))
        clock.value = 10.1
        self.assertTrue(registry.bind(self.contract(body_hash="body-c")))

    def test_relay_closes_iterator_on_iterator_exception(self):
        events = ClosableEvents(
            [StreamChunk("data: first\\n\\n")],
            error=RuntimeError("upstream iterator failed"),
        )
        result, _downstream, _router = self.execute(
            self.plan(),
            lambda _context: StreamingAttempt(events=events),
        )

        self.assertFalse(result.success)
        self.assertEqual(events.closed, 1)

    def test_relay_closes_iterator_on_buffer_overflow(self):
        events = ClosableEvents([StreamChunk("overflow", complete=False)])
        downstream = RecordingDownstream()
        clock = FakeClock()
        router = FailoverRouter(
            RouterHooks(
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                readiness=lambda _context: GateDecision.allow(),
                throttle=lambda _context: GateDecision.allow(),
                fairness=lambda _context: GateDecision.allow(),
            )
        )
        result = router.execute_streaming(
            self.plan(),
            {},
            lambda _context: StreamingAttempt(events=events),
            downstream,
            max_buffer_bytes=1,
        )

        self.assertFalse(result.success)
        self.assertEqual(events.closed, 1)

    def test_relay_closes_iterator_on_normalization_exception(self):
        events = ClosableEvents([{"data": "bad", "complete": "not-a-bool"}])
        result, _downstream, _router = self.execute(
            self.plan(),
            lambda _context: StreamingAttempt(events=events),
        )

        self.assertFalse(result.success)
        self.assertEqual(events.closed, 1)

    def test_relay_closes_iterator_on_generic_send_exception(self):
        events = ClosableEvents([StreamChunk("data: send\\n\\n")])

        class FailingDownstream(RecordingDownstream):
            def write(self, _data):
                raise ValueError("downstream failed")

        downstream = FailingDownstream()
        clock = FakeClock()
        router = FailoverRouter(
            RouterHooks(
                monotonic=clock.monotonic,
                sleep=clock.sleep,
                readiness=lambda _context: GateDecision.allow(),
                throttle=lambda _context: GateDecision.allow(),
                fairness=lambda _context: GateDecision.allow(),
            )
        )
        result = router.execute_streaming(
            self.plan(),
            {},
            lambda _context: StreamingAttempt(events=events),
            downstream,
        )

        self.assertFalse(result.success)
        self.assertEqual(events.closed, 1)


if __name__ == "__main__":
    unittest.main()
