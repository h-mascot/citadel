"""V06: enabled observation preserves the existing provider wire contract."""

import asyncio
from http.server import BaseHTTPRequestHandler
import json
from types import SimpleNamespace
import uuid

import pytest

from lmo.server import _json_response, _relay_stream_response, _sse_stream_response
from test_obs_wave1_v01_boundary import request
from test_obs_wave1_v05_providers import CHAT as V05_CHAT, inference, provider_path
from test_obs_wave1_v09_provider_routes import (
    CHAT,
    GOOGLE_JSON,
    MESSAGES,
    RESPONSES,
    route,
)


ROUTE_MATRIX = [
    pytest.param(
        "hosted-chat",
        "zai",
        "openai",
        "/v1/chat/completions",
        CHAT,
        "/chat/completions",
        True,
        id="hosted-chat-stream",
    ),
    pytest.param(
        "responses",
        "azure-openai-responses",
        "azure-openai-responses",
        "/v1/responses",
        RESPONSES,
        "/responses",
        True,
        id="responses-stream",
    ),
    pytest.param(
        "messages",
        "anthropic",
        "anthropic-messages",
        "/v1/messages",
        MESSAGES,
        "/v1/messages",
        True,
        id="messages-stream",
    ),
    pytest.param(
        "google",
        "google",
        "google-generative-ai",
        "/v1/chat/completions",
        GOOGLE_JSON,
        "/models/fixture-model:generateContent?key=fixture-key",
        False,
        id="google-nonstream",
    ),
    pytest.param(
        "codex-relay",
        "openai-codex",
        "codex_app_server",
        "/v1/chat/completions",
        b"",
        None,
        True,
        id="codex-generated-stream",
    ),
    pytest.param(
        "nonstream-json",
        "zai",
        "openai",
        "/v1/chat/completions",
        CHAT,
        "/chat/completions",
        False,
        id="hosted-chat-json",
    ),
]


def _header_map(fields):
    result = {}
    for name, value in fields:
        result.setdefault(name.lower(), []).append(value)
    return result


def _request_body(model, inbound, stream):
    if inbound == "/v1/responses":
        return {"model": model, "stream": stream, "input": "hi"}
    return {"model": model, "stream": stream, "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize(
    "label,name,kind,inbound,payload,upstream_path,stream",
    ROUTE_MATRIX,
)
def test_provider_matrix_exact_off_on_parity(
    tmp_path,
    monkeypatch,
    label,
    name,
    kind,
    inbound,
    payload,
    upstream_path,
    stream,
):
    """Run the real provider adapters twice and compare the client contract."""
    # Freeze adapter-generated IDs/timestamps and stdlib transport dates so
    # the comparison is byte-for-byte rather than a semantic JSON comparison.
    monkeypatch.setattr("lmo.server.time.time", lambda: 1793059200.0)
    monkeypatch.setattr(
        BaseHTTPRequestHandler,
        "date_time_string",
        lambda self, timestamp=None: "Thu, 01 Jan 1970 00:00:00 GMT",
    )

    runs = {}
    for enabled in (False, True):
        with route(
            tmp_path,
            monkeypatch,
            name=name,
            kind=kind,
            payload=payload,
            enabled=enabled,
        ) as (server, store, upstream, model):
            body = _request_body(model, inbound, stream)
            status, fields, response_body = request(
                server,
                method="POST",
                path=inbound,
                headers=[("X-Citadel-Trace-Id", "provider-fixture")],
                body=json.dumps(body).encode(),
            )
            if enabled:
                assert server.ledger_writer.drain(timeout=10)
            assert store.drain_stream_outcomes(timeout=10)
            runs[enabled] = {
                "status": status,
                "headers": _header_map(fields),
                "body": response_body,
                "upstream_calls": list(upstream.calls),
            }

            assert status == 200, f"{label}: {response_body!r}"
            if upstream_path is None:
                assert upstream.calls == []
            else:
                assert len(upstream.calls) == 1
                assert upstream.calls[0][0] == upstream_path

    off, on = runs[False], runs[True]
    assert on["status"] == off["status"]
    assert on["body"] == off["body"]
    assert on["upstream_calls"] == off["upstream_calls"]

    # The correlation contract is the only allowed application-header
    # difference. The frozen transport date makes all other headers exact.
    differing_headers = {
        name
        for name in set(off["headers"]) | set(on["headers"])
        if off["headers"].get(name) != on["headers"].get(name)
    }
    assert differing_headers <= {"x-citadel-trace-id"}
    assert len(off["headers"]["x-citadel-trace-id"]) == 1
    uuid.UUID(off["headers"]["x-citadel-trace-id"][0])
    assert on["headers"]["x-citadel-trace-id"] == ["provider-fixture"]


class _WireWriter:
    def __init__(self):
        self.events = []

    def write(self, data):
        self.events.append(("body", bytes(data)))
        return len(data)

    def flush(self):
        self.events.append(("flush",))


def _wait_rows(handler, timeout=5.0):
    """Deferred completion (V07): the outcome row is finalized on the parse
    worker; bounded-wait for it instead of racing the worker thread."""
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if handler.server.store.rows:
            break
        _time.sleep(0.002)
    return handler.server.store.rows


class _WireStore:
    def __init__(self):
        self.rows = []

    def admit_stream_outcome(self, row):
        self.rows.append(row)
        return True


