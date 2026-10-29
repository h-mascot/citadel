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
    def test_pool_exhaustion_eligibility_detail_reaches_trace(self):
        from lmo.codex_runtime import CodexAccountUnavailable
        profile = AccountProfile("busy", "g", entitled_models={"m"}, active_turns=1)
        pool = AccountPool("pool", "g", [profile])
        error = CodexAccountUnavailable(pool.exhaustion_status("m"))
        for streaming in (False, True):
            with self.subTest(streaming=streaming), patch.object(
                PooledCodexAdapter, "chat_completions", side_effect=error,
            ):
                _, statuses, trace = self._run_proxy([], streaming=streaming)
            self.assertEqual(statuses, [429])
            self.assertEqual(trace["codex_pool_eligibility"], error.status.detail)
            self.assertEqual(trace["codex_pool_eligibility"]["accounts"], [
                {"account_hash": profile.account_hash, "reasons": ["busy"]},
            ])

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


class FrameAndDiagnosticTests(unittest.TestCase):
    def _read_pipe_frames(self, chunks, limit, count=1):
        import os, threading, time
        from lmo.codex_provider import CodexSubprocessTransport
        reader, writer = os.pipe()
        def write():
            try:
                for chunk in chunks:
                    pending = memoryview(chunk)
                    while pending:
                        pending = pending[os.write(writer, pending):]
                    time.sleep(.002)
            except BrokenPipeError:
                pass
            finally:
                os.close(writer)
        thread = threading.Thread(target=write)
        thread.start()
        transport = CodexSubprocessTransport(["/bin/echo"], max_frame_bytes=limit)
        try:
            with os.fdopen(reader, "rb", buffering=0) as stream:
                frames = [transport._read_frame(SimpleNamespace(stdout=stream), deadline=time.monotonic() + 3) for _ in range(count)]
                return frames, transport.diagnostic_fields()
        finally:
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())

    def test_expired_turn_does_not_respawn_and_retires_ownership(self):
        from lmo.codex_provider import CodexSubprocessTransport, ProtocolError
        from unittest.mock import Mock
        transport = CodexSubprocessTransport(["/bin/echo"])
        transport._ensure_process = Mock(side_effect=AssertionError("must not spawn"))
        with patch("lmo.codex_provider.time.monotonic", return_value=100.0):
            with self.assertRaises(ProtocolError) as raised:
                next(transport.iter_turn_events("t", "u", deadline=99.0))
        transport._ensure_process.assert_not_called()
        self.assertTrue(raised.exception.accepted)
        self.assertIsNone(transport._notification_thread)
        self.assertEqual(transport._notification_bytes, 0)

    def test_below_exact_above_both_frame_limits_with_fragmented_delimiters(self):
        from lmo.codex_provider import ProtocolError
        prefix, suffix = b'{"text":"', b'"}'
        for limit in (1024 * 1024, 4 * 1024 * 1024):
            for offset in (-1, 0, 1):
                for delimiter in (b"\n", b"\r\n"):
                    frame = prefix + b"x" * (limit + offset - len(prefix) - len(suffix)) + suffix
                    chunks = [frame, *[bytes([b]) for b in delimiter]]
                    with self.subTest(limit=limit, offset=offset, delimiter=delimiter):
                        if offset > 0:
                            with self.assertRaises(ProtocolError):
                                self._read_pipe_frames(chunks, limit)
                        else:
                            frames, diagnostics = self._read_pipe_frames(chunks, limit)
                            self.assertEqual(frames, [frame])
                            self.assertEqual(diagnostics["frame_bytes"], len(frame))

    def test_unicode_escapes_and_multiple_frames_are_counted_in_bytes(self):
        import json
        first = json.dumps({"text": 'café 🤖 \\ " \n', "history": json.dumps({"arguments": '"\\\n'})}, ensure_ascii=False).encode()
        second = b'{"ok":true}'
        frames, diagnostics = self._read_pipe_frames([first + b"\r\n" + second + b"\n"], 1024, count=2)
        self.assertEqual(frames, [first, second])
        self.assertEqual(diagnostics["frame_bytes"], len(first))
        self.assertEqual(diagnostics["last_frame_bytes"], len(second))

    def test_malformed_frame_diagnostics_never_log_prompt_or_credentials(self):
        import tempfile
        from pathlib import Path
        import test_codex_transport as fixtures
        from lmo.codex_provider import ProtocolError
        sentinel = "PRIVATE PROMPT sk-secret-short bearer-private"
        with tempfile.TemporaryDirectory() as directory:
            transport = fixtures.CodexTransportSecurityTests()._transport(Path(directory), f"import sys\nsys.stdin.readline()\nprint({sentinel!r}, flush=True)\n")
            transport.set_diagnostic_context("d99c0ca3-7d27-4153-8cd0-a6e44dcf2f00", "h:1234567890abcdef")
            with self.assertLogs("lmo.codex_provider", level="WARNING") as logs:
                with self.assertRaises(ProtocolError) as raised:
                    transport.request("account/read")
            output = "\n".join(logs.output)
            for secret in ("PRIVATE", "PROMPT", "sk-secret-short", "bearer-private"):
                self.assertNotIn(secret, output)
            fields = raised.exception.diagnostics
            self.assertEqual(fields["frame_bytes"], len(sentinel.encode()))
            for key in ("trace_id", "account_hash", "method", "structured_code", "phase", "queue_depth", "accepted", "output_seen"):
                self.assertIn(key, fields)
            self.assertEqual(fields["account_hash"], "h:1234567890abcdef")
            transport.close()

    def test_serialized_input_guard_accounts_for_tool_history_escaping(self):
        from lmo.codex_provider import InputFrameTooLarge
        for content in ('"' * 4000, '🤖' * 1000):
            transport = FakeTransport()
            transport.max_frame_bytes = 4096
            adapter = CodexProviderAdapter(transport)
            with self.subTest(content=content[:1]), self.assertRaises(InputFrameTooLarge):
                adapter.chat_completions({"model": "m", "messages": [{"role": "user", "content": content}]})
            self.assertNotIn("turn/start", [method for method, _ in transport.calls])
            self.assertFalse(adapter._active_turn_lock.locked())
        # Completed tool history is serialized as JSON inside the echoed text;
        # quote/backslash expansion must be counted at both layers.
        import json
        transport = FakeTransport()
        transport.max_frame_bytes = 4096
        messages = [
            {"role": "user", "content": "use echo"},
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "echo", "arguments": json.dumps({"text": '"' * 1200})}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "done"},
        ]
        with self.assertRaises(InputFrameTooLarge):
            CodexProviderAdapter(transport).chat_completions({"model": "m", "messages": messages})
        self.assertNotIn("turn/start", [method for method, _ in transport.calls])


