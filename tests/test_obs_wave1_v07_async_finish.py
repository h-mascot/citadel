"""V07 deferred-completion tests: async finish, feed coalescing, and the
bounded exactly-once finalize barrier (2026-10-30 perf work).

The deferred-completion chain moves parser finish + row finalization onto
the parse worker so the handler never blocks on the drain. These tests pin
the ordering contracts: continuation runs on the worker, the ledger/attempt
barrier orders sealing after finalization, the tail admits exactly one row
per request even on worker failure or barrier timeout, and coalesced feeds
stay byte-identical to the per-feed machine.
"""
from __future__ import annotations

import json
import threading

from lmo.obs_workers import _ObservableHandle, start_pool
from lmo.stream_observability import StreamObserver
from lmo.usage_sse import UsageSSEParser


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
    return b"".join(frames) + b"data: [DONE]\n\n"


def test_finish_async_runs_continuation_on_worker():
    """finish_async publishes the result to a worker-thread continuation."""
    start_pool()
    caller = threading.get_ident()
    seen = {}

    class Target:
        def feed(self, data):
            seen.setdefault("feed_thread", threading.get_ident())

        def finish(self, reason="eof"):
            seen["finish_thread"] = threading.get_ident()
            return {"outcome": "completed"}

    handle = _ObservableHandle(Target(), "feed", finish_method="finish",
                               finish_uses_result=True)
    done = threading.Event()

    def continuation(result):
        seen["result"] = result
        seen["continuation_thread"] = threading.get_ident()
        done.set()

    handle.call(b"data: x\n\n")
    assert handle.finish_async(("eof",), continuation) is True
    assert done.wait(timeout=5), "continuation never ran"
    assert seen["result"] == {"outcome": "completed"}
    assert seen["feed_thread"] != caller
    assert seen["continuation_thread"] == seen["feed_thread"]
    assert handle.wait_once(timeout=1.0) is True


def test_finish_async_inline_when_pool_owns_nothing():
    """With no pending task the caller is the sole owner: finish_async
    returns False and the caller must service the finish itself."""
    start_pool()
    calls = []

    class Target:
        def feed(self, data):
            calls.append(("feed", data))

        def finish(self, reason="eof"):
            calls.append(("finish", reason))
            return {"inline": True}

    handle = _ObservableHandle(Target(), "feed", finish_method="finish",
                               finish_uses_result=True)
    assert handle.finish_async(("eof",), lambda result: calls.append(("cont", result))) is False
    # The caller services the finish inline; no continuation ever runs.
    assert handle.finish("eof") == {"inline": True}
    assert ("cont", {"inline": True}) not in calls


def test_run_async_observes_prior_finish_result():
    """run_async schedules after previously queued tasks (same queue FIFO)."""
    start_pool()
    order = []

    class Target:
        def feed(self, data):
            order.append("feed")

        def finish(self, reason="eof"):
            order.append("finish")
            return {"value": 7}

    handle = _ObservableHandle(Target(), "feed", finish_method="finish",
                               finish_uses_result=True)
    handle.call(b"x")
    handle.finish_async(("eof",), lambda result: order.append(("cont", result)))
    tail_done = threading.Event()
    assert handle.run_async(lambda: (order.append("tail"), tail_done.set())[0] or None) is True
    assert tail_done.wait(timeout=5), "tail never ran"
    assert order == ["feed", "finish", ("cont", {"value": 7}), "tail"]


def test_coalesced_feeds_are_byte_identical():
    """Feeds joining an in-flight batch produce the same finish result as
    one-feed-per-task delivery through the pool."""
    start_pool()
    body = _stream_body()

    pooled = StreamObserver("openai-chat-v1")
    handle = _ObservableHandle(pooled, "feed", finish_method="finish",
                               finish_uses_result=True)
    # Hammer call() from a racing producer so batches coalesce while the
    # worker drains; per-handle ordering must keep the result identical.
    for i in range(0, len(body), 64):
        handle.call(body[i:i + 64])
    results = {}
    handle.finish_async(("eof",), lambda result: results.update(result))
    assert handle.wait_once(timeout=5.0) is True

    machine = StreamObserver("openai-chat-v1")
    machine._fast_segments = None  # force the per-character machine
    for i in range(0, len(body), 64):
        machine.feed(body[i:i + 64])
    assert results == machine.finish("eof")

    from lmo import obs_workers
    stats = obs_workers.stats()
    assert stats["coalesced"] > 0


class _FakeStore:
    def __init__(self):
        self.rows = []
        self.lock = threading.Lock()

    def admit_stream_outcome(self, row):
        with self.lock:
            self.rows.append(row)
        return True


