from dataclasses import dataclass
import unittest

from lmo.config import FailoverBackoff, FailoverCandidate, FailoverPolicy, ModelAlias
from lmo.failover import (
    classify_status_failure,
    derive_capability_requirements,
    plan_route,
)
from lmo.failover_router import (
    AttemptAccounting,
    AttemptContext,
    AttemptResult,
    FailoverRouter,
    GateDecision,
    RouterHooks,
)


@dataclass
class FakeClock:
    value: float = 0.0

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class RouterTestCase(unittest.TestCase):
    def _plan(
        self,
        *,
        candidates=("azure/terra",),
        max_attempts=3,
        deadline_ms=60_000,
        backoff=None,
        mode="active",
    ):
        policy = FailoverPolicy(
            mode=mode,
            candidates=tuple(
                FailoverCandidate(target, ("chat_completions",))
                for target in candidates
            ),
            max_attempts=max_attempts,
            overall_deadline_ms=deadline_ms,
            backoff=backoff or FailoverBackoff(jitter_fraction=0.0),
        )
        request = {"model": "citadel/luna", "messages": [{"role": "user", "content": "hi"}]}
        requirements = derive_capability_requirements("chat_completions", request)
        return plan_route(
            "citadel/luna",
            {
                "citadel/luna": ModelAlias(
                    id="citadel/luna",
                    target="azure/luna",
                    fail_closed=False,
                    failover=policy,
                )
            },
            "chat_completions",
            "trace-router",
            0.0,
            capability_requirements=requirements,
            candidate_capability_profiles={target: "exact_passthrough" for target in candidates},
            failure_domains={"azure/luna": "azure", **{target: target.split("/", 1)[0] for target in candidates}},
        )

    def _hooks(self, clock, accounting, *, readiness=None, throttle=None, fairness=None):
        allow = lambda _context: GateDecision.allow()
        return RouterHooks(
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            readiness=readiness or allow,
            throttle=throttle or allow,
            fairness=fairness or allow,
            accounting=accounting,
        )


