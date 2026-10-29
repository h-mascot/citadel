"""V07 fast-path regression tests: bulk-feed engagement, replay guards,
clean-skip soundness, and inline finish ownership (2026-10-29 perf work).

The b7b810d fast path never engaged for bulk relay feeds: the 2 KiB oversize
check ran before any line was consumed, so any feed larger than 2 KiB
replayed per-character. These tests pin the corrected contract.
"""
from __future__ import annotations

import json
import threading

from lmo.obs_workers import _ObservableHandle, start_pool
from lmo.stream_observability import StreamObserver
from lmo.usage_sse import UsageSSEParser


def _feed_all(observer_or_parser, data: bytes, chunk: int):
    for i in range(0, len(data), chunk):
        observer_or_parser.feed(data[i:i + chunk])


def _stream_body(n_events: int = 40) -> bytes:
    frames = []
    for index in range(n_events):
        event = {
            "id": "fixture",
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": f"chunk-{index:05d}"},
                    "finish_reason": None,
                }
            ],
        }
        frames.append(b"data: " + json.dumps(event, sort_keys=True,
                                             separators=(",", ":")).encode() + b"\n\n")
    body = b"".join(frames) + b"data: [DONE]\n\n"
    assert len(body) > 4096
    return body


def test_bulk_feed_stays_on_fast_path():
    """A single feed larger than _FAST_MAX_EVENT must not force replay."""
    body = _stream_body()
    framed = body[: body.rindex(b"data: [DONE]")]
    for adapter in ("openai-chat-v1", "anthropic-messages-v1"):
        fast = StreamObserver(adapter)
        # Feeding every framed chunk in ONE bulk call: the fast path must
        # still be armed afterwards (no wholesale per-char replay). The
        # trailing [DONE] sentinel is invalid JSON and legitimately disarms.
        fast.feed(framed)
        assert fast._fast_segments is not None, "bulk feed forced a replay"
        machine = StreamObserver(adapter)
        machine._fast_segments = None  # force the per-char machine
        _feed_all(machine, body, 64)
        fast.feed(body[len(framed):])
        assert fast.finish("eof") == machine.finish("eof")


def test_bulk_feed_usage_parser_clean_skip():
    body = _stream_body()
    seen_fast, seen_machine = [], []
    fast = UsageSSEParser(seen_fast.append)
    machine = UsageSSEParser(seen_machine.append)
    machine._fast_segments = None
    fast.feed(body)
    _feed_all(machine, body, 64)
    fast.finish()
    machine.finish()
    assert seen_fast == seen_machine == []


def test_done_sentinel_is_machine_evidence():
    """Invalid JSON (the [DONE] sentinel) must replay, never clean-skip."""
    case = b"data: [DONE]\n\n"
    for adapter in ("openai-chat-v1", "openai-responses-v1"):
        fast = StreamObserver(adapter)
        machine = StreamObserver(adapter)
        machine._fast_segments = None
        fast.feed(case)
        machine.feed(case)
        assert fast.finish("eof") == machine.finish("eof")


def test_error_object_replays_to_machine():
    """A non-scalar at a wanted path (error object) is terminal evidence."""
    case = b'data: {"error":{"message":"upstream exploded"}}\n\n'
    for adapter in ("openai-chat-v1", "openai-responses-v1"):
        fast = StreamObserver(adapter)
        machine = StreamObserver(adapter)
        machine._fast_segments = None
        for parser in (fast, machine):
            _feed_all(parser, case, 7)
        machine_result = machine.finish("eof")
        assert machine_result["upstream_stream_outcome"] == "failed"
        assert fast.finish("eof") == machine_result


def test_long_line_falls_back():
    """A single line beyond the cap still replays through the machine."""
    long_line = b'data: {"v":"' + b"a" * 4096 + b'"}\n\n'
    fast = StreamObserver("openai-chat-v1")
    machine = StreamObserver("openai-chat-v1")
    machine._fast_segments = None
    for parser in (fast, machine):
        _feed_all(parser, long_line, 8192)
    # The over-long line was replayed (never clean-skipped) and the two
    # paths agree on the outcome.
    assert fast.finish("eof") == machine.finish("eof")


def test_clean_skip_sound_bounds():
    """Depth/long-atom payloads never clean-skip (they replay exactly)."""
    deep = b"data: " + b"[" * 40 + b"]" * 40 + b"\n\n"
    long_atom = b'data: {"v":"' + b"x" * 100 + b'"}\n\n'
    for case in (deep, long_atom):
        fast = StreamObserver("openai-chat-v1")
        machine = StreamObserver("openai-chat-v1")
        machine._fast_segments = None
        for parser in (fast, machine):
            _feed_all(parser, case, 5)
        assert fast.finish("eof") == machine.finish("eof")


def test_inline_finish_when_no_pending_tasks():
    """finish() runs on the caller thread when the pool owns nothing."""
    start_pool()
    calls = []

    class Target:
        def __init__(self):
            self.lock_held_by = None

        def feed(self, data):
            calls.append(("feed", threading.get_ident(), data))

        def finish(self, reason="eof"):
            calls.append(("finish", threading.get_ident(), reason))
            return {"ok": True}

    handle = _ObservableHandle(Target(), "feed", finish_method="finish",
                               finish_uses_result=True)
    caller = threading.get_ident()
    # No feed was ever enqueued: finish must run inline on this thread.
    assert handle.finish("eof") == {"ok": True}
    assert calls == [("finish", caller, "eof")]


def test_pooled_finish_waits_for_pending_feed():
    """With an in-flight feed, finish joins the worker (serialized parser)."""
    start_pool()
    started = threading.Event()
    release = threading.Event()

    class Slow:
        def feed(self, data):
            started.set()
            release.wait(timeout=5)

        def finish(self, reason="eof"):
            return {"drained": True}

    handle = _ObservableHandle(Slow(), "feed", finish_method="finish",
                               finish_uses_result=True)
    handle.call(b"x")
    worker = threading.Thread(target=handle.finish, kwargs={"reason": "eof"})
    worker.start()
    started.wait(timeout=5)
    with handle._pending_lock:
        # The feed is still in flight: an inline finish must NOT be taken.
        assert handle._pending >= 1
    release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
