"""V09: actual relay execution, independent reader/sender terminal facts."""
from io import BytesIO
from types import SimpleNamespace
import pytest
from lmo.server import _relay_stream_response, _sse_stream_response
from test_obs_wave1_v01_boundary import boundary, request


class Store:
    def __init__(self):
        self.rows = []
    def admit_stream_outcome(self, row):
        self.rows.append(row)
        return True


class Handler:
    path = '/v1/responses'
    _boundary_identity = ('public', 'instance')
    def __init__(self, writer=None):
        self.server = SimpleNamespace(config=SimpleNamespace(observability_wave1_enabled=True), store=Store())
        self.wfile = writer or BytesIO()
    def send_response(self, status):
        self.status = status
    def send_header(self, *args):
        pass
    def end_headers(self):
        pass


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


def _await_observation_rows(store, ledger_writer=None, expected=1, timeout=5.0):
    """Deferred completion (V07): attempt/outcome rows are sealed and
    submitted by the last completing parse-worker callback, after the
    handler returns. Bounded-wait for them; drains alone no longer imply
    rows are visible."""
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if ledger_writer is not None:
            ledger_writer.drain(timeout=10)
        store.drain_stream_outcomes(timeout=10)
        rows = store.request_stream_outcomes()
        if len(rows) >= expected:
            return rows
        _time.sleep(0.002)
    return store.request_stream_outcomes()


def _wait_submissions(writer, expected=1, timeout=5.0):
    """Deferred completion (V07): the ledger seal+submit runs on the parse
    worker; bounded-wait for the writer submissions."""
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if len(writer.submissions) >= expected:
            break
        _time.sleep(0.002)
    return writer.submissions


class Reader:
    status = 200
    headers = {}
    def __init__(self, chunks):
        self.chunks = iter(chunks)
    def read(self, size):
        value = next(self.chunks, b'')
        if isinstance(value, BaseException):
            raise value
        return value


DONE = b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed"}}\n\n'


def test_terminal_evidence_survives_actual_reader_failure():
    handler = Handler()
    with pytest.raises(OSError):
        _relay_stream_response(handler, Reader([DONE, OSError('read failed')]))
    [row] = _wait_rows(handler)
    assert row['upstream_stream_outcome'] == 'upstream_error'
    assert row['provider_terminal_kind'] == 'completed'
    assert row['downstream_stream_outcome'] == 'incomplete'
    assert handler.wfile.getvalue() == DONE


def test_send_disconnect_is_not_an_upstream_transport_error():
    class BrokenWriter:
        def write(self, data):
            raise BrokenPipeError()
    handler = Handler(BrokenWriter())
    _relay_stream_response(handler, Reader([DONE]))
    [row] = _wait_rows(handler)
    assert row['upstream_stream_outcome'] == 'client_closed'
    assert row['provider_terminal_kind'] == 'completed'
    assert row['downstream_stream_outcome'] == 'client_closed'


def test_codex_final_send_failure_keeps_completed_upstream():
    class FinalFlush(BytesIO):
        def flush(self):
            if self.getvalue().endswith(b'data: [DONE]\n\n'):
                raise BrokenPipeError()
    handler = Handler(FinalFlush())
    _sse_stream_response(handler, iter([{'choices':[{'finish_reason':'stop','delta':{}}]}]))
    [row] = _wait_rows(handler)
    assert row['upstream_stream_outcome'] == 'completed'
    assert row['downstream_stream_outcome'] == 'client_closed'


def test_codex_summary_uses_native_incomplete_turn_evidence():
    from lmo.usage_ledger import RequestLedger

    class Writer:
        def __init__(self):
            self.submissions = []

        def submit(self, record, request_summary=None):
            self.submissions.append((record, request_summary))

    handler = Handler()
    writer = Writer()
    owner = RequestLedger(writer, {'request_instance_id': 'instance', 'trace_id': 'public'})
    handler._ledger = owner
    attempt = owner.begin(
        provider='codex',
        route_id='route',
        protocol_adapter='codex-app-server-v2',
        model_requested='requested',
        model_resolved='resolved',
        upstream_model='wire',
    )
    attempt.http_status = 200
    attempt.response_mode = 'stream'
    attempt.record.update(
        upstream_stream_outcome='incomplete',
        provider_terminal_kind='incomplete',
        upstream_termination_reason='provider_reported_incomplete',
    )
    owner.mark_served()

    _sse_stream_response(
        handler,
        iter([{'choices': [{'delta': {}, 'finish_reason': 'stop'}]}]),
    )
    owner.finish_pending()
    _wait_submissions(writer)

    [summary] = [summary for _, summary in writer.submissions if summary is not None]
    assert summary['upstream_stream_outcome'] == 'incomplete'


