"""V05: configured hosted and explicit local paths against a real HTTP upstream."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import pytest

from lmo.catalog import ModelRecord
from lmo.config import load_config
from lmo.server import LMOHTTPServer
from lmo.state import StateStore
from test_obs_wave1_v01_boundary import request


CHAT = {'choices': [{'message': {'content': 'hello'}}], 'usage': {'prompt_tokens': 12, 'completion_tokens': 4, 'prompt_tokens_details': {'cached_tokens': 2}}}
RESPONSES = {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'hello'}]}], 'usage': {'input_tokens': 12, 'output_tokens': 4, 'input_tokens_details': {'cached_tokens': 2}}}
ANTHROPIC = {'content': [{'type': 'text', 'text': 'hello'}], 'usage': {'input_tokens': 12, 'output_tokens': 4, 'cache_read_input_tokens': 2}}
GOOGLE = {'candidates': [{'content': {'parts': [{'text': 'hello'}]}}], 'usageMetadata': {'promptTokenCount': 12, 'candidatesTokenCount': 4, 'cachedContentTokenCount': 2}}


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        with self.server.lock:
            self.server.calls.append((self.path, body, self.headers.get('Authorization')))
            index = len(self.server.calls) - 1
        if self.server.barrier:
            self.server.barrier.wait(timeout=5)
        status, payload = self.server.replies[min(index, len(self.server.replies) - 1)]
        encoded = json.dumps(payload).encode()
        if body.get('stream') and self.server.stream:
            encoded = b'data: ' + encoded + b'\n\ndata: [DONE]\n\n'
        self.send_response(status)
        self.send_header('Content-Type', 'text/event-stream' if body.get('stream') and self.server.stream else 'application/json')
        self.send_header('Content-Length', str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


@pytest.fixture
def provider_path(tmp_path, monkeypatch):
    monkeypatch.setenv('V05_API', 'private-fixture-key')
    monkeypatch.setenv('V05_POOL_A', 'private-a')
    monkeypatch.setenv('V05_POOL_B', 'private-b')

    @contextmanager
    def start(provider='xai', kind='openai', payload=CHAT, enabled=True, local=False, pooled=False, replies=None, active=False):
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
        upstream.calls, upstream.replies = [], replies or [(200, payload)]
        upstream.lock, upstream.barrier, upstream.stream = threading.Lock(), None, True
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{upstream.server_port}'
        endpoint = {'name': provider, 'base_url': url, 'kind': kind, 'requires_auth': False, 'local_inference': local, 'failure_domain': provider, 'static_models': ['model'], 'capability_profile': 'exact_passthrough'}
        if pooled:
            endpoint.update(auth_header=True, credential_pool='pool')
        else:
            endpoint['api_key_env'] = 'V05_API'
        path = tmp_path / 'config.json'
        path.write_text(json.dumps({'state_path': str(tmp_path / 'state.sqlite'), 'observability_wave1_enabled': enabled, 'idle_reaper_interval_seconds': 0, 'http_failover_active_enabled': active, 'aliases': {'citadel/local': {'target': provider + '/model', 'fail_closed': False, 'failover': {'mode': 'active', 'local_only': True}}} if active else {}, 'endpoints': [endpoint], 'credential_pools': {'pool': {'accounts': {key: {'source': {'kind': 'env', 'env': 'V05_POOL_' + key.upper()}} for key in ['a', 'b']}}} if pooled else {}, 'policies': {'default': {'max_concurrent_requests': 4}}}))
        config = load_config(path)
        store = StateStore(config.state_path)
        store.save_catalog([ModelRecord(id=provider + '/model', provider=provider, endpoint=url, route_model='wire-model', configured=True, routeable=True, healthy=True, loaded=True, state='ready', failure_domain=provider, benchmark_eligible=False, expose_to_openclaw=False)])
        server = LMOHTTPServer(('127.0.0.1', 0), config, store, proxy_timeout=3)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server, store, upstream
        finally:
            server.shutdown()
            server.server_close()
            upstream.shutdown()
            upstream.server_close()
            store.close()
    return start


def inference(server, provider='xai', stream=False, public_id='v05'):
    return request(server, method='POST', path='/v1/chat/completions', headers=[('X-Citadel-Trace-Id', public_id)], body=json.dumps({'model': provider + '/model', 'messages': [{'role': 'user', 'content': 'hello'}], 'stream': stream}).encode())


def rows_after_request(server, store, public_id='v05', count=1):
    # HTTP response delivery precedes the handler's finalizer; wait for its admission.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if server.ledger_writer:
            assert server.ledger_writer.drain()
        rows = store.attempts_by_correlation_id(public_id)
        if len(rows) == count:
            return rows
        time.sleep(.01)
    pytest.fail(f'expected {count} ledger rows, got {rows}')


@pytest.mark.parametrize('provider,kind,payload,path,protocol,local', [
    ('azure', 'azure-openai-responses', RESPONSES, '/responses', 'openai-responses/v1', False),
    ('anthropic', 'anthropic-messages', ANTHROPIC, '/v1/messages', 'anthropic-messages/v1', False),
    ('zai', 'openai', CHAT, '/chat/completions', 'openai/v1', False),
    ('xai', 'openai', CHAT, '/chat/completions', 'openai/v1', False),
    ('openrouter', 'openai', CHAT, '/chat/completions', 'openai/v1', False),
    ('groq', 'openai', CHAT, '/chat/completions', 'openai/v1', False),
    ('google', 'google-generative-ai', GOOGLE, '/models/wire-model:generateContent?', 'google-generative-ai/v1', False),
    ('mlx', 'openai', CHAT, '/chat/completions', 'openai/v1', True),
    ('vllm', 'openai', CHAT, '/chat/completions', 'openai/v1', True),
])
def test_actual_configured_provider_dispatch(provider_path, provider, kind, payload, path, protocol, local):
    with provider_path(provider, kind, payload, local=local) as (server, store, upstream):
        assert inference(server, provider)[0] == 200
        row, = rows_after_request(server, store)
        assert len(upstream.calls) == 1
        assert upstream.calls[0][0].startswith(path)
        assert row['provider'] == provider
        assert row['protocol_adapter'] == protocol
        assert row['route_id'] == provider + '/model'
        assert row['model_requested'] == provider + '/model'
        assert row['model_resolved'] == provider + '/model'
        assert row['upstream_model'] == 'wire-model'
        assert (row['input_tokens'], row['output_tokens']) == (12, 4)
        assert row['response_mode'] == 'nonstream'
        # Non-stream delivery is attributed at the actual JSON write site.
        assert row['downstream_applicability'] == 'served'
        assert row['downstream_stream_outcome'] is None
        assert row['attribution_status'] == ('local' if local else 'unknown')
        if local:
            assert row['principal_id_snapshot'] == 'local:' + provider + '/model'
        else:
            assert row['attribution_reason']
        assert list(json.loads(row['provider_usage_json'])) == [provider]
        assert 'private-' not in json.dumps(row)


def test_failed_account_usage_distinct_from_success_and_removed_registry(provider_path):
    failed = {'error': {'message': 'quota'}, 'usage': {'prompt_tokens': 2, 'completion_tokens': 0}}
    with provider_path(pooled=True, replies=[(429, failed), (200, CHAT)]) as (server, store, upstream):
        assert inference(server)[0] == 200
        rows = rows_after_request(server, store, count=2)
        assert [r['attempt_ordinal'] for r in rows] == [1, 2]
        assert [r['http_status'] for r in rows] == [429, 200]
        assert [r['input_tokens'] for r in rows] == [2, 12]
        assert [r['output_tokens'] for r in rows] == [0, 4]
        assert len({r['account_id_snapshot'] for r in rows}) == 2
        assert all(r['attribution_status'] == 'known' for r in rows)
        assert [r['downstream_applicability'] for r in rows] == ['not_forwarded', 'served']
        server.credential_pools = None
        assert store.attempts_by_correlation_id('v05') == rows
        assert len(upstream.calls) == 2


def test_stream_usage_real_read_and_same_public_identity_concurrency(provider_path):
    with provider_path() as (server, store, upstream):
        upstream.barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: inference(server, stream=True), range(2)))
        assert all(result[0] == 200 for result in results)
        assert results[0][2] == results[1][2]
        rows = rows_after_request(server, store, count=2)
        assert len({r['request_instance_id'] for r in rows}) == 2
        assert all(r['attempt_ordinal'] == 1 for r in rows)
        assert all((r['input_tokens'], r['output_tokens']) == (12, 4) for r in rows)
        assert all(r['response_mode'] == 'stream' for r in rows)
        assert all(r['downstream_applicability'] == 'served' for r in rows)
        assert all(r['downstream_stream_outcome'] == 'completed' for r in rows)


def test_disabled_and_predispatch_rejections_have_no_ledger_rows(provider_path):
    with provider_path(enabled=False) as (server, store, upstream):
        assert inference(server)[0] == 200
        assert len(upstream.calls) == 1
        assert server.ledger_writer is None
        assert store.attempts_by_correlation_id('v05') == []
    with provider_path() as (server, store, upstream):
        assert request(server, path='/unknown')[0] == 404
        body = json.dumps({'model': 'unknown/model', 'messages': []}).encode()
        assert request(server, method='POST', path='/v1/chat/completions', body=body)[0] >= 400
        assert upstream.calls == []
        assert store.conn.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 0


def test_active_local_read1_usage_is_observed(provider_path):
    with provider_path(provider='mlx', local=True, active=True) as (server, store, upstream):
        body = json.dumps({'model': 'citadel/local', 'messages': [{'role': 'user', 'content': 'hello'}]}).encode()
        status, _, _ = request(server, method='POST', path='/v1/chat/completions', headers=[('X-Citadel-Trace-Id', 'v05')], body=body)
        assert status == 200
        row, = rows_after_request(server, store)
        assert len(upstream.calls) == 1
        assert row['attribution_status'] == 'local'
        assert (row['input_tokens'], row['output_tokens']) == (12, 4)


def test_auth_and_capacity_rejected_before_dispatch(provider_path):
    from dataclasses import replace

    with provider_path() as (server, store, upstream):
        server.config = replace(server.config, proxy_api_key_env='V05_API')
        assert inference(server)[0] == 401
        assert upstream.calls == []
        server.config = replace(server.config, proxy_api_key_env=None)
        server.config.policies['default'] = replace(server.config.policies['default'], max_concurrent_requests=1)
        assert store.try_begin_request('xai/model', 1, request={'trace_id': 'occupied'})['ok']
        try:
            assert inference(server)[0] == 429
        finally:
            store.end_request('xai/model', ok=True, request_id='occupied')
        assert upstream.calls == []
        assert store.conn.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 0


@pytest.mark.parametrize('kind,payload,path,counts', [
    ('google-interactions', {'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'hello'}]}], 'usage': {'total_input_tokens': 12, 'total_output_tokens': 4, 'total_tokens': 16}}, '/interactions', (12, 4)),
    ('google-veo-predict', {'name': 'operations/video-fixture'}, '/models/wire-model:predictLongRunning', (None, None)),
])
def test_google_specialized_dispatches(provider_path, kind, payload, path, counts):
    with provider_path(provider='google', kind=kind, payload=payload) as (server, store, upstream):
        status, _, body = inference(server, 'google')
        assert status == 200
        row, = rows_after_request(server, store)
        assert len(upstream.calls) == 1
        assert upstream.calls[0][0] == path
        assert row['provider'] == 'google'
        assert row['protocol_adapter'] == kind + '/v1'
        assert row['response_mode'] == 'nonstream'
        assert row['http_status'] == 200
        assert (row['input_tokens'], row['output_tokens']) == counts
        assert row['attribution_status'] == 'unknown'
        assert row['attribution_reason']
        if kind == 'google-veo-predict':
            assert 'operations/video-fixture' in body.decode()
            assert row['usage_completeness'] == 'unknown'
            fields = json.loads(row['usage_provenance_json'])['fields']
            assert {value['reason'] for value in fields.values()} == {'not_reported'}
        else:
            assert row['usage_completeness'] == 'final'


def test_dispatch_failure_before_headers_is_attempt_without_response(provider_path, monkeypatch):
    import urllib.error
    import urllib.request

    def fail_dispatch(*args, **kwargs):
        raise urllib.error.URLError('fixture connection refused')

    with provider_path() as (server, store, upstream):
        monkeypatch.setattr(urllib.request, 'urlopen', fail_dispatch)
        status, _, _ = inference(server)
        assert status >= 400
        row, = rows_after_request(server, store)
        assert upstream.calls == []
        assert row['attempt_ordinal'] == 1
        assert row['http_status'] is None
        assert row['response_mode'] == 'no_response'
        assert row['input_tokens'] is None
        assert row['output_tokens'] is None
        assert row['downstream_applicability'] == 'not_forwarded'
        fields = json.loads(row['usage_provenance_json'])['fields']
        assert {value['reason'] for value in fields.values()} == {'interrupted_before_usage'}


@pytest.mark.parametrize('failure_site', ['snapshot', 'response_wrapper'])
def test_observer_setup_failure_preserves_one_dispatch_and_response(provider_path, monkeypatch, failure_site):
    import lmo.server as server_module
    from lmo.usage_ledger import RequestLedger

    def fail(*args, **kwargs):
        raise RuntimeError('fixture observation failure')

    with provider_path(enabled=False) as (server, _, upstream):
        baseline = inference(server)
        assert baseline[0] == 200
        assert len(upstream.calls) == 1
    with provider_path() as (server, _, upstream):
        if failure_site == 'snapshot':
            monkeypatch.setattr(RequestLedger, 'begin', fail)
        else:
            monkeypatch.setattr(server_module, 'ObservedResponse', fail)
        observed = inference(server)
        assert observed[0] == baseline[0]
        # Existing chat adapter generates response IDs/timestamps; compare its
        # meaningful payload fields while retaining exact message/usage values.
        expected, actual = json.loads(baseline[2]), json.loads(observed[2])
        for payload in (expected, actual):
            payload.pop('id', None)
            payload.pop('created', None)
        assert actual == expected
        assert len(upstream.calls) == 1
