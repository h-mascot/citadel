"""Configured route shapes exercised against simulated, loopback-only providers."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pytest

from lmo.catalog import ModelRecord
from lmo.config import EndpointConfig, load_config
from lmo.failover_policy import PrincipalContext
from lmo.server import LMOHTTPServer, LMOHandler
from lmo.state import StateStore
from test_obs_wave1_v01_boundary import request

CHAT = b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\ndata: [DONE]\n\n'
RESPONSES = b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":3,"output_tokens":1}}}\n\n'
MESSAGES = b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n'
ANTHROPIC_JSON = b'{"content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":1}}'
GOOGLE_JSON = b'{"candidates":[{"content":{"parts":[{"text":"hi"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":1}}'


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append((self.path, body))
        data = self.server.payload
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if data.startswith(b'event:') or data.startswith(b'data:') else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Principal:
    def resolve(self, _request):
        return PrincipalContext('fixture', frozenset({'fixture-group'}))


class AcceptedCodex:
    def chat_completions(self, body, stream):
        assert stream is True
        return iter([{'id': 'fixture', 'choices': [{'index': 0, 'delta': {'content': 'hi'}, 'finish_reason': 'stop'}]}])


@contextmanager
def route(tmp_path, monkeypatch, *, name, kind, payload, enabled):
    monkeypatch.setenv('V09_FIXTURE_KEY', 'fixture-key')
    upstream = ThreadingHTTPServer(('127.0.0.1', 0), Provider)
    upstream.payload, upstream.calls = payload, []
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    root = tmp_path / ('enabled' if enabled else 'disabled')
    root.mkdir(exist_ok=True)
    config_path = root / 'config.json'
    config_path.write_text(json.dumps({'state_path': str(root / 'state.sqlite'), 'idle_reaper_interval_seconds': 0,
                                      'observability_wave1_enabled': enabled,
                                      'aliases': {'fixture-alias': {'target': f'{name}/fixture-model'}}}))
    config = load_config(config_path)
    url = f'http://127.0.0.1:{upstream.server_port}'
    config.endpoints.append(EndpointConfig(name=name, base_url=url, kind=kind, requires_auth=False,
                                          api_key_env='V09_FIXTURE_KEY'))
    model = f'{name}/fixture-model'
    store = StateStore(config.state_path)
    store.save_catalog([ModelRecord(id=model, provider=name, endpoint=url, route_model='fixture-model',
                                    configured=True, routeable=True, healthy=True, loaded=True, state='ready',
                                    benchmark_eligible=False, expose_to_openclaw=False)])
    codex = kind == 'codex_app_server'
    server = LMOHTTPServer(('127.0.0.1', 0), config, store, proxy_timeout=3,
                          codex_adapters={model: AcceptedCodex()} if codex else {},
                          codex_route_groups={model: 'fixture-group'} if codex else {},
                          principal_resolver=Principal())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server, store, upstream, 'fixture-alias'
    finally:
        server.shutdown()
        server.server_close()
        upstream.shutdown()
        upstream.server_close()
        store.close()


# Each configured dispatch family has its own row, even where it shares wire shape.
CASES = [
    ('azure-openai-responses', 'azure-openai-responses', '/v1/responses', RESPONSES, '/responses'),
    ('azure-openai-responses', 'azure-openai-responses', '/v1/chat/completions', b'{"output":[{"type":"message","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":3,"output_tokens":1}}', '/responses'),
    ('zai', 'openai', '/v1/completions', CHAT, '/completions'),
    ('anthropic', 'anthropic-messages', '/v1/messages', MESSAGES, '/v1/messages'),
    ('anthropic', 'anthropic-messages', '/v1/chat/completions', ANTHROPIC_JSON, '/v1/messages'),
    ('google', 'google-generative-ai', '/v1/chat/completions', GOOGLE_JSON, '/models/fixture-model:generateContent?key=fixture-key'),
    *[(name, 'openai', '/v1/chat/completions', CHAT, '/chat/completions')
      for name in ('zai', 'xai', 'openrouter', 'groq', 'omlx', 'vmlx', 'daystrom-dspark')],
    ('openai-codex', 'codex_app_server', '/v1/chat/completions', b'', None),
]


def _await_observation_rows(store, ledger_writer=None, expected=1, timeout=5.0):
    """Deferred completion (V07): rows are sealed and submitted by the
    last completing parse-worker callback after the handler returns."""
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


@pytest.mark.parametrize('name,kind,path,payload,upstream_path', CASES)
def test_provider_route_terminal_summary_and_body_parity(tmp_path, monkeypatch, name, kind, path, payload, upstream_path):
    # Freeze generated chat envelope timestamps/ids for exact parity comparison.
    monkeypatch.setattr('lmo.server.time.time', lambda: 1793059200.0)
    bodies, calls = [], []
    finished = threading.Event()
    original_handle = LMOHandler.handle_one_request
    def handle(handler):
        try:
            return original_handle(handler)
        finally:
            finished.set()
    monkeypatch.setattr(LMOHandler, 'handle_one_request', handle)
    for enabled in (False, True):
        finished.clear()
        with route(tmp_path, monkeypatch, name=name, kind=kind, payload=payload, enabled=enabled) as (server, store, upstream, model):
            body = {'model': model, 'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}]}
            if path == '/v1/responses':
                body = {'model': model, 'stream': True, 'input': 'hi'}
            status, _, result = request(server, method='POST', path=path,
                                         headers=[('X-Citadel-Trace-Id', 'provider-fixture')], body=json.dumps(body).encode())
            assert status == 200, result
            assert finished.wait(5)
            rows = _await_observation_rows(store, server.ledger_writer, expected=int(enabled))
            assert len(rows) == int(enabled)
            if enabled:
                assert rows[0]['upstream_stream_outcome'] == 'completed'
                assert rows[0]['downstream_stream_outcome'] == 'completed'
                assert rows[0]['observation_status'] == 'complete'
            bodies.append(result)
            calls.append(upstream.calls)
            if upstream_path is not None:
                assert len(upstream.calls) == 1
                assert upstream.calls[0][0] == upstream_path
                if payload.startswith(b'{'):
                    assert upstream.calls[0][1].get('stream') is not True
                else:
                    assert result == payload
            else:
                assert upstream.calls == []
    assert bodies[0] == bodies[1]
    assert calls[0] == calls[1]


def test_provider_inventory_matches_checked_in_config():
    config = json.loads((Path(__file__).parents[1] / 'config/enterprise.example.json').read_text())
    kinds = {endpoint['name']: endpoint.get('kind', 'openai') for endpoint in config['endpoints']}
    expected = {'azure-openai-responses': 'azure-openai-responses', 'anthropic': 'anthropic-messages',
                'google': 'google-generative-ai', **{name: 'openai' for name in ('zai', 'xai', 'openrouter', 'groq', 'omlx', 'vmlx', 'daystrom-dspark')}}
    assert {name: kinds[name] for name in expected} == expected
