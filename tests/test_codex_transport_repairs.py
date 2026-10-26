"""Regressions for the EntityBuilder transport review, using isolated fakes/pipes."""
import unittest
from unittest.mock import patch

from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_provider import AuthenticationProviderFailure, CodexProviderAdapter, ProviderState
from lmo.codex_runtime import PooledCodexAdapter
from test_codex_provider import FakeTransport
from test_codex_pool_adapter import Adapter, resources
from types import SimpleNamespace


class QuotaAndAuthenticationTests(unittest.TestCase):
    def test_quota_windows_denial_and_recovery_point(self):
        cases = [
            ({}, None, None),
            ({"primary": {"usedPercent": 10, "resetsAt": 100}}, .9, 100),
            ({"primary": {"usedPercent": 10, "resetsAt": 100}, "secondary": {"usedPercent": 100, "resetsAt": 900}}, 0, 900),
            ({"primary": {"usedPercent": 100, "resetsAt": 900}, "secondary": {"usedPercent": 10, "resetsAt": 100}}, 0, 900),
            ({"primary": {"usedPercent": 100, "resetsAt": 100}, "secondary": {"usedPercent": 100, "resetsAt": 900}}, 0, 900),
            ({"primary": {"usedPercent": 100}, "secondary": {"usedPercent": 100, "resetsAt": 900}}, 0, None),
            ({"ordinaryUsageAllowed": False}, 0, None),
            ({"primary": {"usedPercent": 10, "resetsAt": 100}, "secondary": {"usedPercent": 20, "resetsAt": 900}, "ordinaryUsageAllowed": False}, 0, 900),
            ({"primary": {"usedPercent": 10}, "secondary": None, "ordinaryUsageAllowed": True}, .9, None),
        ]
        for snapshot, remaining, reset in cases:
            with self.subTest(snapshot=snapshot):
                class Limits(FakeTransport):
                    def request(self, method, params):
                        if method == "account/rateLimits/read":
                            return {"rateLimits": snapshot}
                        return super().request(method, params)
                limits = CodexProviderAdapter(Limits()).read_limits()
                self.assertEqual(limits.remaining_fraction, remaining)
                self.assertEqual(limits.reset_at, reset)

    def test_blocked_account_skipped_until_reset_and_revalidated(self):
        model = "gpt-5.6-luna"
        class Limited(Adapter):
            def read_limits(self):
                return ProviderState(True, remaining_fraction=0, reset_at=900)
        pool = AccountPool("pool", "g", [AccountProfile("a", "g", priority=1), AccountProfile("b", "g", priority=2)])
        first, second = Limited("a"), Adapter("b")
        pooled = PooledCodexAdapter(SimpleNamespace(upstream_model=model), pool, {"a": resources("a", first), "b": resources("b", second)})
        with patch("lmo.codex_accounts.time.time", return_value=100):
            self.assertEqual(pooled.chat_completions({"messages": []})["name"], "b")
            self.assertFalse(pool._refresh_due(pool.get("a"), 1000))
        with patch("lmo.codex_accounts.time.time", return_value=900):
            self.assertTrue(pool._refresh_due(pool.get("a"), 1000))
            # Reset alone does not make the account eligible.
            self.assertEqual([p.profile_id for p in pool.eligible(model)], ["b"])
            self.assertTrue(pool.refresh("a", lambda _: {"state": "healthy", "quota": QuotaSnapshot(.9)}))
        self.assertEqual(pool.select(model, "trace").profile_id, "a")
        self.assertEqual(first.calls, 0)
        self.assertTrue(all(p.active_turns == 0 for p in pool.profiles))

    def test_structured_auth_rejections_are_typed(self):
        for error in ({"code": "unauthorized"}, {"data": {"code": "invalid_grant"}}, {"httpStatusCode": 401}, {"code": "token_revoked"}):
            class Rejected(FakeTransport):
                def request(self, method, params):
                    if method == "account/read":
                        return {"error": error}
                    return super().request(method, params)
            with self.subTest(error=error), self.assertRaises(AuthenticationProviderFailure):
                CodexProviderAdapter(Rejected()).read_account_state()

    def test_auth_failure_removes_account_without_replaying_request(self):
        for stream in (False, True):
            class Rejected(Adapter):
                def chat_completions(self, request, *, stream=False):
                    self.calls += 1
                    if stream:
                        def events():
                            raise AuthenticationProviderFailure()
                            yield
                        return events()
                    raise AuthenticationProviderFailure()
            pool = AccountPool("pool", "g", [AccountProfile("a", "g", priority=1), AccountProfile("b", "g", priority=2)])
            first, second = Rejected("a"), Adapter("b")
            pooled = PooledCodexAdapter(SimpleNamespace(upstream_model="gpt-5.6-luna"), pool, {"a": resources("a", first), "b": resources("b", second)})
            with self.subTest(stream=stream), self.assertRaises(AuthenticationProviderFailure):
                result = pooled.chat_completions({"messages": []}, stream=stream)
                if stream:
                    list(result)
            self.assertEqual(pool.get("a").state, AccountState.AUTH_ERROR)
            self.assertEqual(second.calls, 0)
            self.assertEqual(pooled.chat_completions({"messages": []})["name"], "b")
            self.assertEqual(first.calls, 1)
            self.assertTrue(all(p.active_turns == 0 for p in pool.profiles))