def test_codex_summary_uses_serving_ledger_ordinal_after_retry():
    from lmo.server import _StreamLifecycle
    from lmo.usage_ledger import RequestLedger

    class Writer:
        def __init__(self):
            self.submissions = []

        def submit(self, record, request_summary=None):
            self.submissions.append((record, request_summary))

    handler = Handler()
    writer = Writer()
    owner = RequestLedger(writer, {'request_instance_id': 'instance', 'trace_id': 'public'})
    handler._ledger = owner
    rejected = owner.begin(
        provider='codex',
        route_id='first-profile',
        protocol_adapter='codex-app-server-v2',
        model_requested='requested',
        model_resolved='resolved',
        upstream_model='wire',
        account_id_snapshot='first-profile',
    )
    rejected.http_status = 429
    rejected.response_mode = 'stream'
    rejected.finish(error='rate_limited', downstream_applicability='not_forwarded')
    serving = owner.begin(
        provider='codex',
        route_id='second-profile',
        protocol_adapter='codex-app-server-v2',
        model_requested='requested',
        model_resolved='resolved',
        upstream_model='wire',
        account_id_snapshot='second-profile',
    )
    serving.http_status = 200
    serving.response_mode = 'stream'
    owner.mark_served()
    handler._stream_attempt_ordinal = 0

    observation = _StreamLifecycle(handler, 'codex-generated-chat-v1')
    observation.upstream = {
        'upstream_stream_outcome': 'completed',
        'provider_terminal_kind': 'completed',
        'upstream_termination_reason': None,
        'observation_status': 'complete',
        'observation_reason': None,
    }
    observation.finish('completed', 'final_send_completed')
    owner.finish_pending()
    # rejected + serving both seal: wait for both submissions, not just any.
    _wait_submissions(writer, expected=2)

    [summary] = [summary for _, summary in writer.submissions if summary is not None]
    assert summary['attempt_ordinal'] == 2


def test_stream_summary_is_submitted_atomically_with_serving_attempt():
    from lmo.server import _StreamLifecycle
    from lmo.usage_ledger import RequestLedger

    class Writer:
        def __init__(self):
            self.submissions = []

        def submit(self, record, request_summary=None):
            self.submissions.append((record, request_summary))

    writer = Writer()
    handler = Handler()
    owner = RequestLedger(writer, {'request_instance_id': 'instance', 'trace_id': 'public'})
    handler._ledger = owner
    attempt = owner.begin(
        provider='codex',
        route_id='route',
        protocol_adapter='codex-app-server-v2',
        model_requested='requested',
        model_resolved='resolved',
        upstream_model='wire',
    )
    attempt.http_status = 200
    attempt.response_mode = 'stream'
    owner.mark_served()
    owner.downstream_finished('completed')

    observation = _StreamLifecycle(handler, 'codex-generated-chat-v1')
    observation.upstream = {
        'upstream_stream_outcome': 'completed',
        'provider_terminal_kind': 'completed',
        'upstream_termination_reason': None,
        'observation_status': 'complete',
        'observation_reason': None,
    }
    observation.finish('completed', 'final_send_completed')
    owner.finish_pending()
    _wait_submissions(writer)

    assert handler.server.store.rows == []
    [(record, summary)] = writer.submissions
    assert summary is not None
    assert summary['attempt_ordinal'] == record['attempt_ordinal'] == 1


