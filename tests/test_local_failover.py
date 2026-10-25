from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from lmo.config import EndpointConfig, load_config
from lmo.http_failover import HttpFailoverBoundary
from lmo.server import LMOHTTPServer, LMOHandler
from lmo.state import StateStore
import test_failover_http_integration as fixtures

_FakeFailoverUpstream = fixtures._FakeFailoverUpstream


class _LocalUpstream(_FakeFailoverUpstream):
    resident = True

    def do_GET(self):
        payload = json.dumps({"models": [{"id": "fallback", "loaded": self.resident, "is_loading": False}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class LocalFailoverTests(unittest.TestCase):
    _config = fixtures.ActiveHttpFailoverServerTests._config
    _record = staticmethod(fixtures.ActiveHttpFailoverServerTests._record)
    _request = fixtures.ActiveHttpFailoverServerTests._request

    def test_endpoint_constructor_preserves_existing_positional_arguments(self):
        endpoint = EndpointConfig("local", "http://127.0.0.1/v1", "openai", False, ["model"])
        self.assertFalse(endpoint.enabled)
        self.assertEqual(endpoint.static_models, ["model"])
        self.assertFalse(endpoint.local_inference)
    @contextmanager
    def local_server(self, statuses, *, untrusted=False, cold=False, listed_unloaded=False):
        _FakeFailoverUpstream.responses = statuses
        _FakeFailoverUpstream.calls = []
        _LocalUpstream.resident = not listed_unloaded
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _LocalUpstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(Path(directory), f"http://127.0.0.1:{upstream.server_port}/v1", cross_provider=True)
            config.endpoints[:] = [replace(e, failure_domain=e.name, local_inference=not (untrusted and e.name == "provider-b")) for e in config.endpoints]
            alias = config.model_aliases["citadel/luna"]
            config.model_aliases["citadel/luna"] = replace(alias, failover=replace(alias.failover, local_only=True, overall_deadline_ms=10000))
            store = StateStore(config.state_path)
            records = [self._record("provider-a", "primary", config.endpoints[0].base_url), self._record("provider-b", "fallback", config.endpoints[1].base_url)]
            records = [replace(r, failure_domain=r.provider) for r in records]
            if cold:
                records[1] = replace(records[1], healthy=False, loaded=False, state="cold")
            store.save_catalog(records)
            server = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=2, http_failover=HttpFailoverBoundary(active_enabled=True))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                yield server
            finally:
                server.shutdown()
                server.server_close()
                store.close()
                upstream.shutdown()
                upstream.server_close()

    def test_cross_local_retry_discloses_fallback(self):
        with self.local_server({"primary": [503], "fallback": [200]}) as server:
            status, headers, payload = self._request(server)
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["citadel"]["fallback_used"])
            self.assertFalse(payload["citadel"]["cloud_fallback_used"])
            self.assertEqual(headers["X-Citadel-Cloud-Fallback"], "disabled")
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary", "fallback"])

    def test_exhaustion_is_explicit_and_never_cloud(self):
        with self.local_server({"primary": [503], "fallback": [503]}) as server:
            status, _, payload = self._request(server)
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"]["code"], "local_models_unavailable")
            self.assertIn("No cloud fallback was used", payload["error"]["message"])
            self.assertTrue(payload["error"]["trace_id"])
            self.assertEqual(len(_FakeFailoverUpstream.calls), 2)

    def test_local_boundary_rejects_unattested_loopback_proxy_before_send(self):
        with self.local_server({"primary": [503]}, untrusted=True) as server:
            status, _, payload = self._request(server)
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"]["code"], "local_boundary_denied")
            self.assertEqual(_FakeFailoverUpstream.calls, [])

    def test_buffered_stream_routes_before_sending_and_keeps_metadata(self):
        with self.local_server({"primary": [503], "fallback": [200]}) as server:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/luna", "stream": True, "messages": [{"role": "user", "content": "hello"}]}).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as response:
                data = response.read().decode()
            chunks = [json.loads(line[6:]) for line in data.splitlines() if line.startswith("data: {")]
            self.assertTrue(chunks[0]["citadel"]["fallback_used"])
            self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "fallback-ok")
            self.assertIn("[DONE]", data)
            self.assertEqual(len(_FakeFailoverUpstream.calls), 2)

    def test_config_refuses_cloud_target_even_with_local_attestation(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config.json"
            cfg.write_text(json.dumps({"endpoints": [{"name": "cloud", "kind": "openai", "base_url": "https://cloud.example/v1", "local_inference": True, "failure_domain": "cloud", "static_models": ["model"]}], "aliases": {"local": {"target": "cloud/model", "fail_closed": False, "failover": {"mode": "active", "local_only": True}}}}))
            with self.assertRaisesRegex(ValueError, "attested local"):
                load_config(cfg)

    def test_local_policy_rejects_unprotected_modes(self):
        for mode, fail_closed in [("observe", False), ("active", True)]:
            with self.subTest(mode=mode, fail_closed=fail_closed), tempfile.TemporaryDirectory() as directory:
                cfg = Path(directory) / "config.json"
                cfg.write_text(json.dumps({"endpoints": [{"name": "local", "base_url": "http://127.0.0.1:1/v1", "local_inference": True, "failure_domain": "local", "static_models": ["model"]}], "aliases": {"local": {"target": "local/model", "fail_closed": fail_closed, "failover": {"mode": mode, "local_only": True}}}}))
                with self.assertRaisesRegex(ValueError, "protected execution"):
                    load_config(cfg)

    def test_unsupported_qwen_features_skip_only_fallback(self):
        for extra in [{"n": 2}, {"logprobs": True}, {"parallel_tool_calls": False}, {"functions": []}, {"stop": ["END"]}, {"logit_bias": {"1": -100}}, {"response_format": {"type": "json_schema"}}, {"seed": 42}, {"unknown_constraint": True}, {"chat_template_kwargs": {"unknown_constraint": True}}, {"tool_choice": "required"}, {"tool_choice": {"type": "function", "function": {"name": "get_weather"}}}]:
            with self.subTest(extra=extra), self.local_server({"primary": [503], "fallback": [200]}) as server:
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/luna", "messages": [{"role": "user", "content": "hello"}], **extra}).encode(), headers={"Content-Type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(req, timeout=5)
                caught.exception.close()
                self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_whitespace_keepalive_cannot_extend_absolute_deadline(self):
        def keepalive(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(200)
            handler.end_headers()
            try:
                for _ in range(20):
                    handler.wfile.write(b" ")
                    handler.wfile.flush()
                    time.sleep(0.15)
                handler.wfile.write(b'{"choices":[{"message":{"content":"late"}}]}')
            except (BrokenPipeError, ConnectionResetError):
                pass
        with patch.object(_FakeFailoverUpstream, "do_POST", keepalive), self.local_server({}) as server:
            alias = server.config.model_aliases["citadel/luna"]
            server.config.model_aliases["citadel/luna"] = replace(alias, failover=replace(alias.failover, overall_deadline_ms=1500))
            started = time.monotonic()
            status, _, payload = self._request(server)
            self.assertLess(time.monotonic() - started, 2.5)
            self.assertEqual(status, 504)
            self.assertFalse(payload["error"]["retryable"])

    def test_status_keepalive_cannot_extend_absolute_deadline(self):
        def slow_status(handler):
            handler.send_response(200)
            handler.end_headers()
            try:
                for _ in range(20):
                    handler.wfile.write(b" ")
                    handler.wfile.flush()
                    time.sleep(0.15)
                handler.wfile.write(b'{"models":[]}')
            except (BrokenPipeError, ConnectionResetError):
                pass
        with patch.object(_LocalUpstream, "do_GET", slow_status), self.local_server({"primary": [503]}) as server:
            alias = server.config.model_aliases["citadel/luna"]
            server.config.model_aliases["citadel/luna"] = replace(alias, failover=replace(alias.failover, overall_deadline_ms=1500))
            started = time.monotonic()
            status, _, _ = self._request(server)
            self.assertLess(time.monotonic() - started, 2.5)
            self.assertGreaterEqual(status, 400)
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_strict_and_custom_tools_cannot_downgrade_to_best_effort(self):
        for tool in [{"type": "function", "function": {"name": "strict_tool", "strict": True}}, {"type": "custom", "custom": {"name": "custom_tool"}}]:
            with self.subTest(tool=tool), self.local_server({"primary": [503]}) as server:
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/luna", "tools": [tool], "messages": [{"role": "user", "content": "hello"}]}).encode(), headers={"Content-Type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(req, timeout=5)
                caught.exception.close()
                self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_vision_is_not_downgraded_to_text_fallback(self):
        with self.local_server({"primary": [503], "fallback": [200]}) as server:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/luna", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}).encode(), headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req, timeout=5)
            caught.exception.close()
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_input_error_is_terminal_and_does_not_fallback(self):
        with self.local_server({"primary": [400], "fallback": [200]}) as server:
            status, _, payload = self._request(server)
            self.assertEqual(status, 400)
            self.assertFalse(payload["error"]["retryable"])
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_fallback_respects_destination_capacity(self):
        with self.local_server({"primary": [503], "fallback": [200]}) as server:
            alias = server.config.model_aliases["citadel/luna"]
            server.config.model_aliases["citadel/luna"] = replace(alias, max_concurrent_requests=6)
            server.config.policies["provider-b/fallback"] = replace(server.config.policies["default"], max_concurrent_requests=1)
            server.store.try_begin_request("provider-b/fallback", 1, request={"request_id": "occupied"})
            status, _, _ = self._request(server)
            self.assertEqual(status, 503)
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_available_but_unloaded_fallback_is_not_admitted(self):
        with self.local_server({"primary": [503], "fallback": [200]}, listed_unloaded=True) as server:
            self.assertTrue(server.store.get_model("provider-b/fallback")["loaded"])
            status, _, payload = self._request(server)
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"]["code"], "local_models_unavailable")
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_explicit_completion_token_cap_survives_attempt_defaults(self):
        sent = []
        original = LMOHandler._prepare_upstream_body
        def capture(handler, body, record, endpoint):
            sent.append(dict(body))
            return original(handler, body, record, endpoint)
        with self.local_server({"primary": [200]}) as server:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/luna", "max_completion_tokens": 32, "messages": [{"role": "user", "content": "hello"}]}).encode(), headers={"Content-Type": "application/json"})
            with patch.object(server.RequestHandlerClass, "_prepare_upstream_body", capture):
                with urllib.request.urlopen(req, timeout=5) as response:
                    response.read()
            self.assertEqual(sent[0]["max_completion_tokens"], 32)
            self.assertNotIn("max_tokens", sent[0])

    def test_primary_can_use_more_than_half_deadline_without_timeout(self):
        original = _FakeFailoverUpstream.do_POST
        def slow(handler):
            time.sleep(2.2)
            original(handler)
        with patch.object(_FakeFailoverUpstream, "do_POST", slow), self.local_server({"primary": [200]}) as server:
            alias = server.config.model_aliases["citadel/luna"]
            server.config.model_aliases["citadel/luna"] = replace(alias, failover=replace(alias.failover, overall_deadline_ms=4000))
            status, _, _ = self._request(server)
            self.assertEqual(status, 200)

    def test_ambiguous_timeout_is_not_advertised_retryable(self):
        with self.local_server({}) as server:
            client = urllib.request.build_opener()
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", data=json.dumps({"model": "citadel/luna", "messages": [{"role": "user", "content": "hello"}]}).encode(), headers={"Content-Type": "application/json"})
            with patch("lmo.server.urllib.request.build_opener") as build:
                build.return_value.open.side_effect = TimeoutError
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    client.open(req, timeout=5)
            payload = json.loads(caught.exception.read())
            caught.exception.close()
            self.assertEqual(caught.exception.code, 504)
            self.assertFalse(payload["error"]["retryable"])

    def test_cold_fallback_is_explicitly_unavailable_without_starting_lifecycle(self):
        with self.local_server({"primary": [503], "fallback": [200]}, cold=True, listed_unloaded=True) as server:
            server.config.policies["provider-b/fallback"] = replace(server.config.policies["default"], load_command=["test-loader"])
            with patch("lmo.server.ensure_ready_in_scope") as load:
                status, _, payload = self._request(server)
            self.assertEqual(status, 503)
            self.assertEqual(payload["error"]["code"], "local_models_unavailable")
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])
            load.assert_not_called()

    def test_recovered_fallback_uses_live_residency_despite_stale_catalog(self):
        with self.local_server({"primary": [503], "fallback": [200]}, cold=True) as server:
            status, _, payload = self._request(server)
            self.assertEqual(status, 200, payload)
            self.assertTrue(server.store.get_model("provider-b/fallback")["loaded"])
            self.assertTrue(server.store.get_model("provider-b/fallback")["healthy"])

    def test_recovered_primary_ignores_stale_discovery_health(self):
        with self.local_server({"primary": [200]}) as server:
            server.store.update_model_payload("provider-a/primary", healthy=False, loaded=False, state="cold")
            status, _, _ = self._request(server)
            self.assertEqual(status, 200)
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_missing_fallback_does_not_break_healthy_primary(self):
        with self.local_server({"primary": [200]}) as server:
            server.store.save_catalog([self._record("provider-a", "primary", server.config.endpoints[0].base_url)])
            status, _, _ = self._request(server)
            self.assertEqual(status, 200)
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_disabled_fallback_with_stale_record_is_not_dispatched(self):
        with self.local_server({"primary": [503], "fallback": [200]}) as server:
            server.config.endpoints[1] = replace(server.config.endpoints[1], enabled=False)
            status, _, _ = self._request(server)
            self.assertEqual(status, 503)
            self.assertEqual([c[1] for c in _FakeFailoverUpstream.calls], ["primary"])

    def test_openai_client_reconstructs_buffered_tool_calls(self):
        try:
            from openai import OpenAI
        except ImportError:
            self.skipTest("OpenAI SDK integration requires the Hermes runtime")

        def tool_response(handler):
            request = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            payload = {"id": "tool-completion", "object": "chat.completion", "model": "fallback", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "reasoning_content": "tool needed", "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"London\"}"}}]}}], "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}
            payload["choices"][0]["logprobs"] = {"content": [{"token": "weather", "logprob": -0.2, "bytes": [119], "top_logprobs": []}]}
            raw = json.dumps(payload).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        with patch.object(_FakeFailoverUpstream, "do_POST", tool_response), self.local_server({}) as server:
            with OpenAI(base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key="test", max_retries=0, timeout=5) as client:
                chunks = list(client.chat.completions.create(model="citadel/luna", messages=[{"role": "user", "content": "weather"}], tools=[{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}], stream=True, logprobs=True, stream_options={"include_usage": True}))
            call = chunks[0].choices[0].delta.tool_calls[0]
            self.assertEqual((call.index, call.id, call.function.name), (0, "call-1", "get_weather"))
            self.assertEqual(json.loads(call.function.arguments), {"city": "London"})
            self.assertEqual(chunks[0].choices[0].delta.model_extra["reasoning_content"], "tool needed")
            self.assertEqual(chunks[-1].choices[0].finish_reason, "tool_calls")
            self.assertEqual(chunks[-1].usage.total_tokens, 8)
            self.assertFalse(chunks[0].model_extra["citadel"]["fallback_used"])
            self.assertEqual(chunks[0].choices[0].logprobs.content[0].token, "weather")
            self.assertEqual(server.store.load_traces()[0]["usage"]["total_tokens"], 8)


if __name__ == "__main__":
    unittest.main()
