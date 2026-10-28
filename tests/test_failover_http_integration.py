from __future__ import annotations

import json
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from lmo.catalog import ModelRecord
from lmo.config import EndpointConfig, FailoverCandidate, FailoverPolicy, ModelAlias, load_config
from lmo.failover_circuit import CircuitKey, CircuitState
from lmo.http_failover import HttpFailoverBoundary
from lmo.server import LMOHTTPServer, create_server
from lmo.state import StateStore


class HttpFailoverBoundaryTests(unittest.TestCase):
    def test_legacy_direct_and_alias_routes_are_unchanged(self):
        boundary = HttpFailoverBoundary()
        self.assertEqual(boundary.evaluate(None).action, "legacy")
        self.assertEqual(
            boundary.evaluate(ModelAlias("citadel/default", "provider/model")).action,
            "legacy",
        )

    def test_fail_closed_policy_cannot_leave_primary(self):
        boundary = HttpFailoverBoundary()
        alias = ModelAlias(
            "citadel/locked",
            "provider/primary",
            fail_closed=True,
            failover=FailoverPolicy(
                mode="active",
                candidates=(FailoverCandidate("provider/fallback", ("chat_completions",)),),
            ),
        )
        self.assertEqual(boundary.evaluate(alias).action, "legacy")

    def test_observe_is_primary_only_and_never_dispatches(self):
        boundary = HttpFailoverBoundary()
        alias = ModelAlias(
            "citadel/observe",
            "provider/primary",
            fail_closed=False,
            failover=FailoverPolicy(
                mode="observe",
                candidates=(FailoverCandidate("provider/fallback", ("chat_completions",)),),
            ),
        )
        decision = boundary.evaluate(alias)
        self.assertEqual(decision.action, "observe")
        self.assertEqual(decision.trace_fields(), {
            "failover_mode": "observe",
            "failover_status": "observe_primary_only",
        })

    def test_active_is_rejected_before_legacy_side_effects(self):
        boundary = HttpFailoverBoundary()
        alias = ModelAlias(
            "citadel/active",
            "provider/primary",
            fail_closed=False,
            failover=FailoverPolicy(
                mode="active",
                candidates=(FailoverCandidate("provider/fallback", ("chat_completions",)),),
            ),
        )
        decision = boundary.evaluate(alias)
        self.assertTrue(decision.blocked)
        self.assertEqual(decision.status, 503)
        self.assertEqual(decision.error_payload("trace-1")["error"], {
            "type": "citadel_failover_not_wired",
            "code": "active_policy_not_wired",
            "message": (
                "This model has an active failover policy, but the HTTP "
                "attempt executor is not enabled."
            ),
            "trace_id": "trace-1",
            "retryable": False,
        })


