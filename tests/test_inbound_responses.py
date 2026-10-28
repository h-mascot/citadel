"""Inbound /v1/responses (OpenAI Responses API) — passthrough tests.

Citadel accepts OpenAI Responses-native requests on /v1/responses and relays
them verbatim to openai-responses / azure-openai-responses upstreams (model
rewritten to the route id). Other upstream kinds are rejected with a clear
400 so clients fail fast instead of getting a silently lossy translation.
Mirrors the proven /v1/messages Anthropic passthrough (commit 84f6355).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from lmo.config import load_config
from lmo.server import create_server
from lmo.state import StateStore

RESPONSES_SSE = (
    b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_s","model":"gpt-test"}}\n\n'
    b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_s","status":"completed"}}\n\n'
)


class FakeResponsesHandler(BaseHTTPRequestHandler):
    last_headers: dict[str, str] = {}
    last_body: dict = {}
    forced_error_status: int | None = None
    forced_error_body: dict | None = None
    forced_error_headers: dict[str, str] = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            self._send(200, {"object": "list", "data": []})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        type(self).last_headers = {k.lower(): v for k, v in self.headers.items()}
        type(self).last_body = body
        if self.path != "/responses":
            self.send_response(404)
            self.end_headers()
            return
        if type(self).forced_error_status is not None:
            self._send(
                int(type(self).forced_error_status),
                type(self).forced_error_body or {"error": {"message": "forced upstream error"}},
                headers=type(self).forced_error_headers,
            )
            return
        if body.get("stream") is True:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", str(len(RESPONSES_SSE)))
            self.end_headers()
            self.wfile.write(RESPONSES_SSE)
            return
        # Non-streaming: echo model + build a Responses-format payload.
        if body.get("tools") and body.get("input"):
            self._send(
                200,
                {
                    "id": "resp_tool",
                    "object": "response",
                    "model": body.get("model", ""),
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_test",
                            "call_id": "call_test",
                            "name": body["tools"][0].get("name", "record_smoke"),
                            "arguments": '{"ok":true}',
                        }
                    ],
                    "usage": {"input_tokens": 5, "output_tokens": 7, "total_tokens": 12},
                },
            )
            return
        self._send(
            200,
            {
                "id": "resp_test",
                "object": "response",
                "model": body.get("model", ""),
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_test",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok:" + body.get("model", "")}],
                    }
                ],
                "usage": {"input_tokens": 5, "output_tokens": 7, "total_tokens": 12},
            },
        )

    def _send(self, status: int, obj: dict, headers: dict[str, str] | None = None):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class InboundResponsesCase(unittest.TestCase):
    def setUp(self):
        FakeResponsesHandler.last_headers = {}
        FakeResponsesHandler.last_body = {}
        FakeResponsesHandler.forced_error_status = None
        FakeResponsesHandler.forced_error_body = None
        FakeResponsesHandler.forced_error_headers = {}
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeResponsesHandler)
        self.fake_thread = threading.Thread(target=self.fake.serve_forever, daemon=True)
        self.fake_thread.start()
        # The upstream is bare (no /v1), so Citadel appends /responses.
        self.base = f"http://127.0.0.1:{self.fake.server_port}"
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown()
        self.fake.server_close()
        self.tmp.cleanup()
        os.environ.pop("CITADEL_TEST_PROXY_TOKEN", None)

    def _server(self, extra_config: dict | None = None, endpoint_kind: str = "openai-responses"):
        cfg_path = Path(self.tmp.name) / "config.json"
        config = {
            "state_path": str(Path(self.tmp.name) / "state.sqlite"),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [
                {
                    "name": "sol",
                    "base_url": self.base,
                    "kind": endpoint_kind,
                    "enabled": True,
                    "static_only": True,
                    "static_models": ["gpt-test"],
                    "auth_header": True,
                    "compat": {"supportsTemperature": True},
                }
            ],
            "policies": {"default": {"expose_to_openclaw": True}},
        }
        if extra_config:
            config.update(extra_config)
        cfg_path.write_text(json.dumps(config))
        cfg = load_config(cfg_path)
        store = StateStore(cfg.state_path)
        srv = create_server("127.0.0.1", 0, cfg, store)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        return srv, store

    def _post(self, root: str, path: str, payload: dict, headers: dict[str, str] | None = None):
        req = urllib.request.Request(
            root + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        return urllib.request.urlopen(req)

    # ------------------------------------------------------------------
    # 1. Auth
    # ------------------------------------------------------------------
    def test_responses_requires_auth(self):
        os.environ["CITADEL_TEST_PROXY_TOKEN"] = "sekrit"
        srv, store = self._server({"proxy_api_key_env": "CITADEL_TEST_PROXY_TOKEN"})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "sol/gpt-test", "input": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/responses", payload)
            self.assertEqual(ctx.exception.code, 401)
            out = json.loads(ctx.exception.read().decode())
            self.assertEqual(out["error"]["type"], "unauthorized")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    # ------------------------------------------------------------------
    # 2. Non-Responses-kind models are rejected
    # ------------------------------------------------------------------
    def test_responses_rejects_non_responses_upstream(self):
        srv, store = self._server(endpoint_kind="openai")
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "sol/gpt-test", "input": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/responses", payload)
            self.assertEqual(ctx.exception.code, 400)
            out = json.loads(ctx.exception.read().decode())
            self.assertIn("error", out)
            # Nothing reached the upstream.
            self.assertEqual(FakeResponsesHandler.last_body, {})
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    # ------------------------------------------------------------------
    # 3. Non-streaming passthrough preserves body + returns upstream payload
    # ------------------------------------------------------------------
    def test_responses_passthrough_preserves_body_and_response(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "sol/gpt-test",
                "input": [
                    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "be brief"}]},
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                ],
                "max_output_tokens": 512,
                "temperature": 0.5,
                "metadata": {"session_id": "abc"},
            }
            with self._post(root, "/v1/responses", payload) as r:
                out = json.loads(r.read().decode())
                trace_id = r.headers.get("X-Citadel-Trace-Id")
            self.assertIsNotNone(trace_id)
            sent = FakeResponsesHandler.last_body
            # Model rewritten to route_model.
            self.assertEqual(sent["model"], "gpt-test")
            # Body forwarded verbatim except model.
            self.assertEqual(sent["input"], payload["input"])
            self.assertEqual(sent["max_output_tokens"], 512)
            self.assertEqual(sent["temperature"], 0.5)
            self.assertEqual(sent["metadata"], payload["metadata"])
            # Upstream payload relayed.
            self.assertEqual(out["object"], "response")
            self.assertEqual(out["status"], "completed")
            self.assertEqual(out["output"][0]["content"][0]["text"], "ok:gpt-test")
            self.assertEqual(out["usage"]["total_tokens"], 12)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_responses_translates_max_tokens_for_codex_clients(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "sol/gpt-test",
                "input": "hi",
                "max_tokens": 512,
            }
            with self._post(root, "/v1/responses", payload) as r:
                self.assertEqual(r.status, 200)
                r.read()
            sent = FakeResponsesHandler.last_body
            self.assertNotIn("max_tokens", sent)
            self.assertEqual(sent["max_output_tokens"], 512)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    # ------------------------------------------------------------------
    # 4. Streaming SSE relay (verbatim)
    # ------------------------------------------------------------------
    def test_responses_streaming_relays_sse_verbatim(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "sol/gpt-test",
                "stream": True,
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            }
            with self._post(root, "/v1/responses", payload) as r:
                content_type = r.headers.get("Content-Type", "")
                raw = r.read()
            self.assertIn("text/event-stream", content_type)
            self.assertEqual(raw, RESPONSES_SSE)
            self.assertIs(FakeResponsesHandler.last_body.get("stream"), True)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    # ------------------------------------------------------------------
    # 5. Tool definitions survive passthrough round-trip
    # ------------------------------------------------------------------
    def test_responses_tools_survive_passthrough(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "sol/gpt-test",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "call the tool"}]}],
                "tools": [
                    {
                        "type": "function",
                        "name": "record_smoke",
                        "description": "record a smoke result",
                        "parameters": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                    }
                ],
                "tool_choice": "auto",
            }
            with self._post(root, "/v1/responses", payload) as r:
                out = json.loads(r.read().decode())
            sent = FakeResponsesHandler.last_body
            # Tools forwarded verbatim.
            self.assertEqual(sent["tools"], payload["tools"])
            self.assertEqual(sent["tool_choice"], "auto")
            # Upstream returned a function_call item.
            self.assertEqual(out["output"][0]["type"], "function_call")
            self.assertEqual(out["output"][0]["name"], "record_smoke")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    # ------------------------------------------------------------------
    # Bonus: unknown model 404, upstream error verbatim, alias resolution
    # ------------------------------------------------------------------
    def test_responses_unknown_model_404(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "nope/missing", "input": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/responses", payload)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_responses_forwards_upstream_error_verbatim(self):
        FakeResponsesHandler.forced_error_status = 429
        FakeResponsesHandler.forced_error_body = {
            "error": {"type": "rate_limit_error", "message": "slow down"},
        }
        FakeResponsesHandler.forced_error_headers = {"retry-after": "7"}
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "sol/gpt-test", "input": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/responses", payload)
            self.assertEqual(ctx.exception.code, 429)
            self.assertEqual(ctx.exception.headers.get("retry-after"), "7")
            out = json.loads(ctx.exception.read().decode())
            self.assertEqual(out["error"]["type"], "rate_limit_error")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_responses_resolves_aliases(self):
        srv, store = self._server({"model_aliases": {"citadel/test": {"target": "sol/gpt-test"}}})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "citadel/test", "input": [{"role": "user", "content": "hi"}]}
            with self._post(root, "/v1/responses", payload) as r:
                out = json.loads(r.read().decode())
            self.assertEqual(FakeResponsesHandler.last_body["model"], "gpt-test")
            self.assertEqual(out["output"][0]["content"][0]["text"], "ok:gpt-test")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()


if __name__ == "__main__":
    unittest.main()