def test_non_disconnect_send_failure_is_failed():
    class BadWriter:
        def write(self, data):
            raise ValueError('sender')
    handler = Handler(BadWriter())
    with pytest.raises(ValueError):
        _relay_stream_response(handler, Reader([DONE]))
    [row] = _wait_rows(handler)
    assert row['upstream_stream_outcome'] == 'incomplete'
    assert row['downstream_stream_outcome'] == 'failed'


def test_real_responses_path_byte_parity_and_single_summary(boundary):
    payload = b'{"model":"test/model","stream":true,"input":"hello"}'
    results = []
    for enabled in (False, True):
        with boundary(enabled=enabled, endpoint_kind='openai-responses') as (server, store, upstream):
            status, _, data = request(server, method='POST', path='/v1/responses', body=payload)
            results.append((status, data))
            rows = _await_observation_rows(store, server.ledger_writer, expected=int(enabled))
            assert len(rows) == int(enabled)
            if enabled:
                assert rows[0]['upstream_stream_outcome'] == 'truncated'
                assert rows[0]['downstream_stream_outcome'] == 'completed'
    assert results[0] == results[1]


@pytest.mark.parametrize('fault', ['construction', 'feed', 'finish'])
def test_observer_faults_do_not_change_stream_bytes(monkeypatch, fault):
    import lmo.stream_observability as module
    original = module.StreamObserver
    class BrokenObserver:
        def __init__(self, adapter):
            if fault == 'construction':
                raise ValueError('observer')
            self.inner = original(adapter)
        def feed(self, data):
            if fault == 'feed':
                raise ValueError('observer')
            self.inner.feed(data)
        def finish(self, reason):
            if fault == 'finish':
                raise ValueError('observer')
            return self.inner.finish(reason)
    monkeypatch.setattr(module, 'StreamObserver', BrokenObserver)
    handler = Handler()
    _relay_stream_response(handler, Reader([DONE]))
    assert handler.wfile.getvalue() == DONE
    [row] = _wait_rows(handler)
    assert row['observation_status'] == 'error'
    assert row['upstream_stream_outcome'] == 'incomplete'
    assert row['downstream_stream_outcome'] == 'completed'


def test_cancellation_propagates_without_claiming_client_disconnect():
    import asyncio
    def events():
        yield {'choices':[{'delta':{'content':'first'}}]}
        raise asyncio.CancelledError()
    handler = Handler()
    with pytest.raises(asyncio.CancelledError):
        _sse_stream_response(handler, events())
    [row] = _wait_rows(handler)
    assert row['upstream_stream_outcome'] == 'incomplete'
    assert row['downstream_stream_outcome'] == 'incomplete'
    assert not getattr(handler, '_client_disconnected', False)
    assert b'[DONE]' not in handler.wfile.getvalue()