class HttpFailoverServerIntegrationTests(unittest.TestCase):
    def _config(self, root: Path):
        config_path = root / "config.json"
        config_path.write_text(json.dumps({
            "state_path": str(root / "state.sqlite"),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "aliases": {},
            "policies": {"default": {}},
        }))
        return load_config(config_path)

    @staticmethod
    def _record(model_id: str) -> ModelRecord:
        return ModelRecord(
            id=model_id,
            provider="provider",
            endpoint="http://127.0.0.1:1/v1",
            route_model="primary",
            configured=True,
            routeable=True,
            healthy=True,
            loaded=True,
            state="ready",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            failure_domain="local",
        )

    def test_active_policy_returns_fail_closed_error_without_upstream_call(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root)
            config.model_aliases["citadel/active"] = ModelAlias(
                "citadel/active",
                "provider/primary",
                fail_closed=False,
                failover=FailoverPolicy(
                    mode="active",
                    candidates=(FailoverCandidate("provider/fallback", ("chat_completions",)),),
                ),
            )
            store = StateStore(config.state_path)
            store.save_catalog([self._record("provider/primary")])
            server = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=1)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    data=json.dumps({
                        "model": "citadel/active",
                        "messages": [{"role": "user", "content": "hello"}],
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as context:
                    urllib.request.urlopen(request, timeout=3)
                response = context.exception
                try:
                    body = json.loads(response.read().decode())
                    self.assertEqual(response.code, 503)
                    self.assertEqual(body["error"]["type"], "citadel_failover_not_wired")
                    self.assertEqual(body["error"]["code"], "active_policy_not_wired")
                    self.assertEqual(body["error"]["retryable"], False)
                finally:
                    response.close()
                traces = store.load_traces()
                self.assertEqual(len(traces), 1)
                self.assertEqual(traces[0]["failover_mode"], "active")
                self.assertEqual(traces[0]["failover_status"], "not_wired")
                self.assertEqual(store.get_model("provider/primary")["active_requests"], 0)
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_factory_default_keeps_active_policy_fail_closed_before_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root)
            config.endpoints.append(
                EndpointConfig(
                    name="provider",
                    base_url="http://127.0.0.1:1/v1",
                    kind="openai",
                    requires_auth=False,
                    auth_header="Bearer test-only",
                    static_models=["primary"],
                    failure_domain="local",
                )
            )
            config.model_aliases["citadel/active"] = ModelAlias(
                "citadel/active",
                "provider/primary",
                fail_closed=False,
                failover=FailoverPolicy(
                    mode="active",
                    candidates=(FailoverCandidate("provider/fallback", ("chat_completions",)),),
                ),
            )
            store = StateStore(config.state_path)
            server = create_server(
                "127.0.0.1",
                0,
                config,
                store,
                codex_adapters={},
            )
            self.assertFalse(server.http_failover.active_enabled)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    data=json.dumps({
                        "model": "citadel/active",
                        "messages": [{"role": "user", "content": "hello"}],
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as context:
                    urllib.request.urlopen(request, timeout=3)
                response = context.exception
                try:
                    body = json.loads(response.read().decode())
                    self.assertEqual(response.code, 503)
                    self.assertEqual(body["error"]["code"], "active_policy_not_wired")
                finally:
                    response.close()
                self.assertEqual(store.get_model("provider/primary")["active_requests"], 0)
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_factory_activation_requires_explicit_config_attestation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = replace(self._config(root), http_failover_active_enabled=True)
            store = StateStore(config.state_path)
            server = create_server(
                "127.0.0.1",
                0,
                config,
                store,
                codex_adapters={},
            )
            try:
                self.assertTrue(server.http_failover.active_enabled)
            finally:
                server.server_close()
                store.close()


class _FakeFailoverUpstream(BaseHTTPRequestHandler):
    responses: dict[str, list[int]] = {}
    calls: list[tuple[str, str, str]] = []

    def do_POST(self):  # noqa: N802 - stdlib handler API
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode() or "{}")
        model = str(payload.get("model") or "")
        attempt_id = str(self.headers.get("X-Citadel-Attempt-Id") or "")
        self.__class__.calls.append((self.path, model, attempt_id))
        statuses = self.__class__.responses.get(model, [200])
        status = statuses.pop(0) if statuses else 200
        if status >= 400:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"type": "upstream"}}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        body = json.dumps({
            "id": "completion-1",
            "object": "chat.completion",
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "fallback-ok"},
                "finish_reason": "stop",
            }],
        }).encode()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class ActiveHttpFailoverServerTests(unittest.TestCase):
    @staticmethod
    def _record(provider: str, model: str, endpoint: str) -> ModelRecord:
        return ModelRecord(
            id=f"{provider}/{model}",
            provider=provider,
            endpoint=endpoint,
            route_model=model,
            configured=True,
            routeable=True,
            healthy=True,
            loaded=True,
            state="ready",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            failure_domain="shared",
        )

    def _config(self, root: Path, endpoint_url: str, *, cross_provider: bool = False):
        config_path = root / "config.json"
        config_path.write_text(json.dumps({
            "state_path": str(root / "state.sqlite"),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "aliases": {},
            "policies": {"default": {}},
        }))
        config = load_config(config_path)
        config.endpoints.extend([
            EndpointConfig(
                name="provider-a",
                base_url=endpoint_url,
                kind="openai",
                requires_auth=False,
                failure_domain="shared",
                capability_profile="exact_passthrough",
            ),
            *([
                EndpointConfig(
                    name="provider-b",
                    base_url=endpoint_url,
                    kind="openai",
                    requires_auth=False,
                    failure_domain="shared",
                    capability_profile="exact_passthrough",
                )
            ] if cross_provider else []),
        ])
        primary_provider = "provider-a"
        fallback_provider = "provider-b" if cross_provider else "provider-a"
        config.model_aliases["citadel/luna"] = ModelAlias(
            "citadel/luna",
            f"{primary_provider}/primary",
            fail_closed=False,
            failover=FailoverPolicy(
                mode="active",
                candidates=(FailoverCandidate(
                    f"{fallback_provider}/fallback",
                    ("chat_completions",),
                ),),
                max_attempts=2,
                overall_deadline_ms=5000,
            ),
        )
        return config

    def _request(self, server, *, stream=False, path="/v1/chat/completions"):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=json.dumps({
                "model": "citadel/luna",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": stream,
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            try:
                return error.code, dict(error.headers), json.loads(error.read().decode())
            finally:
                error.close()

    def test_429_before_output_retries_same_provider_and_writes_once(self):
        _FakeFailoverUpstream.responses = {"primary": [429], "fallback": [200]}
        _FakeFailoverUpstream.calls = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeFailoverUpstream)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, f"http://127.0.0.1:{upstream.server_port}/v1")
            store = StateStore(config.state_path)
            store.save_catalog([
                self._record("provider-a", "primary", config.endpoints[0].base_url),
                self._record("provider-a", "fallback", config.endpoints[0].base_url),
            ])
            server = LMOHTTPServer(
                ("127.0.0.1", 0),
                config,
                store,
                proxy_timeout=2,
                http_failover=HttpFailoverBoundary(active_enabled=True),
            )
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            try:
                status, headers, body = self._request(server)
                self.assertEqual(status, 200)
                self.assertEqual(body["choices"][0]["message"]["content"], "fallback-ok")
                self.assertEqual(headers["X-Citadel-Failover-Count"], "1")
                self.assertEqual(headers["X-Citadel-Final-Model"], "provider-a/fallback")
                self.assertEqual([call[1] for call in _FakeFailoverUpstream.calls], ["primary", "fallback"])
                attempt_ids = [call[2] for call in _FakeFailoverUpstream.calls]
                self.assertEqual(len(set(attempt_ids)), 2)
                trace = store.load_traces()[0]
                self.assertEqual(trace["final_model"], "provider-a/fallback")
                self.assertEqual(trace["failover_count"], 1)
            finally:
                server.shutdown()
                server.server_close()
                store.close()
        upstream.shutdown()
        upstream.server_close()

    def test_active_path_shares_circuit_state_across_requests(self):
        _FakeFailoverUpstream.responses = {
            "primary": [500] * 10,
            "fallback": [500] * 10,
        }
        _FakeFailoverUpstream.calls = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeFailoverUpstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, f"http://127.0.0.1:{upstream.server_port}/v1")
            store = StateStore(config.state_path)
            store.save_catalog([
                self._record("provider-a", "primary", config.endpoints[0].base_url),
                self._record("provider-a", "fallback", config.endpoints[0].base_url),
            ])
            server = LMOHTTPServer(
                ("127.0.0.1", 0),
                config,
                store,
                proxy_timeout=2,
                http_failover=HttpFailoverBoundary(active_enabled=True),
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for expected_calls in (2, 4, 6):
                    status, _headers, _body = self._request(server)
                    self.assertEqual(status, 503)
                    self.assertEqual(len(_FakeFailoverUpstream.calls), expected_calls)
                calls_before_open_circuit = len(_FakeFailoverUpstream.calls)
                status, _headers, _body = self._request(server)
                self.assertEqual(status, 503)
                self.assertEqual(len(_FakeFailoverUpstream.calls), calls_before_open_circuit)
                self.assertGreaterEqual(server.circuit_registry.failure_count, 6)
                self.assertEqual(
                    server.circuit_registry.state(CircuitKey.model("provider-a", "primary")),
                    CircuitState.OPEN,
                )
                self.assertEqual(
                    server.circuit_registry.state(CircuitKey.model("provider-a", "fallback")),
                    CircuitState.OPEN,
                )
            finally:
                server.shutdown()
                server.server_close()
                store.close()
        upstream.shutdown()
        upstream.server_close()

    def test_400_is_terminal_and_does_not_try_fallback(self):
        _FakeFailoverUpstream.responses = {"primary": [400], "fallback": [200]}
        _FakeFailoverUpstream.calls = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeFailoverUpstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, f"http://127.0.0.1:{upstream.server_port}/v1")
            store = StateStore(config.state_path)
            store.save_catalog([
                self._record("provider-a", "primary", config.endpoints[0].base_url),
                self._record("provider-a", "fallback", config.endpoints[0].base_url),
            ])
            server = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=2, http_failover=HttpFailoverBoundary(active_enabled=True))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                status, headers, body = self._request(server)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["type"], "invalid_request")
                self.assertEqual(headers["X-Citadel-Final-Model"], "provider-a/primary")
                self.assertEqual(headers["X-Citadel-Failover-Count"], "0")
                self.assertEqual([call[1] for call in _FakeFailoverUpstream.calls], ["primary"])
            finally:
                server.shutdown()
                server.server_close()
                store.close()
        upstream.shutdown()
        upstream.server_close()

    def test_active_policy_on_legacy_completions_is_fail_closed(self):
        _FakeFailoverUpstream.responses = {"primary": [200], "fallback": [200]}
        _FakeFailoverUpstream.calls = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeFailoverUpstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, f"http://127.0.0.1:{upstream.server_port}/v1")
            store = StateStore(config.state_path)
            store.save_catalog([self._record("provider-a", "primary", config.endpoints[0].base_url)])
            server = LMOHTTPServer(
                ("127.0.0.1", 0),
                config,
                store,
                proxy_timeout=2,
                http_failover=HttpFailoverBoundary(active_enabled=True),
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                status, _headers, body = self._request(server, path="/v1/completions")
                self.assertEqual(status, 503)
                self.assertEqual(body["error"]["type"], "citadel_failover_not_wired")
                self.assertEqual(_FakeFailoverUpstream.calls, [])
            finally:
                server.shutdown()
                server.server_close()
                store.close()
        upstream.shutdown()
        upstream.server_close()

    def test_streaming_active_policy_remains_fail_closed(self):
        _FakeFailoverUpstream.responses = {"primary": [200], "fallback": [200]}
        _FakeFailoverUpstream.calls = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeFailoverUpstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, f"http://127.0.0.1:{upstream.server_port}/v1")
            store = StateStore(config.state_path)
            store.save_catalog([self._record("provider-a", "primary", config.endpoints[0].base_url)])
            server = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=2, http_failover=HttpFailoverBoundary(active_enabled=True))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                status, _headers, body = self._request(server, stream=True)
                self.assertEqual(status, 503)
                self.assertEqual(body["error"]["type"], "citadel_failover_not_wired")
                self.assertEqual(_FakeFailoverUpstream.calls, [])
            finally:
                server.shutdown()
                server.server_close()
                store.close()
        upstream.shutdown()
        upstream.server_close()

    def test_cross_provider_fallback_is_default_denied(self):
        _FakeFailoverUpstream.responses = {"primary": [500], "fallback": [200]}
        _FakeFailoverUpstream.calls = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _FakeFailoverUpstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, f"http://127.0.0.1:{upstream.server_port}/v1", cross_provider=True)
            store = StateStore(config.state_path)
            store.save_catalog([
                self._record("provider-a", "primary", config.endpoints[0].base_url),
                self._record("provider-b", "fallback", config.endpoints[1].base_url),
            ])
            server = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=2, http_failover=HttpFailoverBoundary(active_enabled=True))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                status, _headers, body = self._request(server)
                self.assertEqual(status, 503)
                self.assertEqual(body["error"]["type"], "citadel_routing_exhausted")
                self.assertEqual([call[1] for call in _FakeFailoverUpstream.calls], ["primary"])
            finally:
                server.shutdown()
                server.server_close()
                store.close()
        upstream.shutdown()
        upstream.server_close()

    def test_active_policy_on_responses_returns_same_fail_closed_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._config(root, "http://127.0.0.1:1/v1")
            config.model_aliases["citadel/luna"] = ModelAlias(
                "citadel/luna",
                "provider-a/primary",
                fail_closed=False,
                failover=FailoverPolicy(
                    mode="active",
                    candidates=(FailoverCandidate("provider-a/fallback", ("responses",)),),
                ),
            )
            store = StateStore(config.state_path)
            store.save_catalog([self._record("provider-a", "primary", config.endpoints[0].base_url)])
            server = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=1)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/responses",
                    data=json.dumps({
                        "model": "citadel/luna",
                        "input": "hello",
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as context:
                    urllib.request.urlopen(request, timeout=3)
                response = context.exception
                try:
                    body = json.loads(response.read().decode())
                    self.assertEqual(response.code, 503)
                    self.assertEqual(body["error"]["type"], "citadel_failover_not_wired")
                    self.assertEqual(body["error"]["code"], "active_policy_not_wired")
                finally:
                    response.close()
                self.assertEqual(store.get_model("provider-a/primary")["active_requests"], 0)
            finally:
                server.shutdown()
                server.server_close()
                store.close()


if __name__ == "__main__":
    unittest.main()
