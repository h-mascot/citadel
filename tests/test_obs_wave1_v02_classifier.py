import pytest

from lmo.stream_observability import StreamObserver


FIXTURES = [
    ("openai-chat-v1", b': heartbeat\r\ndata: {"choices":[{"delta":{"content":"caf\xc3\xa9"}}]}\r\n\r\ndata: [DONE]\r\n\r\n', "completed"),
    ("openai-responses-v1", b'data: {"type":\ndata: "response.completed","response":{"status":"completed"}}\n\n', "completed"),
    ("openai-responses-v1", b'data: {"type":"response.failed"}\n\n', "failed"),
    ("openai-responses-v1", b'data: {"type":"response.incomplete"}\n\n', "incomplete"),
    ("anthropic-messages-v1", b'event: message_stop\ndata: {"type":"message_stop"}\n\n', "completed"),
    ("anthropic-messages-v1", b'data: {"type":"error","error":{"message":"secret"}}\n\n', "failed"),
    ("google-generate-content-v1", b'data: {"candidates":[{"finishReason":"STOP"}],"usageMetadata":{"totalTokenCount":8}}\n\n', "completed"),
    ("google-generate-content-v1", b'data: {"candidates":[{"finishReason":"MAX_TOKENS"}]}\n\n', "incomplete"),
    ("codex-generated-chat-v1", b'data: {"choices":[{"finish_reason":"tool_calls"}]}\n\n', "completed"),
]


def observe(adapter, chunks, reason="eof"):
    observer = StreamObserver(adapter)
    for chunk in chunks:
        observer.feed(chunk)
    return observer.finish(reason)


@pytest.mark.parametrize("adapter,body,outcome", FIXTURES)
def test_chunk_partition_invariance(adapter, body, outcome):
    expected = observe(adapter, [body])
    assert expected["upstream_stream_outcome"] == outcome
    assert expected["observation_status"] == "complete"
    assert observe(adapter, [bytes([byte]) for byte in body]) == expected
    for offset in range(len(body) + 1):
        assert observe(adapter, [body[:offset], body[offset:]]) == expected


@pytest.mark.parametrize("body,outcome,reason", [
    (b"", "truncated", "missing_terminal_event"),
    (b'data: {"type":"response.completed"}\n\ndata: {', "truncated", "partial_frame"),
    (b'data: {"type":"response.completed"}\n\ndata: {"type":"response.failed"}\n\n', "incomplete", "conflicting_terminal_events"),
])
def test_missing_partial_and_conflicting_terminal(body, outcome, reason):
    result = observe("openai-responses-v1", [body])
    assert result["upstream_stream_outcome"] == outcome
    assert result["upstream_termination_reason"] == reason


@pytest.mark.parametrize("reason,outcome", [("eof", "completed"), ("upstream_error", "upstream_error"), ("client_closed", "client_closed"), ("cancelled", "incomplete")])
def test_terminal_evidence_survives_termination(reason, outcome):
    result = observe("openai-chat-v1", [b"data: [DONE]\n\n"], reason)
    assert result["upstream_stream_outcome"] == outcome
    assert result["provider_terminal_kind"] == "completed"


def test_repeated_evidence_and_seal():
    observer = StreamObserver("openai-responses-v1")
    observer.event({"type": "response.completed"})
    observer.event({"type": "response.completed"})
    first = observer.finish()
    observer.event({"type": "response.failed"})
    assert observer.finish("upstream_error") == first
    first["upstream_stream_outcome"] = "changed"
    assert observer.finish()["upstream_stream_outcome"] == "completed"


def test_large_content_is_not_retained():
    observer = StreamObserver("openai-chat-v1")
    observer.feed(b'data: {"choices":[{"delta":{"content":"')
    for _ in range(200):
        observer.feed(b"x" * 8192)
    observer.feed(b'"}}]}\n\ndata: [DONE]\n\n')
    assert observer.finish()["upstream_stream_outcome"] == "completed"


@pytest.mark.parametrize("body,status", [
    (b'data: {' + b'"x":{' * 65, "limited"),
    (b'data: {"type":"' + b'x' * 300, "limited"),
    (b'data: {"type":invalid}\n\n', "degraded"),
    (b'data: {"x":"\\q"}\n\n', "degraded"),
    (b'data: \xff', "degraded"),
])
def test_parser_faults_degrade_observation(body, status):
    result = observe("openai-responses-v1", [body])
    assert result["upstream_stream_outcome"] == "incomplete"
    assert result["observation_status"] == status


def test_unknown_and_synthetic_codex_marker_do_not_fabricate_completion():
    assert observe("future", [b"data: [DONE]\n\n"])["observation_status"] == "unsupported"
    assert observe("codex-generated-chat-v1", [b"data: [DONE]\n\n"])["upstream_stream_outcome"] == "truncated"


def test_conflicting_candidates_cannot_overwrite_evidence():
    body = b'data: {"candidates":[{"finishReason":"STOP"},{"finishReason":"MAX_TOKENS"}]}\n\n'
    for chunks in ([body], [bytes([byte]) for byte in body]):
        result = observe("google-generate-content-v1", chunks)
        assert result["upstream_stream_outcome"] == "incomplete"
        assert result["upstream_termination_reason"] == "conflicting_terminal_events"


def test_retained_state_bound():
    import sys

    observer = StreamObserver("openai-responses-v1")
    observer.feed(b'data: ' + (b'{"' + b'x' * 120 + b'":') * 31)
    def size(value, seen=None):
        seen = seen if seen is not None else set()
        if id(value) in seen:
            return 0
        seen.add(id(value))
        total = sys.getsizeof(value)
        if isinstance(value, dict):
            total += sum(size(k, seen) + size(v, seen) for k, v in value.items())
        elif isinstance(value, (list, tuple)):
            total += sum(size(v, seen) for v in value)
        elif hasattr(value, '__dict__'):
            total += size(vars(value), seen)
        return total
    assert size(observer) < 64 * 1024


@pytest.mark.parametrize("tail", [b"\xff", b"\xc3x", b"\xe2\x82x", b"\xed\xa0\x80", b"\xf0\x80\x80\x80"])
def test_invalid_utf8_preserves_valid_prefix_across_all_partitions(tail):
    body = b'data: {"type":"response.completed"}\n\n' + tail
    expected = observe("openai-responses-v1", [body])
    assert expected["provider_terminal_kind"] == "completed"
    assert expected["observation_status"] == "degraded"
    assert observe("openai-responses-v1", [bytes([byte]) for byte in body]) == expected
    for offset in range(len(body) + 1):
        assert observe("openai-responses-v1", [body[:offset], body[offset:]]) == expected