class CanaryTests(unittest.TestCase):
    @staticmethod
    def module():
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("frame_canary", Path(__file__).parents[1] / "scripts/frame-canary.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_measured_kib_sizes_and_strict_acceptance(self):
        import json
        canary = self.module()
        for kib in (1600, 2048, 4096):
            body, measurements, prefix = canary.build_request(kib)
            self.assertEqual(measurements["blob_bytes"], kib * 1024)
            self.assertEqual(measurements["http_body_bytes"], len(body))
            self.assertIn(prefix, json.loads(body)["messages"][0]["content"])
        body, measurements, prefix = canary.build_request(1152)
        headers = {"X-Citadel-Trace-Id": "d99c0ca3-7d27-4153-8cd0-a6e44dcf2f00", "X-Citadel-Codex-Frame-Bytes": str(len(body) + 100)}
        data = {"choices": [{"message": {"content": canary.EXPECTED_ANSWER}, "finish_reason": "stop"}]}
        self.assertTrue(canary.validate_response(200, headers, data, measurements, prefix)["ok"])
        for content in (prefix, "anything else", canary.EXPECTED_ANSWER + "\n"):
            data["choices"][0]["message"]["content"] = content
            self.assertFalse(canary.validate_response(200, headers, data, measurements, prefix)["ok"])
        data["choices"][0]["message"]["content"] = canary.EXPECTED_ANSWER
        for field in headers:
            self.assertFalse(canary.validate_response(200, {k: v for k, v in headers.items() if k != field}, data, measurements, prefix)["ok"])
        for frame_bytes in (1048576, 4194304, "bogus"):
            self.assertFalse(canary.validate_response(200, {**headers, "X-Citadel-Codex-Frame-Bytes": str(frame_bytes)}, data, measurements, prefix)["ok"])
        data["choices"][0]["finish_reason"] = "length"
        self.assertFalse(canary.validate_response(200, headers, data, measurements, prefix)["ok"])

    def test_character_utf8_serialization_and_frame_budgets_are_distinct(self):
        import json
        from lmo.codex_chat import messages_input
        canary = self.module()
        for kind, kib, fits_characters, fits_frame in (
            ("utf8", 1152, True, True),
            ("ascii", 1152, False, True),
            ("ascii", 1023, True, True),
            ("ascii", 1024, False, True),
            ("utf8", 1600, True, False),
        ):
            with self.subTest(kind=kind, kib=kib):
                encoded, counts, _ = canary.build_request(kib, blob_kind=kind)
                request = json.loads(encoded)
                items = messages_input(request)
                self.assertEqual(counts["turn_input_characters"], sum(len(p["text"]) for p in items))
                self.assertEqual(counts["turn_input_utf8_bytes"], sum(len(p["text"].encode("utf-8")) for p in items))
                self.assertEqual(counts["serialized_input_bytes"], len(json.dumps(items, separators=(",", ":"), ensure_ascii=True).encode()))
                self.assertEqual(counts["fits_cli_character_contract"], fits_characters)
                self.assertEqual(counts["fits_frame_contract"], fits_frame)
                self.assertEqual(counts["blob_bytes"], kib*1024)
                self.assertEqual(counts["blob_characters"], kib*1024//(2 if kind == "utf8" else 1))
                self.assertEqual(counts["turn_input_characters"]-counts["user_message_characters"], len("user: "))

    def test_dry_run_has_no_measured_frame_or_live_acceptance(self):
        import contextlib, io, json
        canary = self.module()
        for args, expected in ((["--dry-run"], 0), (["1152", "--blob-kind", "ascii", "--dry-run"], 1)):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as output:
                code = canary.main(args)
            receipt = json.loads(output.getvalue())
            self.assertEqual(code, expected)
            self.assertFalse(receipt["live_acceptance"])
            self.assertIsNone(receipt["actual_frame_bytes"])
            self.assertGreater(receipt["blob_bytes"], 1048576)

    def test_real_pipe_large_echo_reports_actual_frame_and_exact_answer(self):
        import json, tempfile
        from pathlib import Path
        import test_codex_transport as fixtures
        source = """
import json, os, sys
def send(value):
    print(json.dumps(value, separators=(',', ':'), ensure_ascii=False), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    method = req['method']
    if 'id' not in req:
        continue
    result = {}
    if method == 'initialize':
        result = {'codexHome': os.environ['CODEX_HOME'], 'platformFamily': 'unix', 'platformOs': 'test', 'userAgent': 'test'}
    elif method == 'thread/start':
        result = {'thread': {'id': 'thread-1'}}
    elif method == 'turn/start':
        send({'method': 'item/started', 'params': {'threadId': 'thread-1', 'turnId': 'turn-1', 'item': {'type': 'userMessage', 'content': req['params']['input']}}})
        result = {'turn': {'id': 'turn-1'}}
    send({'id': req['id'], 'result': result})
    if method == 'turn/start':
        send({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thread-1', 'turnId': 'turn-1', 'delta': 'FRAME_CANARY_OK'}})
        send({'method': 'turn/completed', 'params': {'threadId': 'thread-1', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
"""
        canary = self.module()
        encoded, measurements, prefix = canary.build_request(1152, model="m")
        request = json.loads(encoded)
        trace_id = "d99c0ca3-7d27-4153-8cd0-a6e44dcf2f00"
        request.update(_citadel_trace_id=trace_id, _citadel_account_hash="h:1234567890abcdef")
        with tempfile.TemporaryDirectory() as directory:
            transport = fixtures.CodexTransportSecurityTests()._transport(Path(directory), source, max_frame_bytes=4 * 1024 * 1024)
            try:
                adapter = CodexProviderAdapter(transport, containment_verified=True)
                response = adapter.chat_completions(request)
                diagnostic = response.pop("_citadel_diagnostics")
                echo = {"method": "item/started", "params": {"threadId": "thread-1", "turnId": "turn-1", "item": {"type": "userMessage", "content": adapter._official_input(request)}}}
                self.assertEqual(diagnostic["frame_bytes"], len(json.dumps(echo, separators=(",", ":"), ensure_ascii=False).encode()))
                self.assertEqual(diagnostic["trace_id"], trace_id)
                self.assertEqual(diagnostic["account_hash"], "h:1234567890abcdef")
                receipt = canary.validate_response(200, {"X-Citadel-Trace-Id": trace_id, "X-Citadel-Codex-Frame-Bytes": str(diagnostic["frame_bytes"])}, response, measurements, prefix)
                self.assertTrue(receipt["ok"])
            finally:
                transport.close()