def test_real_summary_waits_for_body_and_retains_context(boundary, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    with boundary(endpoint_kind='openai-responses') as (server, store, upstream):
        upstream.body_gate = threading.Event()
        persisted = []
        from lmo.server import LMOHandler
        committed = threading.Event()
        original_headers = LMOHandler.end_headers
        def end_headers(handler):
            original_headers(handler)
            if handler.path == '/v1/responses':
                committed.set()
        monkeypatch.setattr(LMOHandler, 'end_headers', end_headers)
        original = store.insert_attempt_usage
        def capture(record, *, request_summary=None):
            result = original(record, request_summary=request_summary)
            persisted.append((record, request_summary))
            return result
        monkeypatch.setattr(store, 'insert_attempt_usage', capture)
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(request, server, method='POST', path='/v1/responses', body=b'{"model":"test/model","stream":true,"input":"hello"}')
            # Receiving headers proves the downstream stream is committed,
            # while the gated upstream body cannot yet have finalized.
            assert committed.wait(timeout=5)
            assert not pending.done()
            assert persisted == []
            upstream.body_gate.set()
            assert pending.result(timeout=5)[0] == 200
        # Deferred completion (V07): the seal+submit runs on the parse
        # worker after the handler returns; bounded-wait for the capture.
        import time as _t
        _deadline = _t.monotonic() + 5.0
        while _t.monotonic() < _deadline and len(persisted) < 1:
            server.ledger_writer.drain(timeout=10)
            _t.sleep(0.002)
        assert len(persisted) == 1
        record, row = persisted[0]
        assert row is not None
        assert row['correlation_id'] == record['correlation_id']
        assert row['request_instance_id'] == record['request_instance_id']


def test_real_client_reset_stops_unfinished_upstream(boundary, monkeypatch):
    import socket
    import struct
    import threading
    import test_obs_wave1_v01_boundary as fixture_module
    # A reset before releasing a large body makes the existing write boundary
    # detect the disconnect without a competing request/socket reader.
    monkeypatch.setattr(fixture_module, 'SSE', b': heartbeat\n\n' * 20000)
    with boundary(endpoint_kind='openai-responses') as (server, store, upstream):
        upstream.body_gate = threading.Event()
        finalized = threading.Event()
        original = store.insert_attempt_usage
        def capture(record, *, request_summary=None):
            result = original(record, request_summary=request_summary)
            finalized.set()
            return result
        monkeypatch.setattr(store, 'insert_attempt_usage', capture)
        connection = socket.create_connection(('127.0.0.1', server.server_port), timeout=5)
        body = b'{"model":"test/model","stream":true,"input":"hi"}'
        connection.sendall(b'POST /v1/responses HTTP/1.0\r\nHost: localhost\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
        received = b''
        while b'\r\n\r\n' not in received:
            received += connection.recv(4096)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        connection.close()
        upstream.body_gate.set()
        assert finalized.wait(timeout=5)
        [row] = _await_observation_rows(store, server.ledger_writer)
        assert row['upstream_stream_outcome'] == 'client_closed'
        assert row['downstream_stream_outcome'] == 'client_closed'


def test_buffered_chat_observation_follows_existing_body_send(boundary, monkeypatch):
    from lmo import server as module
    from lmo.server import LMOHandler
    original_feed = module._StreamLifecycle.feed
    calls = []
    def feed(observer, data):
        # The real HTTP writer has already sent the original body bytes.
        # Wrap each request's exact writer rather than adding a send/flush.
        assert observer.handler._g3_body_written is True
        calls.append(data)
        return original_feed(observer, data)
    monkeypatch.setattr(module._StreamLifecycle, 'feed', feed)
    original_open = module.LMOHandler._open_upstream
    def open_upstream(handler, *args, **kwargs):
        result = original_open(handler, *args, **kwargs)
        original_write = handler.wfile.write
        handler._g3_body_written = False
        def write(data):
            result = original_write(data)
            if data.startswith(b'data: '):
                handler._g3_body_written = True
            return result
        handler.wfile.write = write
        return result
    monkeypatch.setattr(module.LMOHandler, '_open_upstream', open_upstream)
    with boundary(endpoint_kind='openai') as (server, store, upstream):
        import threading
        finalized = threading.Event()
        original_handle = LMOHandler.handle_one_request
        def handle(handler):
            try:
                return original_handle(handler)
            finally:
                finalized.set()
        monkeypatch.setattr(LMOHandler, 'handle_one_request', handle)
        status, _, data = request(server, method='POST', path='/v1/chat/completions', body=b'{"model":"test/model","stream":true,"messages":[{"role":"user","content":"hi"}]}')
        assert finalized.wait(timeout=5)
        assert status == 200
        assert server.ledger_writer.drain(timeout=10)
        assert len(calls) == 1
        assert calls[0] == data
        assert _await_observation_rows(store)[0]['upstream_stream_outcome'] == 'completed'


def test_native_http_terminal_evidence_attaches_to_serving_attempt(boundary, monkeypatch):
    import threading
    from lmo.server import LMOHandler
    finalized = threading.Event()
    original_handle = LMOHandler.handle_one_request

    def handle(handler):
        try:
            return original_handle(handler)
        finally:
            finalized.set()

    monkeypatch.setattr(LMOHandler, 'handle_one_request', handle)
    with boundary(endpoint_kind='openai') as (server, store, upstream):
        status, _, _ = request(
            server,
            method='POST',
            path='/v1/chat/completions',
            body=b'{"model":"test/model","stream":true,"messages":[{"role":"user","content":"hi"}]}',
        )
        assert status == 200
        assert finalized.wait(timeout=5)
        assert server.ledger_writer.drain()
        [summary] = _await_observation_rows(store)
        [attempt] = store.attempts_by_correlation_id(summary['correlation_id'])
        assert summary['upstream_stream_outcome'] == 'completed'
        assert attempt['upstream_stream_outcome'] == 'completed'


def test_inherited_final_flush_timeout_cannot_be_completed(boundary, monkeypatch):
    from lmo.server import LMOHandler
    original = LMOHandler._open_upstream
    def open_upstream(handler, *args, **kwargs):
        result = original(handler, *args, **kwargs)
        actual_flush = handler.wfile.flush
        def flush():
            if getattr(handler, '_pending_stream_observation', None):
                raise TimeoutError('inherited final flush')
            return actual_flush()
        handler.wfile.flush = flush
        return result
    monkeypatch.setattr(LMOHandler, '_open_upstream', open_upstream)
    with boundary(endpoint_kind='openai') as (server, store, upstream):
        import threading
        finalized = threading.Event()
        original_handle = LMOHandler.handle_one_request
        def handle(handler):
            try:
                return original_handle(handler)
            finally:
                finalized.set()
        monkeypatch.setattr(LMOHandler, 'handle_one_request', handle)
        status, _, data = request(server, method='POST', path='/v1/chat/completions', body=b'{"model":"test/model","stream":true,"messages":[{"role":"user","content":"hi"}]}')
        assert finalized.wait(timeout=5)
        assert status == 200
        # The handler may swallow TimeoutError, but the exact flush observer
        # records failure before that existing exception handling runs.
        rows = _await_observation_rows(store, server.ledger_writer)
        [row] = rows
        assert row['upstream_stream_outcome'] == 'completed'
        assert row['downstream_stream_outcome'] == 'failed'
        assert row['downstream_termination_reason'] == 'send_error'


def test_writer_start_failure_does_not_prevent_serving(boundary, monkeypatch):
    from lmo.state import StateStore
    def failed_start(store):
        raise RuntimeError('thread unavailable')
    monkeypatch.setattr(StateStore, 'start_stream_outcome_writer', failed_start)
    results = []
    for enabled in (False, True):
        with boundary(enabled=enabled, endpoint_kind='openai-responses') as (server, store, upstream):
            status, _, data = request(server, method='POST', path='/v1/responses', body=b'{"model":"test/model","stream":true,"input":"hi"}')
            results.append((status, data))
    assert results[0][0] == 200
    assert results[0] == results[1]


def test_buffered_incomplete_read_preserves_available_terminal_evidence(boundary, monkeypatch):
    from http.client import IncompleteRead
    from lmo import server as module
    snapshots = []
    original_end = module._StreamLifecycle.end_upstream
    def end_upstream(observer, reason='eof'):
        original_end(observer, reason)
        # Deferred completion (V07): upstream evidence lands on the parse
        # worker; the bounded wait preserves this test's evidence contract.
        snapshots.append(dict(observer.upstream_now()))
    monkeypatch.setattr(module._StreamLifecycle, 'end_upstream', end_upstream)
    class ShortResponse:
        status = 200
        headers = {}
        reads = 0
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            self.reads += 1
            raise IncompleteRead(b'data: [DONE]\n\n', 100)
    response = ShortResponse()
    monkeypatch.setattr(module.LMOHandler, '_open_upstream', lambda *args, **kwargs: response)
    with boundary(endpoint_kind='openai') as (server, store, upstream):
        status, _, data = request(server, method='POST', path='/v1/chat/completions', body=b'{"model":"test/model","stream":true,"messages":[{"role":"user","content":"hi"}]}')
        assert status == 502
        assert response.reads == 1
        assert len(snapshots) == 1
        assert snapshots[0]['upstream_stream_outcome'] == 'upstream_error'
        assert snapshots[0]['provider_terminal_kind'] == 'completed'
        assert snapshots[0]['upstream_termination_reason'] == 'upstream_error'
        assert store.drain_stream_outcomes()
        assert store.request_stream_outcomes() == []
