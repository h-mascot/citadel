from dataclasses import dataclass
import unittest

from lmo.failover import FailureClass, FailureReason, classify_status_failure
from lmo.failover_observability import BoundedMetrics, RoutingTrace, TraceCollector
from lmo.failover_router import AttemptResult, FailoverRouter

from tests.test_failover_router import RouterTestCase


class TraceTests(RouterTestCase):
    def test_stable_trace_id_and_ordered_attempt_history(self):
        clock = self._clock = type("Clock", (), {"value": 0.0})()
        clock.monotonic = lambda: clock.value
        clock.sleep = lambda seconds: setattr(clock, "value", clock.value + seconds)
        collector = TraceCollector()
        hooks = self._hooks(clock, self._accounting())
        hooks.observability = collector
        plan = self._plan(candidates=("azure/terra",))

        result = FailoverRouter(hooks).execute(
            plan,
            {"messages": [{"role": "user", "content": "do not trace this"}]},
            lambda context: AttemptResult(failure=classify_status_failure(500))
            if context.primary
            else AttemptResult(response={"ok": True}),
        )

        self.assertEqual(result.trace_id, "trace-router")
        self.assertEqual(result.trace["trace_id"], "trace-router")
        self.assertEqual([a["ordinal"] for a in result.trace["attempts"]], [1, 2])
        self.assertEqual(collector.traces[-1]["trace_id"], "trace-router")

    def test_final_model_and_failover_headers(self):
        clock = self._clock_type()()
        collector = TraceCollector()
        hooks = self._hooks(clock, self._accounting())
        hooks.observability = collector
        result = FailoverRouter(hooks).execute(
            self._plan(),
            {},
            lambda context: AttemptResult(failure=classify_status_failure(429))
            if context.primary
            else {"ok": True},
        )

        self.assertEqual(result.headers["X-Citadel-Trace-Id"], result.trace_id)
        self.assertEqual(result.headers["X-Citadel-Final-Model"], "azure/terra")
        self.assertEqual(result.headers["X-Citadel-Failover-Count"], "1")
        self.assertEqual(result.trace["final_model"], "azure/terra")
        self.assertEqual(result.trace["failover_count"], 1)

    def test_skipped_candidate_reasons_are_recorded(self):
        clock = self._clock_type()()
        collector = TraceCollector()
        def throttle(context):
            if context.primary:
                return __import__("lmo.failover_router", fromlist=["GateDecision"]).GateDecision.allow()
            return __import__("lmo.failover_router", fromlist=["GateDecision"]).GateDecision(
                False, "route_throttled"
            )

        hooks = self._hooks(clock, self._accounting(), throttle=throttle)
        hooks.observability = collector
        plan = self._plan(candidates=("azure/terra", "zai/glm"))
        result = FailoverRouter(hooks).execute(
            plan,
            {},
            lambda context: AttemptResult(failure=classify_status_failure(500)),
        )

        self.assertTrue(result.skipped_candidates)
        self.assertEqual(result.trace["skipped_candidates"][0]["reason"], "route_throttled")
        self.assertEqual(
            result.trace["skipped_candidates"][0]["model"], "terra"
        )

    def test_account_endpoint_and_conversation_identifiers_are_hash_only(self):
        trace = RoutingTrace("trace", "citadel/luna", api_kind="responses")
        trace.add_attempt(
            {
                "ordinal": 1,
                "target_model": "openai/luna",
                "provider_kind": "openai-account-prod",
                "account_id": "acct-secret",
                "failure_domain": "https://private.example/zone-a",
                "idempotency_key": "idem-secret",
                "conversation_id": "conversation-secret",
                "prompt": "never record this",
                "outcome": "success",
            }
        )
        payload = trace.finalize(final_model="openai/luna", final_reason="success")
        serialized = repr(payload)

        for secret in (
            "openai-account-prod",
            "acct-secret",
            "https://private.example/zone-a",
            "idem-secret",
            "conversation-secret",
            "never record this",
        ):
            self.assertNotIn(secret, serialized)
        attempt = payload["attempts"][0]
        self.assertTrue(attempt["provider_kind"].startswith("h:"))
        self.assertTrue(attempt["account_hash"].startswith("h:"))
        self.assertTrue(attempt["failure_domain_hash"].startswith("h:"))
        self.assertTrue(attempt["idempotency_key_hash"].startswith("h:"))

    def test_exhaustion_is_structured_and_bounded(self):
        clock = self._clock_type()()
        hooks = self._hooks(clock, self._accounting())
        result = FailoverRouter(hooks).execute(
            self._plan(candidates=("azure/terra",)),
            {},
            lambda _context: AttemptResult(failure=classify_status_failure(500)),
        )

        self.assertEqual(result.outcome, "exhausted")
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.response["error"]["type"], "citadel_routing_exhausted")
        self.assertEqual(result.response["error"]["code"], "all_candidates_exhausted")
        self.assertEqual(result.response["error"]["trace_id"], result.trace_id)
        self.assertLessEqual(len(result.response["error"]["candidates"]), 256)

    def test_observability_hook_errors_cannot_change_routing(self):
        clock = self._clock_type()()
        hooks = self._hooks(clock, self._accounting())

        class Broken:
            def record(self, _trace):
                raise RuntimeError("observability down")

        hooks.observability = Broken()
        result = FailoverRouter(hooks).execute(
            self._plan(), {}, lambda _context: {"ok": True}
        )
        self.assertTrue(result.success)
        self.assertEqual(result.final_model, "azure/luna")

    def test_client_disconnect_is_not_a_model_failure(self):
        clock = self._clock_type()()
        hooks = self._hooks(clock, self._accounting())
        result = FailoverRouter(hooks).execute(
            self._plan(), {}, lambda _context: AttemptResult(
                failure=FailureClass(
                    reason=FailureReason.CLIENT_DISCONNECT,
                    client_disconnect=True,
                )
            )
        )
        attempt = result.trace["attempts"][0]
        self.assertTrue(attempt["client_disconnected"])
        self.assertFalse(attempt["retryable"])
        self.assertEqual(result.outcome, "terminal")

    def test_bounded_metrics_hash_identifiers_and_limit_series(self):
        metrics = BoundedMetrics(max_series=2)
        for account in ("acct-secret", "acct-two", "acct-three"):
            metrics.increment(
                "citadel_route_attempts_total",
                {"api": "responses", "account_id": account, "model": "m" * 500},
            )
        snapshot = metrics.snapshot()
        serialized = repr(snapshot)
        self.assertNotIn("acct-secret", serialized)
        self.assertLessEqual(len(snapshot["citadel_route_attempts_total"]), 2)
        for key in snapshot["citadel_route_attempts_total"]:
            self.assertLessEqual(len(key), 512)


class _Helpers:
    pass


def _clock_type():
    @dataclass
    class Clock:
        value: float = 0.0

        def monotonic(self):
            return self.value

        def sleep(self, seconds):
            self.value += seconds

    return Clock


def _accounting():
    from lmo.failover_router import AttemptAccounting

    return AttemptAccounting()


RouterTestCase._clock_type = staticmethod(_clock_type)
RouterTestCase._accounting = staticmethod(_accounting)


if __name__ == "__main__":
    unittest.main()