class _FakeLedger:
    """Minimal ledger surface used by _StreamLifecycle._finish_tail."""

    def __init__(self):
        self.summaries = []
        self.evidence = []
        self.waiters = []
        self.async_refs = 0

    def register_observation_waiter(self, waiter):
        self.waiters.append(waiter)

    def begin_async_observation(self):
        self.async_refs += 1

    def observation_complete(self):
        self.async_refs -= 1

    def serving_stream_evidence(self):
        return None

    def serving_attempt_ordinal(self):
        return 1

    def attach_stream_evidence(self, evidence):
        self.evidence.append(evidence)
        return True

    def attach_stream_summary(self, summary):
        from lmo.usage_ledger import RequestLedger  # noqa: F401  (shape note)
        self.summaries.append(summary)
        return True


class _FakeHandler:
    _boundary_identity = ("public-id", "instance-id")
    _stream_trace = {"trace_id": "trace-1"}
    _stream_attempt_ordinal = 1

    def __init__(self):
        self.server = type("Server", (), {"store": _FakeStore()})()
        self._ledger = _FakeLedger()


def _wait_barrier(lifecycle, timeout=5.0):
    assert lifecycle.wait_finalized(timeout) is True, "deferred tail never finalized"


def test_lifecycle_deferred_tail_row_on_worker_thread():
    """finish() returns without blocking; the outcome row is built and
    attached on the parse worker after the queued feeds drain."""
    start_pool()
    from lmo.server import _StreamLifecycle

    handler = _FakeHandler()
    lifecycle = _StreamLifecycle(handler, "openai-chat-v1")
    body = _stream_body()
    for i in range(0, len(body), 128):
        lifecycle.feed(body[i:i + 128])
    # Real relays finalize the upstream body at EOF before the handler's
    # completion boundary; mirror that ordering here.
    lifecycle.end_upstream()
    lifecycle.finish("completed", "final_send_completed")
    _wait_barrier(lifecycle)

    assert len(handler._ledger.summaries) == 1
    row = handler._ledger.summaries[0]
    assert row["downstream_stream_outcome"] == "completed"
    assert row["correlation_id"] == "public-id"
    assert row["trace_id"] == "trace-1"
    assert row["upstream_stream_outcome"] == "completed"  # [DONE] terminal


