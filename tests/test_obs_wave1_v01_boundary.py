"""V01: the real stdlib HTTP boundary, including raw wire headers and leases."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import socket
import threading
import uuid

import pytest

from lmo.catalog import ModelRecord
from lmo.config import EndpointConfig, load_config
from lmo.server import LMOHandler, LMOHTTPServer, request_identity
from lmo.state import StateStore


SSE = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
JSON_BODY = b'{"choices":[{"message":{"content":"hi"}}]}'


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.server.barrier is not None:
            self.server.barrier.wait(timeout=5)
            self.server.release.wait(timeout=5)
        stream = body.get('stream')
        data = SSE if stream else JSON_BODY
        self.send_response(self.server.status)
        self.send_header('X-Citadel-Trace-Id', 'upstream-conflict')
        self.send_header('x-citadel-trace-id', 'second-conflict')
        self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        if self.server.body_gate is not None:
            self.server.body_gate.wait(timeout=5)
        self.wfile.write(data)


@pytest.fixture
def boundary(tmp_path):
    @contextmanager
    def start(enabled=True, endpoint_kind="openai", **extra):
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        upstream.status = 200
        upstream.barrier = None
        upstream.body_gate = None
        upstream.release = threading.Event()
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        config_path = tmp_path / 'config.json'
        config_path.write_text(json.dumps({
            'state_path': str(tmp_path / 'state.sqlite'),
            'idle_reaper_interval_seconds': 0,
            'observability_wave1_enabled': enabled,
            'policies': {'default': {'max_concurrent_requests': 4}},
            **extra,
        }))
        config = load_config(config_path)
        url = f'http://127.0.0.1:{upstream.server_port}'
        config.endpoints.append(EndpointConfig(name='test', base_url=url, kind=endpoint_kind, requires_auth=False))
        store = StateStore(config.state_path)
        store.save_catalog([ModelRecord(
            id='test/model', provider='test', endpoint=url, route_model='model',
            configured=True, routeable=True, healthy=True, loaded=True,
            state='ready', benchmark_eligible=False, expose_to_openclaw=False,
        )])
        server = LMOHTTPServer(('127.0.0.1', 0), config, store, proxy_timeout=3)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server, store, upstream
        finally:
            upstream.release.set()
            server.shutdown()
            server.server_close()
            upstream.shutdown()
            upstream.server_close()
            store.close()
    return start


def request(server, *, method='GET', path='/v1/models', headers=(), body=b''):
    conn = HTTPConnection('127.0.0.1', server.server_port, timeout=8)
    conn.putrequest(method, path)
    for name, value in headers:
        conn.putheader(name, value)
    if body:
        conn.putheader('Content-Length', str(len(body)))
    conn.endheaders(body)
    response = conn.getresponse()
    status, fields = response.status, response.getheaders()
    payload = response.read()
    conn.close()
    return status, fields, payload


def canonical(fields):
    values = [v for k, v in fields if k.lower() == 'x-citadel-trace-id']
    assert len(values) == 1
    return values[0]


def inference(server, *, stream=False, public_id='caller-id'):
    return request(server, method='POST', path='/v1/chat/completions',
                   headers=[('X-Citadel-Trace-Id', public_id)],
                   body=json.dumps({'model': 'test/model', 'messages': [], 'stream': stream}).encode())


@pytest.mark.parametrize('value', ['Opaque._~!#$%&\'()*+-/:;<=>?@[]^`{|}', 'a' * 128])
def test_valid_single_header_preserved(boundary, value):
    with boundary() as (server, _, _):
        status, headers, _ = request(server, headers=[('x-CITADEL-trace-ID', value)])
        assert status == 200
        assert canonical(headers) == value


@pytest.mark.parametrize('values,reason', [
    ([], 'missing'), (['same', 'same'], 'duplicate'), (['one', 'two'], 'duplicate'),
    ([''], 'empty'), (['a,b'], 'comma'), (['a' * 129], 'oversize'),
    (['a b'], 'invalid_character'), ([' leading'], 'invalid_character'),
    (['trailing '], 'invalid_character'), (['a\tb'], 'invalid_character'),
    (['a\x01b'], 'invalid_character'), (['a\x7fb'], 'invalid_character'),
    (['caf\xe9'], 'invalid_character'),
])
def test_rejected_raw_headers_replaced_without_value_logging(boundary, caplog, values, reason):
    with boundary() as (server, _, _), caplog.at_level(logging.INFO, logger='lmo.server'):
        _, headers, _ = request(server, headers=[('X-Citadel-Trace-Id', v) for v in values])
        replacement = canonical(headers)
        assert str(uuid.UUID(replacement)) == replacement
        assert replacement not in values
        assert f'reason={reason}' in caplog.text
        # Replacement diagnostics contain only bounded reasons.
        assert all(r.getMessage() == f'correlation_id_replaced reason={reason}' for r in caplog.records)


def test_raw_no_space_delimiter_and_unrelated_fold(boundary):
    with boundary() as (server, _, _):
        with socket.create_connection(('127.0.0.1', server.server_port), timeout=5) as sock:
            sock.sendall(b'GET /v1/models HTTP/1.0\r\nX-Citadel-Trace-Id:opaque\r\nOther: value\r\n continuation\r\n\r\n')
            response = sock.makefile('rb').read()
        assert b'X-Citadel-Trace-Id: opaque\r\n' in response


@pytest.mark.parametrize('path,body,status', [
    ('/unknown', b'', 404), ('/v1/chat/completions', b'{', 400),
])
def test_early_errors(boundary, path, body, status):
    with boundary() as (server, _, _):
        actual, headers, _ = request(server, path=path, method='POST' if body else 'GET',
                                     headers=[('X-Citadel-Trace-Id', 'early')], body=body)
        assert actual == status
        assert canonical(headers) == 'early'


def test_auth_and_logging_see_identity_before_processing(boundary, monkeypatch):
    monkeypatch.setenv('V01_TOKEN', 'secret')
    seen = []
    original_auth, original_log = LMOHandler._require_proxy_auth, LMOHandler.log_request
    def auth(handler):
        seen.append(('auth', request_identity.get()))
        return original_auth(handler)
    def log(handler, *args):
        seen.append(('log', request_identity.get()))
        return original_log(handler, *args)
    monkeypatch.setattr(LMOHandler, '_require_proxy_auth', auth)
    monkeypatch.setattr(LMOHandler, 'log_request', log)
    with boundary(proxy_api_key_env='V01_TOKEN') as (server, _, _):
        status, headers, _ = inference(server)
        assert status == 401
        assert canonical(headers) == 'caller-id'
        assert {kind for kind, _ in seen} == {'auth', 'log'}
        assert all(identity[0] == 'caller-id' for _, identity in seen)
        assert len({identity[1] for _, identity in seen}) == 1


@pytest.mark.parametrize('stream', [False, True])
def test_real_proxy_body_and_canonical_header(boundary, stream):
    with boundary() as (server, _, _):
        status, fields, body = inference(server, stream=stream)
        assert status == 200
        assert canonical(fields) == 'caller-id'
        assert body == (SSE if stream else JSON_BODY)


def test_upstream_error(boundary):
    with boundary() as (server, _, upstream):
        upstream.status = 400
        status, fields, _ = inference(server)
        assert status == 400
        assert canonical(fields) == 'caller-id'


def test_saturation(boundary):
    with boundary(policies={'default': {'max_concurrent_requests': 1}}) as (server, store, _):
        assert store.try_begin_request('test/model', 1, request={'trace_id': 'occupied'})['ok']
        status, fields, _ = inference(server)
        assert status == 429
        assert canonical(fields) == 'caller-id'
        store.end_request('test/model', ok=True, request_id='occupied')


def test_same_public_id_concurrent_admission_and_finalization(boundary, monkeypatch):
    with boundary() as (server, store, upstream):
        upstream.barrier = threading.Barrier(3)
        finalized = threading.Event()
        finished = []
        finish_lock = threading.Lock()
        original_end = store.end_request
        def end(*args, **kwargs):
            result = original_end(*args, **kwargs)
            with finish_lock:
                finished.append(kwargs['request_id'])
                if len(finished) == 2:
                    finalized.set()
            return result
        monkeypatch.setattr(store, 'end_request', end)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(inference, server) for _ in range(2)]
            upstream.barrier.wait(timeout=5)
            rows = store.conn.execute('select request_id, payload from active_model_requests').fetchall()
            assert len(rows) == 2
            assert len({row['request_id'] for row in rows}) == 2
            payloads = [json.loads(row['payload']) for row in rows]
            assert {p['trace_id'] for p in payloads} == {'caller-id'}
            assert {p['request_instance_id'] for p in payloads} == {row['request_id'] for row in rows}
            upstream.release.set()
            for future in pending:
                status, fields, _ = future.result(timeout=5)
                assert status == 200
                assert canonical(fields) == 'caller-id'
        assert finalized.wait(5)
        assert len(set(finished)) == 2
        assert store.conn.execute('select count(*) from active_model_requests').fetchone()[0] == 0


@pytest.mark.parametrize('method,status', [('PATCH', 501), ('GET', 500)])
def test_stdlib_error_renderer_normalizes_conflicts(boundary, monkeypatch, method, status):
    if status == 500:
        def error(handler):
            handler.send_error(500, 'application error')
        monkeypatch.setattr(LMOHandler, 'do_GET', error)
    original = LMOHandler.send_response
    def conflicting(handler, *args):
        original(handler, *args)
        handler.send_header('X-Citadel-Trace-Id', 'app-conflict')
        handler.send_header('x-citadel-trace-id', 'app-conflict2')
        handler.send_header('X-Unrelated', 'preserved')
    monkeypatch.setattr(LMOHandler, 'send_response', conflicting)
    with boundary() as (server, _, _):
        actual, fields, _ = request(server, method=method, headers=[('X-Citadel-Trace-Id', 'canonical')])
        assert actual == status
        assert canonical(fields) == 'canonical'
        assert ('X-Unrelated', 'preserved') in fields


@pytest.mark.parametrize('error', [BrokenPipeError, RuntimeError])
def test_cleanup_after_exception_and_disconnect(boundary, monkeypatch, error):
    completed = threading.Event()
    identities = []
    original = LMOHandler.handle_one_request
    def observed(handler):
        try:
            return original(handler)
        finally:
            identities.append(request_identity.get())
            completed.set()
    def fail(handler):
        assert request_identity.get() is not None
        raise error('handler failed')
    monkeypatch.setattr(LMOHandler, 'handle_one_request', observed)
    monkeypatch.setattr(LMOHandler, 'do_GET', fail)
    with boundary() as (server, _, _):
        with socket.create_connection(('127.0.0.1', server.server_port), timeout=5) as sock:
            sock.sendall(b'GET /v1/models HTTP/1.0\r\n\r\n')
            assert sock.recv(1) == b''
        assert completed.wait(5)
        assert identities == [None]


def test_oversized_request_line_keeps_error_renderer_working(boundary):
    with boundary() as (server, _, _):
        with socket.create_connection(('127.0.0.1', server.server_port), timeout=5) as sock:
            sock.sendall(b'GET /' + b'x' * 66000 + b' HTTP/1.0\r\n\r\n')
            response = sock.makefile('rb').read()
        assert response.startswith(b'HTTP/1.0 414')
        assert response.lower().count(b'x-citadel-trace-id:') == 1


def test_flag_off_bypasses_selection_and_keeps_legacy_headers(boundary, monkeypatch):
    def forbidden(*args):
        raise AssertionError('disabled boundary selected identity')
    monkeypatch.setattr('lmo.server._select_trace_id', forbidden)
    with boundary(False) as (server, _, _):
        _, fields, _ = request(server, headers=[('X-Citadel-Trace-Id', 'ignored')])
        assert not [v for k, v in fields if k.lower() == 'x-citadel-trace-id']
        status, fields, body = inference(server)
        assert status == 200
        assert canonical(fields) != 'caller-id'
        assert body == JSON_BODY
        assert request_identity.get() is None


def test_flag_default_and_strict_boolean(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text('{}')
    assert load_config(path).observability_wave1_enabled is False
    for value in ['true', 1, None]:
        path.write_text(json.dumps({'observability_wave1_enabled': value}))
        with pytest.raises(ValueError):
            load_config(path)


def test_stream_header_is_committed_while_body_is_still_blocked(boundary):
    with boundary(endpoint_kind='openai-responses') as (server, _, upstream):
        upstream.body_gate = threading.Event()
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        conn.request('POST', '/v1/responses',
                     body=json.dumps({'model': 'test/model', 'input': [], 'stream': True}),
                     headers={'X-Citadel-Trace-Id': 'before-body'})
        try:
            response = conn.getresponse()
            assert response.status == 200
            assert canonical(response.getheaders()) == 'before-body'
            assert not upstream.body_gate.is_set()
            upstream.body_gate.set()
            assert response.read() == SSE
        finally:
            upstream.body_gate.set()
            conn.close()


def test_disabled_wire_parity_with_inherited_prechange_boundary(boundary, monkeypatch):
    monkeypatch.setattr(LMOHandler, 'date_time_string', lambda *args: 'Tue, 27 Oct 2026 00:00:00 GMT')
    monkeypatch.setattr('lmo.server.uuid.uuid4', lambda: uuid.UUID('aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa'))
    def wire(server, path, body=b''):
        method = b'POST' if body else b'GET'
        message = method + b' ' + path.encode() + b' HTTP/1.0\r\n'
        message += b'X-Citadel-Trace-Id: supplied\r\n'
        if body:
            message += b'Content-Length: ' + str(len(body)).encode() + b'\r\n'
        with socket.create_connection(('127.0.0.1', server.server_port), timeout=5) as sock:
            sock.sendall(message + b'\r\n' + body)
            return sock.makefile('rb').read()
    cases = [('/v1/models', b''), ('/unknown', b''),
             ('/v1/chat/completions', b'{')]
    cases += [('/v1/chat/completions', json.dumps({'model': 'test/model', 'messages': [], 'stream': stream}).encode())
              for stream in (False, True)]
    with boundary(False) as (server, _, _):
        names = ('handle_one_request', 'parse_request', 'send_response', 'send_response_only', 'send_header', 'end_headers')
        overrides = {name: getattr(LMOHandler, name) for name in names}
        for path, body in cases:
            for name, override in overrides.items():
                monkeypatch.setattr(LMOHandler, name, override)
            current = wire(server, path, body)
            for name in names:
                monkeypatch.setattr(LMOHandler, name, getattr(BaseHTTPRequestHandler, name))
            inherited = wire(server, path, body)
            assert current == inherited



def test_context_survives_stream_then_resets_after_client_disconnect(boundary, monkeypatch):
    import lmo.server as server_module

    finished = threading.Event()
    during = []
    after = []
    original_relay = server_module._relay_stream_response
    original_handle = LMOHandler.handle_one_request
    def relay(*args, **kwargs):
        during.append(request_identity.get())
        try:
            return original_relay(*args, **kwargs)
        finally:
            during.append(request_identity.get())
    def handle(handler):
        try:
            return original_handle(handler)
        finally:
            after.append(request_identity.get())
            finished.set()
    monkeypatch.setattr(server_module, '_relay_stream_response', relay)
    monkeypatch.setattr(LMOHandler, 'handle_one_request', handle)
    with boundary(endpoint_kind='openai-responses') as (server, _, upstream):
        upstream.body_gate = threading.Event()
        payload = b'{"model":"test/model","input":[],"stream":true}'
        with socket.create_connection(('127.0.0.1', server.server_port), timeout=5) as sock:
            sock.sendall(b'POST /v1/responses HTTP/1.0\r\nX-Citadel-Trace-Id: lifecycle\r\nContent-Length: '
                         + str(len(payload)).encode() + b'\r\n\r\n' + payload)
            headers = b''
            while not headers.endswith(b'\r\n\r\n'):
                headers += sock.recv(1)
            assert b'X-Citadel-Trace-Id: lifecycle\r\n' in headers
            sock.shutdown(socket.SHUT_RDWR)
        upstream.body_gate.set()
        assert finished.wait(5)
        assert len(during) == 2
        assert during[0] == during[1]
        assert during[0][0] == 'lifecycle'
        assert after == [None]