class LegacyRoutingTests(RouterTestCase):
    def test_alias_without_policy_does_not_fail_over(self):
        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": ModelAlias("citadel/luna", "azure/luna", fail_closed=False)},
            "chat_completions",
            "trace-legacy",
            10.0,
        )
        calls = []

        def dispatch(context):
            calls.append(context.target)
            return {"ok": True}

        result = FailoverRouter(RouterHooks()).execute(plan, {}, dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(result.attempt_count, 1)
        self.assertEqual(result.failover_count, 0)

    def test_direct_model_id_does_not_fail_over(self):
        plan = plan_route("azure/luna", {}, "chat_completions", "trace-direct", 10.0)
        calls = []
        result = FailoverRouter(RouterHooks()).execute(
            plan,
            {},
            lambda context: calls.append(context.target) or {"ok": True},
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(result.attempt_count, 1)

    def test_legacy_none_return_is_supported_success(self):
        plan = plan_route("azure/luna", {}, "chat_completions", "trace-none", 10.0)

        result = FailoverRouter(RouterHooks()).execute(plan, {}, lambda _context: None)

        self.assertTrue(result.success)
        self.assertIsNone(result.response)
        self.assertEqual(result.attempt_count, 1)

    def test_observe_mode_dispatches_primary_only(self):
        clock = FakeClock()
        plan = self._plan(mode="observe")
        calls = []
        result = FailoverRouter(self._hooks(clock, AttemptAccounting())).execute(
            plan,
            {},
            lambda context: calls.append(context.target) or {"ok": True},
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(len(result.skipped_candidates), 0)
        self.assertTrue(result.observed_candidates)

    def test_observe_success_without_status_preserves_none(self):
        clock = FakeClock()
        result = FailoverRouter(self._hooks(clock, AttemptAccounting())).execute(
            self._plan(mode="observe"), {}, lambda _context: {"ok": True}
        )

        self.assertIsNone(result.status_code)


class RetryRoutingTests(RouterTestCase):
    def test_429_fails_over_once_within_budget(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        events = []
        plan = self._plan()

        def dispatch(context):
            events.append(("dispatch", context.target, accounting.active_for(context.target)))
            if context.target == "azure/luna":
                return AttemptResult(failure=classify_status_failure(429, retry_after_ms=10))
            return AttemptResult(response={"model": "azure/terra"})

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual([item[1] for item in events if item[0] == "dispatch"], ["azure/luna", "azure/terra"])
        self.assertEqual(events[0][2], 1)
        self.assertEqual(events[1][2], 1)
        self.assertEqual(result.attempt_count, 2)
        self.assertEqual(result.failover_count, 1)
        self.assertEqual(result.final_model, "azure/terra")
        self.assertEqual(result.trace_id, "trace-router")
        self.assertEqual(accounting.active_total, 0)

    def test_retry_after_is_capped_by_backoff_and_deadline(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        sleeps = []
        plan = self._plan(
            deadline_ms=2_500,
            backoff=FailoverBackoff(initial_ms=100, max_ms=500, multiplier=2.0, jitter_fraction=0.0),
        )

        def dispatch(context):
            if context.target == "azure/luna":
                return AttemptResult(failure=classify_status_failure(429, retry_after_ms=10_000))
            return {"ok": True}

        hooks = self._hooks(clock, accounting)
        hooks.sleep = lambda seconds: sleeps.append(seconds) or clock.sleep(seconds)
        result = FailoverRouter(hooks).execute(plan, {}, dispatch)

        self.assertEqual(sleeps, [0.5])
        self.assertTrue(result.success)
        self.assertLessEqual(clock.value, 1.5)

    def test_max_attempts_counts_actual_dispatches(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(
            candidates=("azure/terra", "zai/glm", "ollama/sol"),
            max_attempts=2,
        )
        calls = []

        def dispatch(context):
            calls.append(context.target)
            return AttemptResult(failure=classify_status_failure(500))

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(calls, ["azure/luna", "azure/terra"])
        self.assertEqual(result.attempt_count, 2)
        self.assertFalse(result.success)

    def test_budget_exhaustion_does_not_advance_failover_count(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",), max_attempts=1)
        calls = []

        result = FailoverRouter(self._hooks(clock, accounting)).execute(
            plan,
            {},
            lambda context: calls.append(context.target)
            or AttemptResult(failure=classify_status_failure(500)),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(result.attempt_count, 1)
        self.assertEqual(result.failover_count, 0)

    def test_endpoint_failure_skips_same_domain_before_next_dispatch(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra", "zai/glm"))
        calls = []

        def dispatch(context):
            calls.append(context.target)
            if context.target == "azure/luna":
                return AttemptResult(failure=classify_status_failure(503))
            return {"ok": True}

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(calls, ["azure/luna", "zai/glm"])
        self.assertEqual(result.skipped_candidates[0]["reason"], "same_failure_domain")
        self.assertEqual(result.failover_count, 2)
        self.assertTrue(result.success)


class TerminalFailureTests(RouterTestCase):
    def test_400_does_not_fail_over(self):
        self._assert_terminal(400)

    def test_401_does_not_fail_over(self):
        self._assert_terminal(401)

    def test_403_does_not_fail_over(self):
        self._assert_terminal(403)

    def test_content_filter_does_not_fail_over(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan()
        failure = classify_status_failure(400)
        failure = failure.__class__(
            reason="content_filter",
            scope="request",
            retryable=False,
            status_code=400,
            safety_denial=True,
        )
        calls = []
        result = FailoverRouter(self._hooks(clock, accounting)).execute(
            plan,
            {},
            lambda context: calls.append(context.target) or AttemptResult(failure=failure),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)

    def _assert_terminal(self, status):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan()
        calls = []
        result = FailoverRouter(self._hooks(clock, accounting)).execute(
            plan,
            {},
            lambda context: calls.append(context.target)
            or AttemptResult(failure=classify_status_failure(status)),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(result.status_code, status)


class DeadlineTests(RouterTestCase):
    def test_deadline_exhaustion_prevents_next_dispatch(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(deadline_ms=1_000)
        calls = []
        result = FailoverRouter(self._hooks(clock, accounting)).execute(
            plan,
            {},
            lambda context: calls.append(context.target)
            or AttemptResult(failure=classify_status_failure(429)),
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(result.status_code, 504)
        self.assertEqual(result.failure.reason.value, "timeout")

    def test_backoff_never_exceeds_configured_cap(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        sleeps = []
        plan = self._plan(
            candidates=("azure/terra", "zai/glm"),
            backoff=FailoverBackoff(initial_ms=100, max_ms=250, multiplier=3.0, jitter_fraction=0.0),
        )

        def dispatch(context):
            return AttemptResult(failure=classify_status_failure(500)) if context.target != "zai/glm" else {"ok": True}

        hooks = self._hooks(clock, accounting)
        hooks.sleep = lambda seconds: sleeps.append(seconds) or clock.sleep(seconds)
        result = FailoverRouter(hooks).execute(plan, {}, dispatch)

        self.assertEqual(sleeps, [0.1, 0.25])
        self.assertTrue(result.success)

    def test_dispatch_timeout_is_capped_by_remaining_precommit_deadline(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(deadline_ms=2_000)
        timeouts = []

        def dispatch(context):
            timeouts.append(context.timeout_seconds)
            if len(timeouts) == 1:
                clock.value += 0.25
                return AttemptResult(failure=classify_status_failure(500))
            return {"ok": True}

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(len(timeouts), 2)
        self.assertLessEqual(timeouts[0], 2.0)
        self.assertLessEqual(timeouts[1], 1.75)
        self.assertTrue(result.success)


class AttemptAccountingTests(RouterTestCase):
    def test_primary_counter_released_before_secondary(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        observed = []
        plan = self._plan()

        def dispatch(context):
            observed.append((context.target, accounting.active_for("azure/luna")))
            if context.target == "azure/luna":
                return AttemptResult(failure=classify_status_failure(429))
            return {"ok": True}

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(observed, [("azure/luna", 1), ("azure/terra", 0)])
        self.assertTrue(result.success)
        self.assertEqual(accounting.active_total, 0)

    def test_secondary_throttle_is_honored(self):
        self._assert_secondary_gate("throttle", "route_throttled")

    def test_secondary_fairness_is_honored(self):
        self._assert_secondary_gate("fairness", "route_fairness_denied")

    def test_secondary_readiness_is_fail_closed(self):
        self._assert_secondary_gate("readiness", "not_ready")

    def test_gate_reason_is_bounded_and_trace_fields_are_redacted(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",))
        raw_reason = "token=sk-live-secret path=/srv/account-123"

        def throttle(context):
            if context.primary:
                return GateDecision.allow()
            return GateDecision(False, raw_reason, retry_after_ms=300)

        result = FailoverRouter(
            self._hooks(clock, accounting, throttle=throttle)
        ).execute(
            plan,
            {},
            lambda context: AttemptResult(
                failure=classify_status_failure(429, retry_after_ms=900)
            )
            if context.primary
            else {"ok": True},
        )
        serialized = repr(result.to_dict())

        self.assertEqual(result.skipped_candidates[0]["reason"], "route_throttled")
        self.assertNotIn(raw_reason, serialized)
        self.assertNotIn("account_id", result.to_dict())
        self.assertNotIn("failure_domain", result.to_dict())
        self.assertNotIn("account_id", result.to_dict()["attempts"][0])
        self.assertNotIn("failure_domain", result.to_dict()["attempts"][0])

    def test_trace_records_hash_sensitive_identifiers_only(self):
        context = AttemptContext(
            trace_id="trace",
            requested_model="citadel/luna",
            target="azure/luna",
            request={},
            ordinal=1,
            failover_count=0,
            deadline_at_monotonic=None,
            timeout_seconds=None,
            account_id="account-123",
            failure_domain="domain-secret",
        )
        record = FailoverRouter(RouterHooks())._attempt_record(
            context,
            0.0,
            AttemptResult(response={"ok": True}),
            dispatched=True,
        )

        self.assertNotIn("account_id", record)
        self.assertNotIn("failure_domain", record)
        self.assertEqual(record["account_hash"], FailoverRouter._hash_identifier("account-123"))
        self.assertEqual(record["failure_domain_hash"], FailoverRouter._hash_identifier("domain-secret"))

    def test_all_rate_limits_return_429_with_minimum_retry_after(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",))

        def throttle(context):
            if context.primary:
                return GateDecision.allow()
            return GateDecision(False, "route_throttled", retry_after_ms=300)

        result = FailoverRouter(
            self._hooks(clock, accounting, throttle=throttle)
        ).execute(
            plan,
            {},
            lambda context: AttemptResult(
                failure=classify_status_failure(429, retry_after_ms=900)
            )
            if context.primary
            else {"ok": True},
        )

        self.assertFalse(result.success)
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.failure.reason.value, "rate_limit")
        self.assertEqual(result.failure.retry_after_ms, 300)

    def test_missing_secondary_gates_fail_closed(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan()
        calls = []
        hooks = RouterHooks(
            accounting=accounting,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        result = FailoverRouter(hooks).execute(
            plan,
            {},
            lambda context: calls.append(context.target)
            or AttemptResult(failure=classify_status_failure(429))
            if context.target == "azure/luna"
            else {"ok": True},
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertEqual(result.skipped_candidates[0]["reason"], "not_ready")
        self.assertFalse(result.success)

    def test_attempt_leases_release_on_exception(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan()

        def dispatch(_context):
            raise RuntimeError("untyped upstream failure")

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertFalse(result.success)
        self.assertEqual(result.attempt_count, 1)
        self.assertEqual(accounting.active_total, 0)
        self.assertEqual(accounting.release_count, 1)

    def test_invalid_exception_classification_is_terminal_unknown(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",))
        calls = []

        def dispatch(context):
            calls.append(context.target)
            error = RuntimeError("upstream failed")
            error.classification = "not-a-failure-class"
            raise error

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(result.failure.reason.value, "unknown")
        self.assertEqual(result.attempt_count, 1)

    def test_exception_ok_mapping_is_terminal_unknown(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",))
        calls = []

        def dispatch(context):
            calls.append(context.target)
            error = RuntimeError("upstream failed")
            error.classification = {"ok": True}
            raise error

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(result.failure.reason.value, "unknown")

    def test_denied_or_malformed_acquire_attempt_mapping_releases_lease(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=())
        calls = []
        hooks = self._hooks(clock, accounting)
        for raw in (
            {"allowed": False, "lease": "L"},
            {"allowed": "false", "lease": "L"},
            {"lease": "L"},
        ):
            with self.subTest(raw=raw):
                released = []
                hooks.acquire_attempt = lambda _context, raw=raw: raw
                hooks.release_attempt = lambda lease, _context, released=released: released.append(lease)
                result = FailoverRouter(hooks).execute(
                    plan,
                    {},
                    lambda context: calls.append(context.target) or {"ok": True},
                )

                self.assertEqual(calls, [])
                self.assertFalse(result.success)
                self.assertEqual(released, ["L"])

    def test_malformed_gate_mapping_releases_lease_via_route_gate_hook(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",))
        released = []

        def readiness(context):
            if context.primary:
                return GateDecision.allow()
            return {"allowed": "true", "lease": "route-lease"}

        hooks = self._hooks(clock, accounting, readiness=readiness)
        hooks.release_lease = lambda lease, _context: released.append(lease)
        result = FailoverRouter(hooks).execute(
            plan,
            {},
            lambda context: AttemptResult(
                failure=classify_status_failure(429)
            )
            if context.primary
            else {"ok": True},
        )

        self.assertEqual(released, ["route-lease"])
        self.assertFalse(result.success)

    def test_denied_acquire_attempt_decision_releases_lease_via_attempt_hook(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=())
        released = []
        hooks = self._hooks(clock, accounting)
        hooks.acquire_attempt = lambda _context: GateDecision(
            False, "account_capacity_exhausted", lease="attempt-lease"
        )
        hooks.release_attempt = lambda lease, _context: released.append(lease)

        result = FailoverRouter(hooks).execute(plan, {}, lambda _context: {"ok": True})

        self.assertEqual(released, ["attempt-lease"])
        self.assertFalse(result.success)

    def test_mapping_committed_is_propagated_and_blocks_replay(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(candidates=("azure/terra",))
        calls = []

        def dispatch(context):
            calls.append(context.target)
            return {"status_code": 500, "committed": True}

        result = FailoverRouter(self._hooks(clock, accounting)).execute(plan, {}, dispatch)

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(result.attempts[0]["commitment_state"], "client_headers")

    def test_mapping_branches_validate_and_preserve_committed(self):
        failure = classify_status_failure(500)
        mappings = (
            {"failure": failure, "committed": True},
            {"status_code": 500, "committed": True},
            {"status_code": 200, "committed": True},
            {"ok": False, "committed": True},
            {"response": {"ok": True}, "committed": True},
        )

        for raw in mappings:
            with self.subTest(raw=raw):
                result = FailoverRouter._normalize_result(raw)
                self.assertIsInstance(result, AttemptResult)
                self.assertTrue(result.committed)

        malformed = FailoverRouter._normalize_result(
            {"status_code": 500, "committed": "yes"}
        )
        self.assertEqual(malformed.failure.reason.value, "unknown")

    def test_gate_leases_release_after_dispatch_exception(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan()
        released = []

        def gate(name):
            return lambda _context: GateDecision.allow(
                lease=lambda: released.append(name)
            )

        hooks = self._hooks(clock, accounting)
        hooks.readiness = gate("readiness")
        hooks.throttle = gate("throttle")
        hooks.fairness = gate("fairness")
        result = FailoverRouter(hooks).execute(
            plan,
            {},
            lambda _context: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        self.assertFalse(result.success)
        self.assertEqual(released, ["fairness", "throttle", "readiness"])
        self.assertEqual(accounting.active_total, 0)

    def test_secondary_gates_are_acquired_after_backoff(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(
            candidates=("azure/terra",),
            deadline_ms=2_000,
            backoff=FailoverBackoff(
                initial_ms=500,
                max_ms=500,
                multiplier=1.0,
                jitter_fraction=0.0,
            ),
        )
        events = []

        def gate(name):
            def callback(context):
                if not context.primary:
                    events.append(name)
                return GateDecision.allow(lease=lambda: None)

            return callback

        hooks = self._hooks(clock, accounting)
        hooks.readiness = gate("readiness")
        hooks.throttle = gate("throttle")
        hooks.fairness = gate("fairness")
        sleeps = []
        hooks.sleep = lambda seconds: sleeps.append(seconds) or clock.sleep(seconds)

        def dispatch(context):
            if context.primary:
                clock.value = 0.7
                return AttemptResult(failure=classify_status_failure(500))
            return {"ok": True}

        result = FailoverRouter(hooks).execute(plan, {}, dispatch)

        self.assertEqual(sleeps, [])
        self.assertEqual(events, [])
        self.assertEqual(accounting.active_total, 0)
        self.assertEqual(result.status_code, 504)

    def test_secondary_gate_leases_release_when_deadline_expires_after_acquisition(self):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan(
            candidates=("azure/terra",),
            deadline_ms=2_000,
            backoff=FailoverBackoff(
                initial_ms=50,
                max_ms=50,
                multiplier=1.0,
                jitter_fraction=0.0,
            ),
        )
        released = []

        def gate(name):
            def callback(context):
                if context.primary:
                    return GateDecision.allow()
                if name == "fairness":
                    clock.value += 0.2
                return GateDecision.allow(lease=lambda: released.append(name))

            return callback

        hooks = self._hooks(clock, accounting)
        hooks.readiness = gate("readiness")
        hooks.throttle = gate("throttle")
        hooks.fairness = gate("fairness")

        def dispatch(context):
            if context.primary:
                clock.value = 0.95
                return AttemptResult(failure=classify_status_failure(500))
            return {"ok": True}

        result = FailoverRouter(hooks).execute(plan, {}, dispatch)

        self.assertFalse(result.success)
        self.assertEqual(released, ["fairness", "throttle", "readiness"])
        self.assertEqual(accounting.active_total, 0)

    def _assert_secondary_gate(self, gate_name, reason):
        clock = FakeClock()
        accounting = AttemptAccounting()
        plan = self._plan()
        calls = []

        def denied(context):
            if context.target == "azure/terra":
                return GateDecision(False, reason)
            return GateDecision.allow()

        kwargs = {gate_name: denied}
        result = FailoverRouter(self._hooks(clock, accounting, **kwargs)).execute(
            plan,
            {},
            lambda context: calls.append(context.target)
            or AttemptResult(failure=classify_status_failure(429))
            if context.target == "azure/luna"
            else {"ok": True},
        )

        self.assertEqual(calls, ["azure/luna"])
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_candidates[0]["reason"], reason)
        self.assertEqual(accounting.active_total, 0)


if __name__ == "__main__":
    unittest.main()