def test_lifecycle_client_closed_midstream_row():
    start_pool()
    from lmo.server import _StreamLifecycle

    handler = _FakeHandler()
    lifecycle = _StreamLifecycle(handler, "openai-chat-v1")
    body = _stream_body()
    for i in range(0, len(body) // 2, 64):
        lifecycle.feed(body[i:i + 64])
    lifecycle.delivery_error(ConnectionResetError())
    _wait_barrier(lifecycle)

    assert len(handler._ledger.summaries) == 1
    row = handler._ledger.summaries[0]
    assert row["downstream_stream_outcome"] == "client_closed"
    # A mid-stream close must never claim a completed upstream body.
    assert row["upstream_stream_outcome"] != "completed"


def test_lifecycle_exactly_one_row_on_worker_failure():
    """If the observer finish itself explodes on the worker, the tail must
    still persist exactly one honest degraded row (never zero, never two)."""
    start_pool()
    from lmo.server import _StreamLifecycle

    handler = _FakeHandler()
    lifecycle = _StreamLifecycle(handler, "openai-chat-v1")
    lifecycle.feed(b"data: {\"choices\":[{\"finish_reason\":null}]}\n\n")

    def boom(reason="eof"):
        raise RuntimeError("observer exploded")

    lifecycle.observer.finish = boom
    lifecycle.finish("completed", "final_send_completed")
    _wait_barrier(lifecycle)

    rows = handler._ledger.summaries + handler.server.store.rows
    assert len(rows) == 1, f"expected exactly one row, got {rows}"
    assert rows[0]["observation_status"] == "error"
    assert rows[0]["upstream_stream_outcome"] == "incomplete"


def test_lifecycle_barrier_timeout_admits_degraded_row_once():
    """Barrier timeout: the row still lands exactly once, and a late async
    tail must not admit a second copy (exactly-once finalize)."""
    start_pool()
    from lmo.server import _StreamLifecycle

    handler = _FakeHandler()
    lifecycle = _StreamLifecycle(handler, "openai-chat-v1")
    lifecycle.feed(b"data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\n")

    release = threading.Event()
    original_finish = lifecycle.observer.finish

    def slow_finish(reason="eof"):
        release.wait(timeout=10)
        return original_finish(reason)

    lifecycle.observer.finish = slow_finish
    lifecycle.end_upstream()
    lifecycle.finish("completed", "final_send_completed")
    # Registered barrier times out while the worker is parked.
    assert lifecycle.wait_finalized(0.01) is False
    release.set()
    assert lifecycle.wait_finalized(5.0) is True

    rows = handler._ledger.summaries + handler.server.store.rows
    assert len(rows) == 1, f"exactly-once violated: {rows}"
    assert rows[0]["downstream_stream_outcome"] == "completed"
    # No [DONE] terminal was fed: honest classification is truncated
    # (missing_terminal_event), never a fabricated completion.
    assert rows[0]["upstream_stream_outcome"] == "truncated"


def test_deferred_seal_after_async_observation():
    """finish_pending defers while observation work is in flight (handler
    never waits); the LAST completing observation callback seals, and the
    sealed row carries BOTH the usage evidence and the stream summary."""
    start_pool()
    import time as _time
    from lmo.server import _StreamLifecycle
    from lmo.usage_ledger import ObservedResponse, RequestLedger

    submitted = []

    class _Writer:
        def submit(self, record, request_summary=None):
            submitted.append((dict(record), dict(request_summary) if request_summary else None))
            return True

    handler = _FakeHandler()
    ledger = RequestLedger(_Writer(), {"trace_id": "t", "request_instance_id": "i"})
    handler._ledger = ledger
    attempt = ledger.begin(provider="p", route_id="r", protocol_adapter="openai-chat-v1",
                           model_requested="m")
    attempt.response_mode = "stream"
    attempt.http_status = 200
    attempt.applicability = "served"

    lifecycle = _StreamLifecycle(handler, "openai-chat-v1")
    body = _stream_body(12)
    tail_usage = (b"data: {\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":7,"
                  b"\"total_tokens\":12}}\n\ndata: [DONE]\n\n")

    class _Response:
        def __init__(self):
            self.chunks = [body[i:i + 96] for i in range(0, len(body), 96)] + [tail_usage, b""]

        def read(self, *args):
            return self.chunks.pop(0) if self.chunks else b""

        def close(self):
            pass

    observed = ObservedResponse(_Response(), attempt)
    while True:
        data = observed.read()
        lifecycle.feed(data)
        if not data:
            break
    lifecycle.end_upstream()
    observed.close()
    lifecycle.finish("completed", "final_send_completed")

    ledger.finish_pending()  # defers: observation refs still in flight
    assert submitted == [], "handler-side seal must not wait or submit"
    assert ledger._async_observation_refs >= 1

    deadline = _time.monotonic() + 5.0
    while _time.monotonic() < deadline and not submitted:
        _time.sleep(0.002)
    assert submitted, "deferred seal never ran"
    record, summary = submitted[0]
    assert record["input_tokens"] == 5 and record["output_tokens"] == 7
    assert summary is not None
    assert summary["downstream_stream_outcome"] == "completed"
    assert summary["upstream_stream_outcome"] == "completed"
    assert record["downstream_stream_outcome"] == "completed"
    assert record["upstream_stream_outcome"] == "completed"
    assert ledger._async_observation_refs == 0


def test_attempt_barrier_orders_seal_after_async_parse():
    start_pool()
    from lmo.usage_ledger import Attempt, ObservedResponse, RequestLedger

    class _Writer:
        def submit(self, record, request_summary=None):
            self.record = record
            return True

    writer = _Writer()
    ledger = RequestLedger(writer, {"trace_id": "t", "request_instance_id": "i"})
    attempt = ledger.begin(provider="p", route_id="r", protocol_adapter="openai-chat-v1",
                           model_requested="m")
    attempt.response_mode = "stream"
    attempt.http_status = 200
    attempt.applicability = "served"

    body = _stream_body(12)
    tail_usage = (
        b"data: {\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":7,"
        b"\"total_tokens\":12}}\n\ndata: [DONE]\n\n"
    )

    class _Response:
        def __init__(self):
            self.chunks = [body[i:i + 96] for i in range(0, len(body), 96)] + [tail_usage, b""]

        def read(self, *args):
            return self.chunks.pop(0) if self.chunks else b""

        def close(self):
            pass

    observed = ObservedResponse(_Response(), attempt)
    while True:
        data = observed.read()
        if not data:
            break
    observed.close()  # async finish: parser status lands on the worker

    sealed = attempt.finish(downstream_applicability="served")
    # No stream lifecycle is attached in this test, so a served stream with
    # no upstream outcome seals as 'unsupported' — pre-existing semantics.
    # The barrier contract under test: the deferred parser finalization
    # landed BEFORE the seal, so collected usage is in the row.
    assert sealed["observation_status"] in ("complete", "unsupported")
    # Snapshot field names are input_tokens/output_tokens; the barrier
    # contract under test is that the deferred parser finalization landed
    # BEFORE the seal, so collected usage is in the row.
    assert sealed.get("input_tokens") == 5 and sealed.get("output_tokens") == 7, sealed
