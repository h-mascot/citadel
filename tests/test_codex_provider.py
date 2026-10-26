import concurrent.futures
import io
import json
import threading
import unittest
from unittest.mock import patch

from lmo.codex_provider import (
    AmbiguousProviderFailure,
    CodexProviderAdapter,
    CodexSubprocessTransport,
    CodexProviderError,
    ProtocolError,
    RateLimitedProviderFailure,
    ToolExecutionError,
    UnsupportedCapability,
    UsageLimitProviderFailure,
    _StreamingResponse,
)


class FakeTransport:
    containment_verified = True
    def __init__(self, events=None):
        self.calls = []
        self.events = events or []
        self.auth_home = "/tmp/citadel-test-codex-home"

    def request(self, method, params):
        self.calls.append((method, params))
        if method == "initialize":
            return {"codexHome": self.auth_home, "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
        if method == "thread/start":
            return {"thread": {"id": "thread-1"}}
        if method == "turn/start":
            return {"turn": {"id": "turn-1"}, "events": list(self.events)}
        return {"ok": True}

    def notify(self, method, params):
        self.calls.append((method, params))


class CodexProviderTests(unittest.TestCase):
    def test_turn_budget_is_shared_by_startup_and_generation_beyond_300_seconds(self):
        for duration in (300.381, 301.181):
            with self.subTest(duration=duration):
                clock = [100.0]
                deadlines = []
                class BudgetTransport(FakeTransport):
                    turn_timeout = 3900.0
                    def request(self, method, params, *, deadline=None):
                        deadlines.append(deadline)
                        clock[0] += 1.0
                        return super().request(method, params)
                    def notify(self, method, params, *, deadline=None):
                        deadlines.append(deadline)
                    def iter_turn_events(self, thread_id, turn_id, *, deadline=None):
                        deadlines.append(deadline)
                        clock[0] += duration
                        self_test.assertLess(clock[0], deadline)
                        yield {"type": "item.agent_message.delta", "delta": "complete"}
                        yield {"type": "turn.completed"}
                self_test = self
                adapter = CodexProviderAdapter(BudgetTransport())
                with patch("lmo.codex_provider.time.monotonic", side_effect=lambda: clock[0]):
                    response = adapter.chat_completions({"model": "m", "messages": []})
                self.assertEqual(response["choices"][0]["message"]["content"], "complete")
                self.assertTrue(deadlines)
                self.assertEqual(set(deadlines), {4000.0})
                self.assertIsNone(adapter._turn_deadline)

    def test_start_turn_explicit_timeout_bounds_initialization_and_start(self):
        deadlines = []
        class BudgetTransport(FakeTransport):
            def request(self, method, params, *, deadline=None):
                deadlines.append(deadline)
                return super().request(method, params)
            def notify(self, method, params, *, deadline=None):
                deadlines.append(deadline)
        adapter = CodexProviderAdapter(BudgetTransport())
        with patch("lmo.codex_provider.time.monotonic", return_value=100.0):
            adapter.start_turn("thread", {"model": "m", "messages": []}, timeout_seconds=2.0)
        self.assertEqual(set(deadlines), {102.0})
        with self.assertRaises(ValueError):
            adapter.start_turn("thread", {"model": "m"}, timeout_seconds=float("inf"))

    def test_thread_start_protocol_error_closes_and_resets_transport(self):
        class ThreadStartFailureTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self.request_methods = []
                self.close_count = 0

            def request(self, method, params):
                self.request_methods.append(method)
                if method == "thread/start":
                    self.calls.append((method, params))
                    raise ProtocolError("thread/start failed")
                return super().request(method, params)

            def close(self, *args, **kwargs):
                self.close_count += 1

        transport = ThreadStartFailureTransport()
        adapter = CodexProviderAdapter(transport)
        with self.assertRaises(ProtocolError):
            adapter.chat_completions(
                {"messages": [{"role": "user", "content": "hello"}], "model": "m"},
            )

        self.assertEqual(transport.request_methods, ["initialize", "thread/start"])
        self.assertEqual(transport.close_count, 1)
        self.assertFalse(adapter._initialized)
        self.assertFalse(adapter._active_turn_lock.locked())

    @staticmethod
    def _actual_event_response(event, *, release_turn=None):
        transport = CodexSubprocessTransport(["/bin/echo"])
        transport._ensure_process = lambda: object()
        transport._notifications.append(event)
        adapter = CodexProviderAdapter(transport, containment_verified=True)
        adapter._client_tool_call = lambda *_args: None
        adapter._client_tool_started = lambda *_args: False
        adapter._is_tool_event = lambda *_args: False
        adapter.cancel_turn = lambda *_args: None
        events = transport.iter_turn_events("thread", "turn")
        response = _StreamingResponse(
            adapter,
            events,
            model="m",
            thread_id="thread",
            turn_id="turn",
            release_turn=release_turn,
        )
        return transport, adapter, events, response

    def _assert_transport_lock_released(self, transport):
        acquired: list[bool] = []

        def acquire_from_other_thread():
            locked = transport._lock.acquire(timeout=0.2)
            acquired.append(locked)
            if locked:
                transport._lock.release()

        thread = threading.Thread(target=acquire_from_other_thread, daemon=True)
        thread.start()
        thread.join(timeout=1.0)
        self.assertEqual(acquired, [True])

    def test_actual_event_iterator_closes_on_normal_terminal(self):
        release_acquired: list[bool] = []

        def release_turn():
            def acquire_from_other_thread():
                locked = transport._lock.acquire(timeout=0.2)
                release_acquired.append(locked)
                if locked:
                    transport._lock.release()

            thread = threading.Thread(target=acquire_from_other_thread, daemon=True)
            thread.start()
            thread.join(timeout=1.0)

        transport, _adapter, _events, response = self._actual_event_response(
            {"method": "turn/completed", "params": {"threadId": "thread", "turnId": "turn"}},
            release_turn=release_turn,
        )
        chunk = next(response)
        self.assertEqual(chunk["choices"][0]["finish_reason"], "stop")
        self.assertEqual(release_acquired, [True])
        response.close()
        self._assert_transport_lock_released(transport)

    def test_actual_event_iterator_closes_on_typed_failure(self):
        for codex_error_info, expected in (
            ("serverOverloaded", RateLimitedProviderFailure),
            ("usageLimitExceeded", UsageLimitProviderFailure),
        ):
            with self.subTest(codex_error_info=codex_error_info):
                transport, _adapter, _events, response = self._actual_event_response(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": "thread",
                            "turnId": "turn",
                            "turn": {
                                "id": "turn",
                                "status": "failed",
                                "error": {"codexErrorInfo": codex_error_info},
                            },
                        },
                    }
                )
                with self.assertRaises(expected):
                    next(response)
                self._assert_transport_lock_released(transport)

    def test_actual_event_iterator_closes_on_disconnect_cancel(self):
        transport, _adapter, _events, response = self._actual_event_response(
            {
                "method": "item/agent_message/delta",
                "params": {"threadId": "thread", "turnId": "turn", "delta": "partial"},
            }
        )
        self.assertEqual(next(response)["choices"][0]["delta"]["content"], "partial")
        response.client_disconnect()
        self._assert_transport_lock_released(transport)

    def test_actual_event_iterator_closes_on_buffered_failure(self):
        transport, adapter, events, _response = self._actual_event_response(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread",
                    "turnId": "turn",
                    "turn": {"id": "turn", "status": "failed", "error": {"codexErrorInfo": "serverOverloaded"}},
                },
            }
        )
        with self.assertRaises(RateLimitedProviderFailure):
            adapter._buffer_response(events, model="m", thread_id="thread", turn_id="turn")
        self._assert_transport_lock_released(transport)

    def test_actual_event_iterator_post_output_failure_is_ambiguous_and_released(self):
        transport = CodexSubprocessTransport(["/bin/echo"])
        transport._ensure_process = lambda: object()
        transport._notifications.extend(
            [
                {
                    "method": "item/agent_message/delta",
                    "params": {"threadId": "thread", "turnId": "turn", "delta": "partial"},
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread",
                        "turnId": "turn",
                        "turn": {"id": "turn", "status": "failed", "error": {"codexErrorInfo": "serverOverloaded"}},
                    },
                },
            ]
        )
        adapter = CodexProviderAdapter(transport, containment_verified=True)
        adapter._client_tool_call = lambda *_args: None
        adapter._client_tool_started = lambda *_args: False
        adapter._is_tool_event = lambda *_args: False
        adapter.cancel_turn = lambda *_args: None
        response = _StreamingResponse(
            adapter,
            transport.iter_turn_events("thread", "turn"),
            model="m",
            thread_id="thread",
            turn_id="turn",
        )
        self.assertEqual(next(response)["choices"][0]["delta"]["content"], "partial")
        with self.assertRaises(AmbiguousProviderFailure) as raised:
            next(response)
        self.assertTrue(raised.exception.accepted)
        self._assert_transport_lock_released(transport)

    def test_turns_fail_closed_without_verified_tool_containment(self):
        transport = FakeTransport()
        adapter = CodexProviderAdapter(transport, containment_verified=False)
        with self.assertRaises(UnsupportedCapability):
            adapter.chat_completions({"model": "m", "messages": []})
        self.assertEqual(transport.calls, [])

    def test_chat_maps_thread_turn_and_agent_message_deltas(self):
        transport = FakeTransport(
            [
                {"type": "item.agent_message.delta", "delta": "hello"},
                {"type": "item.agent_message.delta", "delta": " world"},
                {"type": "turn.completed"},
            ]
        )
        adapter = CodexProviderAdapter(transport, containment_verified=True)
        result = adapter.chat_completions({"model": "gpt-5.6-luna", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(result["choices"][0]["message"]["content"], "hello world")
        self.assertEqual([call[0] for call in transport.calls], ["initialize", "initialized", "thread/start", "turn/start"])
        self.assertEqual(transport.calls[0][1]["clientInfo"]["name"], "citadel")
        self.assertEqual(transport.calls[2][1]["approvalPolicy"], "never")
        self.assertEqual(transport.calls[2][1]["sandbox"], "read-only")
        self.assertEqual(transport.calls[3][1]["threadId"], "thread-1")
        self.assertEqual(transport.calls[3][1]["input"], [{"type": "text", "text": "user: hi"}])
        self.assertNotIn("effort", transport.calls[3][1])

    def test_reasoning_effort_is_validated_and_forwarded_as_official_effort(self):
        class ReasoningTransport(FakeTransport):
            def request(self, method, params):
                if method == "model/list":
                    self.calls.append((method, params))
                    return {
                        "data": [
                            {
                                "id": "gpt-5.6-luna",
                                "model": "gpt-5.6-luna",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": "low"},
                                    {"reasoningEffort": "xhigh"},
                                ],
                            }
                        ],
                        "nextCursor": None,
                    }
                return super().request(method, params)

        transport = ReasoningTransport(
            [{"type": "item.agent_message.delta", "delta": "done"}, {"type": "turn.completed"}]
        )
        result = CodexProviderAdapter(transport).chat_completions(
            {
                "model": "gpt-5.6-luna",
                "messages": [{"role": "user", "content": "think"}],
                "reasoning_effort": "xhigh",
            }
        )

        self.assertEqual(result["choices"][0]["message"]["content"], "done")
        turn_params = next(params for method, params in transport.calls if method == "turn/start")
        self.assertEqual(turn_params["effort"], "xhigh")
        self.assertLess(
            next(index for index, call in enumerate(transport.calls) if call[0] == "model/list"),
            next(index for index, call in enumerate(transport.calls) if call[0] == "thread/start"),
        )

    def test_unadvertised_reasoning_effort_is_rejected_before_thread_creation(self):
        class ReasoningTransport(FakeTransport):
            def request(self, method, params):
                if method == "model/list":
                    self.calls.append((method, params))
                    return {
                        "data": [
                            {
                                "model": "gpt-5.6-luna",
                                "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}],
                            }
                        ],
                        "nextCursor": None,
                    }
                return super().request(method, params)

        transport = ReasoningTransport()
        with self.assertRaises(UnsupportedCapability):
            CodexProviderAdapter(transport).chat_completions(
                {"model": "gpt-5.6-luna", "messages": [], "reasoning_effort": "minimal"}
            )

        self.assertNotIn("thread/start", [method for method, _params in transport.calls])

    def test_parameterless_schema_methods_omit_params(self):
        transport = FakeTransport()
        adapter = CodexProviderAdapter(transport, containment_verified=True)

        adapter.read_account_state()

        self.assertEqual(transport.calls[0][0], "initialize")
        self.assertIsNone(transport.calls[1][1])
        self.assertEqual(transport.calls[2][0], "account/read")
        self.assertEqual(transport.calls[2][1], {})

    def test_official_account_model_limits_and_interrupt_methods(self):
        class Official(FakeTransport):
            def request(self, method, params):
                self.calls.append((method, params))
                if method == "initialize":
                    return {"codexHome": self.auth_home, "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
                if method == "account/read":
                    return {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True}
                if method == "model/list":
                    return {"data": [{"id": "gpt-5.6-luna", "model": "gpt-5.6-luna"}], "nextCursor": None}
                if method == "account/rateLimits/read":
                    return {"rateLimits": {"primary": {"usedPercent": 25, "resetsAt": 1234}}}
                return {"ok": True}

        transport = Official()
        adapter = CodexProviderAdapter(transport)
        self.assertTrue(adapter.read_account_state().authenticated)
        self.assertEqual(adapter.discover_entitlements(), ("gpt-5.6-luna",))
        limits = adapter.read_limits()
        self.assertEqual(limits.remaining_fraction, 0.75)
        self.assertEqual(limits.reset_at, 1234.0)
        adapter.cancel_turn("thread-1", "turn-1")
        self.assertEqual(transport.calls[-1], ("turn/interrupt", {"threadId": "thread-1", "turnId": "turn-1"}))

    def test_model_entitlements_follow_bounded_official_pagination(self):
        class Paginated(FakeTransport):
            def request(self, method, params):
                if method != "model/list":
                    return super().request(method, params)
                self.calls.append((method, params))
                if params.get("cursor") is None:
                    return {"data": [{"model": "m1"}], "nextCursor": "page-2"}
                return {"data": [{"model": "m2"}], "nextCursor": None}

        transport = Paginated()
        self.assertEqual(CodexProviderAdapter(transport).discover_entitlements(), ("m1", "m2"))
        self.assertEqual(transport.calls[-1], ("model/list", {"cursor": "page-2", "limit": 100}))

    def test_subprocess_metadata_uses_one_absolute_budget_across_pages(self):
        class RecordingStream:
            def __init__(self):
                self.data = bytearray()

            def write(self, value):
                self.data.extend(value)
                return len(value)

            def flush(self):
                return None

            def close(self):
                return None

        class FakeProcess:
            def __init__(self):
                self.stdin = RecordingStream()
                self.stdout = io.BytesIO()
                self.stderr = io.BytesIO()
                self.stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def terminate(self):
                self.stopped = True

            def kill(self):
                self.stopped = True

            def wait(self, timeout=None):
                self.stopped = True
                return 0

        process = FakeProcess()
        transport = CodexSubprocessTransport(["/bin/echo"], response_timeout=5.0)
        transport._ensure_process = lambda: process
        transport._process = process
        frames = [
            {"id": 1, "result": {"codexHome": "/tmp/citadel-test-codex-home", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"data": [{"model": "gpt-6-astra"}], "nextCursor": "page-2"}},
            {"id": 4, "result": {"data": [{"model": "gpt-6-orion"}], "nextCursor": None}},
        ]
        clock = [0.0]
        response_deadlines = []

        def read_frame(_process, *, deadline=None):
            response_deadlines.append(deadline)
            frame = frames.pop(0)
            if frame["id"] == 2:
                clock[0] = 104.0
            elif frame["id"] == 3:
                clock[0] = 108.0
            elif frame["id"] == 4:
                clock[0] = 110.0
            return json.dumps(frame).encode()

        transport._read_frame = read_frame
        transport._write_frame = lambda proc, data, *, deadline: proc.stdin.write(data)
        adapter = CodexProviderAdapter(transport)
        with patch("lmo.codex_provider.time.monotonic", side_effect=lambda: clock[0]):
            adapter.initialize(deadline=10.0)
            process.stdin = RecordingStream()
            response_deadlines.clear()
            clock[0] = 100.0
            with self.assertRaises(ProtocolError):
                adapter.read_profile_metadata(deadline=110.0)

        self.assertEqual(response_deadlines, [105.0, 109.0, 110.0])
        messages = [json.loads(line) for line in process.stdin.data.splitlines()]
        self.assertEqual(
            [message["method"] for message in messages],
            ["account/read", "model/list", "model/list"],
        )
        self.assertNotIn("account/rateLimits/read", [message["method"] for message in messages])
        self.assertTrue(adapter._active_turn_lock.acquire(blocking=False))
        adapter._active_turn_lock.release()

    def test_metadata_lock_contention_fails_closed_without_starting_child(self):
        transport = CodexSubprocessTransport(["/bin/echo"])
        transport._lock = threading.Lock()
        transport._lock.acquire()
        started = []
        transport._ensure_process = lambda: started.append(True)
        adapter = CodexProviderAdapter(transport)
        adapter._initialized = True

        with patch("lmo.codex_provider.time.monotonic", return_value=100.0):
            with self.assertRaises(ProtocolError):
                adapter.read_profile_metadata(deadline=100.1)

        self.assertEqual(started, [])
        self.assertTrue(adapter._active_turn_lock.acquire(blocking=False))
        adapter._active_turn_lock.release()
        transport._lock.release()

    def test_nonstreaming_buffers_agent_message(self):
        adapter = CodexProviderAdapter(
            FakeTransport([{"type": "item.agent_message.delta", "delta": "buffered"}, {"type": "turn.completed"}]),
        )
        result = adapter.chat_completions({"messages": [], "model": "gpt-5.6-luna"}, stream=False)
        self.assertFalse(result.get("stream", False))
        self.assertNotIn("usage", result)
        self.assertEqual(result["choices"][0]["message"]["content"], "buffered")

    def test_streaming_consumes_agent_message_deltas(self):
        adapter = CodexProviderAdapter(
            FakeTransport([
                {"type": "item.agent_message.delta", "delta": "a"},
                {"type": "turn.completed"},
            ]),
        )
        events = list(adapter.chat_completions({"messages": [], "model": "m"}, stream=True))
        self.assertEqual(events[0]["choices"][0]["delta"]["content"], "a")

    def test_tools_are_rejected(self):
        adapter = CodexProviderAdapter(FakeTransport())
        with self.assertRaises(UnsupportedCapability):
            adapter.chat_completions({"messages": [], "tools": [{"type": "function"}]})

    def test_usage_is_not_fabricated(self):
        adapter = CodexProviderAdapter(FakeTransport([{"type": "turn.completed"}]))
        result = adapter.chat_completions({"messages": [], "model": "m"})
        self.assertNotIn("usage", result)

    def test_nonstreaming_requires_terminal_completion(self):
        adapter = CodexProviderAdapter(FakeTransport([{"type": "item.agent_message.delta", "delta": "partial"}]))
        with self.assertRaises(AmbiguousProviderFailure):
            adapter.chat_completions({"messages": [], "model": "m"})

    def test_jsonrpc_usage_limit_error_is_structured_and_retryable(self):
        class Quota(FakeTransport):
            def request(self, method, params):
                self.calls.append((method, params))
                if method == "initialize":
                    return {"codexHome": self.auth_home, "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
                if method == "thread/start":
                    return {"thread": {"id": "thread-1"}}
                if method == "turn/start":
                    return {
                        "id": 2,
                        "error": {
                            "code": -32000,
                            "message": "quota secret must never escape",
                            "data": {"codexErrorInfo": "usageLimitExceeded"},
                        },
                    }
                return {"ok": True}

        with self.assertRaises(UsageLimitProviderFailure) as raised:
            CodexProviderAdapter(Quota()).chat_completions({"messages": [], "model": "m"})
        self.assertEqual(raised.exception.code, "usage_limit")
        self.assertFalse(raised.exception.accepted)
        self.assertNotIn("quota secret", str(raised.exception))

    def test_failed_turn_server_overload_is_rate_limited_before_output(self):
        event = {
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {
                "threadId": "thread-1",
                "turn": {
                    "id": "turn-1",
                    "status": "failed",
                    "error": {
                        "message": "upstream secret must never escape",
                        "codexErrorInfo": "serverOverloaded",
                    },
                },
            },
        }
        with self.assertRaises(RateLimitedProviderFailure) as raised:
            CodexProviderAdapter(FakeTransport([event])).chat_completions({"messages": [], "model": "m"})
        self.assertEqual(raised.exception.code, "rate_limited")
        self.assertFalse(raised.exception.accepted)
        self.assertNotIn("upstream secret", str(raised.exception))

    def test_rate_limit_after_output_is_ambiguous_and_not_retryable(self):
        events = [
            {"type": "item.agent_message.delta", "delta": "already sent"},
            {
                "type": "turn.completed",
                "params": {
                    "threadId": "thread-1",
                    "turn": {
                        "id": "turn-1",
                        "status": "failed",
                        "error": {"message": "secret", "codexErrorInfo": "serverOverloaded"},
                    },
                },
            },
        ]
        with self.assertRaises(AmbiguousProviderFailure) as raised:
            CodexProviderAdapter(FakeTransport(events)).chat_completions({"messages": [], "model": "m"})
        self.assertTrue(raised.exception.accepted)
        self.assertNotEqual(raised.exception.code, "rate_limited")

    def test_jsonrpc_http_429_is_rate_limited_without_message_inspection(self):
        class Http429(FakeTransport):
            def request(self, method, params):
                self.calls.append((method, params))
                if method == "initialize":
                    return {"codexHome": self.auth_home, "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
                if method == "thread/start":
                    return {"thread": {"id": "thread-1"}}
                if method == "turn/start":
                    return {
                        "id": 2,
                        "error": {
                            "code": -32000,
                            "message": "429 hidden secret",
                            "data": {"httpStatusCode": 429},
                        },
                    }
                return {"ok": True}

        with self.assertRaises(RateLimitedProviderFailure) as raised:
            CodexProviderAdapter(Http429()).chat_completions({"messages": [], "model": "m"})
        self.assertEqual(raised.exception.code, "rate_limited")
        self.assertNotIn("hidden secret", str(raised.exception))

    def test_object_codex_error_info_preserves_nested_http_status(self):
        event = {
            "type": "turn.completed",
            "params": {
                "threadId": "thread-1",
                "turn": {
                    "id": "turn-1",
                    "status": "failed",
                    "error": {
                        "message": "private upstream detail",
                        "codexErrorInfo": {"responseTooManyFailedAttempts": {"httpStatusCode": 429}},
                    },
                },
            },
        }
        with self.assertRaises(RateLimitedProviderFailure) as raised:
            CodexProviderAdapter(FakeTransport([event])).chat_completions({"messages": [], "model": "m"})
        self.assertEqual(raised.exception.status_code, 429)

    def test_streaming_preoutput_rate_limit_stays_retryable(self):
        event = {
            "type": "turn.completed",
            "params": {
                "threadId": "thread-1",
                "turn": {
                    "id": "turn-1",
                    "status": "failed",
                    "error": {"codexErrorInfo": "serverOverloaded"},
                },
            },
        }
        stream = CodexProviderAdapter(FakeTransport([event])).chat_completions(
            {"messages": [], "model": "m"}, stream=True
        )
        with self.assertRaises(RateLimitedProviderFailure):
            next(stream)

    def test_process_crash_after_turn_acceptance_is_not_replayed(self):
        class Crashes:
            def __init__(self):
                self.calls = 0

            def request(self, method, params):
                self.calls += 1
                if method == "initialize":
                    return {"codexHome": "/tmp/citadel-test-codex-home", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
                if method == "thread/start":
                    return {"thread": {"id": "thread-1"}}
                return {"turn": {"id": "turn-1"}, "events": self.events()}

            def notify(self, method, params):
                self.calls += 1

            def events(self):
                yield {"type": "item.agent_message.delta", "delta": "accepted"}
                raise ConnectionError("process stopped")

        transport = Crashes()
        adapter = CodexProviderAdapter(transport, containment_verified=True)
        with self.assertRaises(AmbiguousProviderFailure):
            list(adapter.chat_completions({"messages": [], "model": "m"}, stream=True))
        self.assertEqual(transport.calls, 5)

    def test_codex_oauth_is_not_generic_openai_api(self):
        adapter = CodexProviderAdapter(FakeTransport())
        self.assertEqual(adapter.provider_kind, "codex_app_server")
        self.assertFalse(adapter.uses_api_key)
        self.assertNotIn("oauth", repr(adapter).lower())

    def test_initialization_is_pinned_and_singleflight_without_supervisor(self):
        transport = FakeTransport()
        adapter = CodexProviderAdapter(transport)
        self.assertTrue(adapter.initialize())
        self.assertTrue(adapter.initialize())
        self.assertEqual([call[0] for call in transport.calls], ["initialize", "initialized"])

    def test_transient_initialization_failure_can_retry_after_transport_recovery(self):
        class Recovers(FakeTransport):
            def __init__(self):
                super().__init__()
                self.failures = 1
                self.recovery_generation = 0

            def request(self, method, params):
                if method == "initialize" and self.failures:
                    self.calls.append((method, params))
                    self.failures -= 1
                    raise ConnectionError("temporary app-server startup failure")
                return super().request(method, params)

            def close(self):
                self.recovery_generation += 1

        transport = Recovers()
        adapter = CodexProviderAdapter(transport)
        with self.assertRaises(CodexProviderError):
            adapter.initialize()
        self.assertTrue(adapter.initialize())
        self.assertEqual([call[0] for call in transport.calls], ["initialize", "initialize", "initialized"])

    def test_initialization_failure_is_bounded_until_recovery_marker_changes(self):
        class Recovers(FakeTransport):
            def __init__(self):
                super().__init__()
                self.recovery_generation = 0
                self.recovered = False

            def request(self, method, params):
                if method == "initialize" and not self.recovered:
                    self.calls.append((method, params))
                    raise ConnectionError("persistent app-server startup failure")
                return super().request(method, params)

            def close(self):
                self.recovery_generation += 1

        transport = Recovers()
        adapter = CodexProviderAdapter(transport)
        with self.assertRaises(CodexProviderError):
            adapter.initialize()
        with self.assertRaises(CodexProviderError):
            adapter.initialize()
        with self.assertRaises(CodexProviderError):
            adapter.initialize()
        self.assertEqual([call[0] for call in transport.calls], ["initialize", "initialize"])

        transport.close()
        transport.recovered = True
        self.assertTrue(adapter.initialize())
        self.assertEqual([call[0] for call in transport.calls], ["initialize", "initialize", "initialize", "initialized"])

    def test_concurrent_initialization_failure_is_singleflight_before_retry(self):
        class SlowFailure(FakeTransport):
            def __init__(self):
                super().__init__()
                self.started = threading.Event()
                self.release = threading.Event()

            def request(self, method, params):
                if method == "initialize":
                    self.calls.append((method, params))
                    self.started.set()
                    self.release.wait(2.0)
                    raise ConnectionError("temporary app-server startup failure")
                return super().request(method, params)

        transport = SlowFailure()
        adapter = CodexProviderAdapter(transport)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(adapter.initialize)
            self.assertTrue(transport.started.wait(1.0))
            second = pool.submit(adapter.initialize)
            transport.release.set()
            with self.assertRaises(CodexProviderError):
                first.result(timeout=2.0)
            with self.assertRaises(CodexProviderError):
                second.result(timeout=2.0)
        self.assertEqual([call[0] for call in transport.calls], ["initialize"])

    def test_malformed_or_mismatched_initialization_fails_closed(self):
        class Bad(FakeTransport):
            def request(self, method, params):
                self.calls.append((method, params))
                if method == "initialize":
                    return {"codexHome": "/wrong/home", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
                return super().request(method, params)

        with self.assertRaises(ProtocolError):
            CodexProviderAdapter(Bad()).initialize()

    def test_tool_event_variants_fail_closed_without_arguments(self):
        variants = (
            "item.tool_call.delta",
            "item/toolCall/delta",
            "response.function_call_arguments.delta",
            "response.output_item.added",
        )
        for variant in variants:
            event = {"type": variant, "arguments": "SECRET_ARGS"}
            if variant == "response.output_item.added":
                event["item"] = {"type": "function_call", "arguments": "SECRET_ARGS"}
            adapter = CodexProviderAdapter(
                FakeTransport([event]),
            )
            with self.assertRaises(ToolExecutionError):
                adapter.chat_completions({"messages": [], "model": "m"})

    def test_stream_exposes_turn_identity_and_cancels_once_on_close(self):
        transport = FakeTransport([{"type": "item.agent_message.delta", "delta": "a"}])
        adapter = CodexProviderAdapter(transport)
        stream = adapter.chat_completions({"messages": [], "model": "m"}, stream=True)
        self.assertEqual(stream.thread_id, "thread-1")
        self.assertEqual(stream.turn_id, "turn-1")
        next(stream)
        stream.close()
        stream.close()
        self.assertEqual([call[0] for call in transport.calls].count("turn/interrupt"), 1)

    def test_stream_normal_terminal_completion_does_not_cancel(self):
        transport = FakeTransport(
            [
                {"type": "item.agent_message.delta", "delta": "a"},
                {"type": "turn.completed"},
            ]
        )
        adapter = CodexProviderAdapter(transport)
        list(adapter.chat_completions({"messages": [], "model": "m"}, stream=True))
        self.assertEqual([call[0] for call in transport.calls].count("turn/interrupt"), 0)

    def test_stream_exception_cancels_and_contains_cancel_failure(self):
        class Broken(FakeTransport):
            def request(self, method, params):
                if method == "turn/interrupt":
                    raise RuntimeError("cancel-secret")
                return super().request(method, params)

            def event_stream(self):
                yield {"type": "item.agent_message.delta", "delta": "a"}
                raise RuntimeError("stream-secret")

            def request(self, method, params):
                self.calls.append((method, params))
                if method == "initialize":
                    return {"codexHome": "/tmp/citadel-test-codex-home", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}
                if method == "thread/start":
                    return {"thread": {"id": "thread-1"}}
                if method == "turn/start":
                    return {"turn": {"id": "turn-1"}, "events": self.event_stream()}
                if method == "turn/interrupt":
                    raise RuntimeError("cancel-secret")
                return {"ok": True}

        stream = CodexProviderAdapter(Broken()).chat_completions(
            {"messages": [], "model": "m"}, stream=True
        )
        next(stream)
        with self.assertRaises(AmbiguousProviderFailure):
            next(stream)
        self.assertEqual([call[0] for call in stream.transport.calls].count("turn/interrupt"), 1)


class _RespawnableTransport(FakeTransport):
    """Fake transport whose child can be replaced behind the adapter's back."""

    def __init__(self, events=None):
        super().__init__(events)
        self.generation = 0
        self.close_count = 0

    @property
    def recovery_generation(self):
        return self.generation

    def respawn(self):
        """Simulate a transport-internal close/respawn (new uninitialized child)."""
        self.generation += 1

    def close(self, *args, **kwargs):
        self.close_count += 1
        self.generation += 1


class CodexAdapterInitializationRecoveryTests(unittest.TestCase):
    def test_re_initializes_before_thread_start_after_transport_respawn(self):
        transport = _RespawnableTransport([{"type": "turn.completed"}])
        adapter = CodexProviderAdapter(transport)
        self.assertTrue(adapter.initialize())
        self.assertEqual([call[0] for call in transport.calls], ["initialize", "initialized"])

        transport.respawn()
        adapter.chat_completions({"messages": [], "model": "m"})

        methods = [call[0] for call in transport.calls]
        self.assertEqual(
            methods,
            ["initialize", "initialized", "initialize", "initialized", "thread/start", "turn/start"],
        )
        self.assertLess(methods.index("initialize", 2), methods.index("thread/start"))

        # The initialize() fast path must also distrust a stale handshake.
        transport.respawn()
        self.assertTrue(adapter.initialize())
        self.assertEqual([call[0] for call in transport.calls].count("initialize"), 3)

    def test_not_initialized_on_thread_start_reinitializes_and_retries_once(self):
        class RejectOnce(_RespawnableTransport):
            def __init__(self):
                super().__init__(
                    [{"type": "item.agent_message.delta", "delta": "ok"}, {"type": "turn.completed"}]
                )
                self.rejections = 1

            def request(self, method, params):
                if method == "thread/start" and self.rejections:
                    self.rejections -= 1
                    self.calls.append((method, params))
                    return {"error": {"code": -32600, "message": "Not initialized"}, "id": 1}
                return super().request(method, params)

        transport = RejectOnce()
        result = CodexProviderAdapter(transport).chat_completions(
            {"messages": [], "model": "m"}, stream=False
        )
        self.assertEqual(result["choices"][0]["message"]["content"], "ok")
        methods = [call[0] for call in transport.calls]
        self.assertEqual(
            methods,
            ["initialize", "initialized", "thread/start", "initialize", "initialized", "thread/start", "turn/start"],
        )
        self.assertEqual(methods.count("thread/start"), 2)

    def test_not_initialized_on_turn_start_is_never_retried(self):
        class RejectTurn(_RespawnableTransport):
            def request(self, method, params):
                if method == "turn/start":
                    self.calls.append((method, params))
                    return {"error": {"code": -32600, "message": "Not initialized"}, "id": 2}
                return super().request(method, params)

        transport = RejectTurn([{"type": "turn.completed"}])
        adapter = CodexProviderAdapter(transport)
        with self.assertRaises(CodexProviderError):
            adapter.chat_completions({"messages": [], "model": "m"})
        methods = [call[0] for call in transport.calls]
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertEqual(methods.count("initialize"), 1)
        self.assertFalse(adapter._initialized)


if __name__ == "__main__":
    unittest.main()


class CodexNotInitializedPredicateTests(unittest.TestCase):
    def test_requires_code_and_exact_message(self):
        from lmo.codex_provider import _is_not_initialized_error, _is_idempotent_before_turn
        self.assertTrue(_is_not_initialized_error({"code": -32600, "message": "Not initialized"}))
        self.assertTrue(_is_not_initialized_error({"error": {"code": -32600, "message": "Not initialized"}}))
        self.assertFalse(_is_not_initialized_error({"code": -32600, "message": "Invalid request"}))
        self.assertFalse(_is_not_initialized_error({"code": -32000, "message": "Not initialized"}))
        self.assertFalse(_is_not_initialized_error({"code": -1, "data": {"code": -32600, "message": "Not initialized"}}))
        for method in ("turn/start", "turn/interrupt", "account/login/start", "account/logout"):
            self.assertFalse(_is_idempotent_before_turn(method), method)
        self.assertTrue(_is_idempotent_before_turn("thread/start"))