class AdmissionAndWriteTests(unittest.TestCase):
    def test_refresh_follower_leaves_time_for_healthy_profile(self):
        import test_codex_pool_failover as fixtures
        fixtures.ORDER.clear()
        fixtures.CLOCK[0] = 1000.0
        pool, adapters, pooled = fixtures.PoolFailoverTests().build()
        class FollowerEvent:
            timeout = None
            def wait(self, timeout):
                self.timeout = timeout
                fixtures.CLOCK[0] += timeout
                return False
        event = FollowerEvent()
        pool._refreshing["personal"] = event
        with patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: fixtures.CLOCK[0]):
            response = pooled.chat_completions({"messages": []})
        self.assertEqual(response["account"], "herald")
        self.assertEqual(event.timeout, pooled.METADATA_SLICE_SECONDS)
        self.assertLess(fixtures.CLOCK[0] - 1000, pooled.CAPACITY_WAIT_SECONDS)
        self.assertEqual(adapters["personal"].budgets, [])
        self.assertTrue(all(p.active_turns == 0 for p in pool.profiles))

    def test_blocked_stdin_request_notification_and_denial_obey_deadline(self):
        import tempfile, time
        from pathlib import Path
        import test_codex_transport as fixtures
        from lmo.codex_provider import ProtocolError
        for operation in ("request", "notify", "denial"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                transport = fixtures.CodexTransportSecurityTests()._transport(Path(directory), "import time\ntime.sleep(30)\n")
                child = transport._ensure_process()
                started = time.monotonic()
                deadline = started + .05
                try:
                    with self.assertRaises(ProtocolError):
                        if operation == "request":
                            transport.request("turn/start", {"threadId": "t", "input": "x" * 2_000_000}, deadline=deadline)
                        elif operation == "notify":
                            transport.notify("initialized", {"data": "x" * 2_000_000}, deadline=deadline)
                        else:
                            transport._deny_server_request(child, "x" * 2_000_000, deadline=deadline)
                finally:
                    transport.close(deadline=deadline)
                self.assertLess(time.monotonic() - started, .6)
                self.assertIsNotNone(child.poll())
                self.assertIsNone(transport._process)


class TerminalValidationTests(unittest.TestCase):
    def test_failed_interrupted_unknown_and_error_terminals_never_succeed(self):
        from lmo.codex_provider import CodexProviderError
        cases = [
            {"status": "failed", "error": {"codexErrorInfo": "contextWindowExceeded"}},
            {"status": "failed"}, {"status": "interrupted"}, {"status": "unknown"},
            {}, {"status": "completed", "error": {"codexErrorInfo": "futureErrorVariant"}},
        ]
        for stream in (False, True):
            for turn in cases:
                with self.subTest(stream=stream, turn=turn):
                    event = {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1", **turn}}}
                    adapter = CodexProviderAdapter(FakeTransport([event]))
                    with self.assertRaises(CodexProviderError) as raised:
                        result = adapter.chat_completions({"model": "m", "messages": []}, stream=stream)
                        if stream:
                            list(result)
                    self.assertTrue(raised.exception.accepted)
                    self.assertFalse(adapter._active_turn_lock.locked())

    def test_terminal_error_after_output_is_failure_and_releases_lease(self):
        from lmo.codex_provider import AmbiguousProviderFailure
        events = [{"type": "item.agent_message.delta", "delta": "partial"}, {"method": "turn/completed", "params": {"turn": {"status": "interrupted"}}}]
        for stream in (False, True):
            adapter = CodexProviderAdapter(FakeTransport(events))
            with self.subTest(stream=stream), self.assertRaises(AmbiguousProviderFailure):
                result = adapter.chat_completions({"model": "m", "messages": []}, stream=stream)
                if stream:
                    self.assertEqual(next(result)["choices"][0]["delta"]["content"], "partial")
                    next(result)
            self.assertFalse(adapter._active_turn_lock.locked())


class StreamingHTTPTests(unittest.TestCase):
    def _run_proxy(self, events, *, disconnect=False, streaming=True):
        import io
        from unittest.mock import Mock
        from lmo.server import LMOHandler
        from lmo.config import Policy
        from lmo.failover_policy import PrincipalContext
        from test_codex_authorization_http import Resolver
        handler = object.__new__(LMOHandler)
        statuses, traces = [], []
        class BrokenWriter(io.BytesIO):
            def write(self, value):
                raise BrokenPipeError()
        handler.wfile = BrokenWriter() if disconnect else io.BytesIO()
        handler.headers = {}
        handler.send_response = statuses.append
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        handler._read_body = lambda: {"model": "alias", "messages": [], "stream": streaming}
        handler._trace_context = lambda *args: {"trace_id": "trace-test"}
        handler._save_trace = lambda trace: traces.append(dict(trace))
        record = {"id": "route/model", "route_model": "m", "provider": "openai-codex", "routeable": True}
        handler._resolve_public_model = lambda _: (record, None)
        handler._policy_for = lambda _: Policy()
        handler._endpoint_for = lambda _: None
        handler._try_begin_request_guarded = lambda *args: {"ok": True}
        store = Mock()
        store.evaluate_throttle_gate.return_value = {}
        store.get_model.return_value = {}
        provider = CodexProviderAdapter(FakeTransport(events))
        pool = AccountPool("pool", "g", [AccountProfile("a", "g", entitled_models=frozenset({"m"}))])
        pooled = PooledCodexAdapter(SimpleNamespace(upstream_model="m"), pool, {"a": resources("a", provider)})
        config = SimpleNamespace(concurrency_floor=1, storm_429_threshold=10, storm_cooldown_seconds=1, storm_429_window_seconds=1, trace_payload_hashes=False)
        decision = SimpleNamespace(action="off", blocked=False, trace_fields=lambda: {})
        handler.server = SimpleNamespace(config=config, store=store, proxy_timeout=3900, http_failover=SimpleNamespace(evaluate=lambda *a, **k: decision), codex_adapters={"route/model": pooled}, codex_route_groups={"route/model": "g"}, principal_resolver=Resolver(PrincipalContext("p", frozenset({"g"}))))
        with patch("lmo.server._fairness_for_model", return_value={}):
            handler._proxy_completion("chat/completions")
        self.assertEqual(pool.get("a").active_turns, 0)
        self.assertFalse(provider._active_turn_lock.locked())
        self.assertEqual(store.end_request.call_args.kwargs["ok"], traces[-1]["ok"])
        return handler, statuses, traces[-1]

    def test_post_header_failure_never_sends_second_status_or_done(self):
        events = [{"type": "item.agent_message.delta", "delta": "partial"}, {"type": "turn.completed", "params": {"turn": {"status": "failed"}}}]
        handler, statuses, trace = self._run_proxy(events)
        self.assertEqual(statuses, [200])
        self.assertNotIn(b"[DONE]", handler.wfile.getvalue())
        self.assertFalse(trace["ok"])
        self.assertFalse(trace["generation_completed"])
        self.assertFalse(trace["delivery_completed"])
        self.assertTrue(handler.close_connection)

    def test_accepted_failure_does_not_advertise_retry(self):
        import json
        from lmo.server import _classify_upstream_exception
        from lmo.codex_provider import AmbiguousProviderFailure
        classification = _classify_upstream_exception(AmbiguousProviderFailure())
        self.assertFalse(classification["retryable"])
        self.assertTrue(classification["accepted"])
        events = [{"type": "turn.completed", "params": {"turn": {"status": "interrupted"}}}]
        handler, statuses, trace = self._run_proxy(events)
        self.assertEqual(statuses, [502])
        self.assertFalse(json.loads(handler.wfile.getvalue())["error"]["retryable"])
        self.assertFalse(trace["ok"])

    def test_disconnect_is_not_success_or_delivery_and_releases_capacity(self):
        events = [{"type": "item.agent_message.delta", "delta": "complete"}, {"type": "turn.completed"}]
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                _, statuses, trace = self._run_proxy(events, disconnect=True, streaming=streaming)
                self.assertEqual(statuses, [200])
                self.assertFalse(trace["ok"])
                self.assertFalse(trace["delivery_completed"])
                self.assertFalse(trace["delivery_acknowledged"])
                self.assertTrue(trace["client_disconnected"])
                self.assertEqual(trace["generation_completed"], not streaming)

    def test_successful_stream_records_generation_and_write_separately(self):
        events = [{"type": "item.agent_message.delta", "delta": "complete"}, {"type": "turn.completed"}]
        handler, statuses, trace = self._run_proxy(events)
        self.assertEqual(statuses, [200])
        self.assertIn(b"[DONE]", handler.wfile.getvalue())
        self.assertTrue(trace["ok"])
        self.assertTrue(trace["generation_completed"])
        self.assertTrue(trace["delivery_completed"])
        self.assertFalse(trace["delivery_acknowledged"])