class _WireHandler:
    def __init__(self, enabled, path):
        self.path = path
        self.server = SimpleNamespace(
            config=SimpleNamespace(observability_wave1_enabled=enabled),
            store=_WireStore(),
        )
        self._boundary_identity = ("wire-correlation", "wire-instance")
        self._stream_trace = {"trace_id": "wire-correlation"}
        self.messages = []
        self.wfile = _WireWriter()

    def send_response(self, status):
        self.messages.append(("http.response.start", status))

    def send_header(self, name, value):
        self.messages.append(("header", name, value))

    def end_headers(self):
        self.messages.append(("headers.end",))


class _Reader:
    status = 200

    def __init__(self, chunks, content_type="text/event-stream"):
        self.headers = {"Content-Type": content_type}
        self._chunks = iter(chunks)

    def read(self, _size):
        return next(self._chunks, b"")


def _transcript(handler):
    return tuple(handler.messages), tuple(handler.wfile.events)


def test_relay_writer_messages_and_chunks_are_exactly_unchanged():
    chunks = (b"event: first\ndata: {\"n\":1}\n\n", b"event: second\ndata: {\"n\":2}\n\n")
    snapshots = []
    for enabled in (False, True):
        handler = _WireHandler(enabled, "/v1/responses")
        _relay_stream_response(
            handler,
            _Reader(chunks),
            headers={"X-Citadel-Trace-Id": "wire-correlation"},
        )
        snapshots.append((handler, _transcript(handler)))

    assert snapshots[0][1] == snapshots[1][1]
    assert snapshots[0][0].wfile.events == [
        ("body", chunks[0]),
        ("flush",),
        ("body", chunks[1]),
        ("flush",),
    ]
    assert _wait_rows(snapshots[1][0])


def test_messages_relay_uses_the_same_wire_transcript():
    chunks = (
        b"event: message_delta\ndata: {\"delta\":{\"text\":\"hi\"}}\n\n",
        b"event: message_stop\ndata: {}\n\n",
    )
    transcripts = []
    for enabled in (False, True):
        handler = _WireHandler(enabled, "/v1/messages")
        _relay_stream_response(handler, _Reader(chunks), headers={"X-Citadel-Trace-Id": "wire-correlation"})
        transcripts.append(_transcript(handler))
    assert transcripts[0] == transcripts[1]


def _generated_events():
    yield {"id": "fixture", "choices": [{"delta": {"content": "first"}}]}
    yield {"id": "fixture", "choices": [{"delta": {"content": "second"}}]}


def test_codex_generated_relay_preserves_event_chunk_order():
    transcripts = []
    for enabled in (False, True):
        handler = _WireHandler(enabled, "/v1/chat/completions")
        _sse_stream_response(
            handler,
            _generated_events(),
            headers={"X-Citadel-Trace-Id": "wire-correlation"},
        )
        transcripts.append((handler, _transcript(handler)))

    assert transcripts[0][1] == transcripts[1][1]
    body_writes = [event[1] for event in transcripts[0][0].wfile.events if event[0] == "body"]
    assert body_writes[-1] == b"data: [DONE]\n\n"
    assert len(body_writes) == 3
    assert _wait_rows(transcripts[1][0])


def test_nonstream_json_writer_messages_are_exactly_unchanged():
    transcripts = []
    for enabled in (False, True):
        handler = _WireHandler(enabled, "/v1/chat/completions")
        _json_response(
            handler,
            200,
            {"choices": [{"message": {"content": "hello"}}]},
            headers={"X-Citadel-Trace-Id": "wire-correlation"},
            served=True,
        )
        transcripts.append(_transcript(handler))
    assert transcripts[0] == transcripts[1]


def _cancelled_events():
    yield {"id": "fixture", "choices": [{"delta": {"content": "first"}}]}
    raise asyncio.CancelledError()


def test_cancellation_decision_and_partial_wire_transcript_are_unchanged():
    results = []
    for enabled in (False, True):
        handler = _WireHandler(enabled, "/v1/chat/completions")
        with pytest.raises(asyncio.CancelledError):
            _sse_stream_response(
                handler,
                _cancelled_events(),
                headers={"X-Citadel-Trace-Id": "wire-correlation"},
            )
        results.append((handler, _transcript(handler)))

    assert results[0][1] == results[1][1]
    assert all(
        b"[DONE]" not in event[1]
        for event in results[0][0].wfile.events
        if event[0] == "body"
    )
    assert _wait_rows(results[1][0])


def test_retry_decision_and_final_body_are_unchanged(provider_path, monkeypatch):
    monkeypatch.setattr(
        BaseHTTPRequestHandler,
        "date_time_string",
        lambda self, timestamp=None: "Thu, 01 Jan 1970 00:00:00 GMT",
    )
    failed = {"error": {"message": "quota"}, "usage": {"prompt_tokens": 2, "completion_tokens": 0}}
    outcomes = []
    for enabled in (False, True):
        with provider_path(
            pooled=True,
            replies=[(429, failed), (200, V05_CHAT)],
            enabled=enabled,
        ) as (server, _store, upstream):
            status, fields, body = inference(server)
            outcomes.append((status, _header_map(fields), body, list(upstream.calls)))

    off, on = outcomes
    assert on[0] == off[0] == 200
    assert on[2] == off[2]
    assert on[3] == off[3]
    differing_headers = {
        name
        for name in set(off[1]) | set(on[1])
        if off[1].get(name) != on[1].get(name)
    }
    assert differing_headers <= {"x-citadel-trace-id"}
    assert len(off[1]["x-citadel-trace-id"]) == 1
    uuid.UUID(off[1]["x-citadel-trace-id"][0])
    assert on[1]["x-citadel-trace-id"] == ["v05"]
    assert len(off[3]) == 2
