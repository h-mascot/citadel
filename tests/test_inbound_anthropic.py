"""Inbound /v1/messages (Anthropic Messages dialect) — passthrough tests.

Citadel accepts Anthropic-native requests on /v1/messages and relays them
verbatim to anthropic-messages upstreams (model rewritten to the route id).
Cross-dialect targets are rejected with an Anthropic-shaped 400 so clients
fail fast instead of getting a silently lossy translation.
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

ANTHROPIC_SSE = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_s","model":"claude-fable-5"}}\n\n'
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


class FakeAnthropicHandler(BaseHTTPRequestHandler):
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
        if self.path != "/v1/messages":
            self.send_response(404)
            self.end_headers()
            return
        if type(self).forced_error_status is not None:
            self._send(
                int(type(self).forced_error_status),
                type(self).forced_error_body or {"type": "error", "error": {"type": "api_error", "message": "forced"}},
                headers=type(self).forced_error_headers,
            )
            return
        if body.get("stream") is True:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", str(len(ANTHROPIC_SSE)))
            self.end_headers()
            self.wfile.write(ANTHROPIC_SSE)
            return
        if body.get("tools") and not body.get("system"):
            self._send(
                200,
                {
                    "id": "msg_tool",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model", ""),
                    "content": [
                        {"type": "tool_use", "id": "toolu_test", "name": "record_smoke", "input": {"ok": True}},
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 5, "output_tokens": 7},
                },
            )
            return
        self._send(
            200,
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": body.get("model", ""),
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "text", "text": "ok:" + body.get("model", "")},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 7},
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


class InboundAnthropicCase(unittest.TestCase):
    def setUp(self):
        FakeAnthropicHandler.last_headers = {}
        FakeAnthropicHandler.last_body = {}
        FakeAnthropicHandler.forced_error_status = None
        FakeAnthropicHandler.forced_error_body = None
        FakeAnthropicHandler.forced_error_headers = {}
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropicHandler)
        self.fake_thread = threading.Thread(target=self.fake.serve_forever, daemon=True)
        self.fake_thread.start()
        self.base = f"http://127.0.0.1:{self.fake.server_port}/v1"
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown()
        self.fake.server_close()
        self.tmp.cleanup()
        os.environ.pop("CITADEL_TEST_PROXY_TOKEN", None)

    def _server(self, extra_config: dict | None = None, endpoint_kind: str = "anthropic-messages"):
        cfg_path = Path(self.tmp.name) / "config.json"
        config = {
            "state_path": str(Path(self.tmp.name) / "state.sqlite"),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [
                {
                    "name": "anthropic",
                    "base_url": self.base,
                    "kind": endpoint_kind,
                    "enabled": True,
                    "static_only": True,
                    "static_models": ["claude-fable-5"],
                    "auth_header": True,
                    "headers": {"anthropic-version": "2023-06-01"},
                    "compat": {"supportsTemperature": False},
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

    def test_messages_passthrough_preserves_body_and_response(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "anthropic/claude-fable-5",
                "max_tokens": 512,
                "system": [{"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}],
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "", "signature": "sig"},
                            {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Lagos"}},
                        ],
                    },
                    {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "31C"}],
                    },
                ],
                "tools": [{"name": "get_weather", "description": "d", "input_schema": {"type": "object"}}],
                "metadata": {"user_id": "book"},
            }
            with self._post(root, "/v1/messages", payload) as r:
                out = json.loads(r.read().decode())
                trace_id = r.headers.get("X-Citadel-Trace-Id")
            self.assertIsNotNone(trace_id)
            sent = FakeAnthropicHandler.last_body
            self.assertEqual(sent["model"], "claude-fable-5")
            self.assertEqual(sent["messages"], payload["messages"])
            self.assertEqual(sent["system"], payload["system"])
            self.assertEqual(sent["tools"], payload["tools"])
            self.assertEqual(sent["metadata"], payload["metadata"])
            self.assertEqual(out["type"], "message")
            self.assertEqual(out["stop_reason"], "end_turn")
            self.assertEqual(out["content"][0]["type"], "thinking")
            self.assertEqual(out["content"][1]["text"], "ok:claude-fable-5")
            self.assertEqual(out["usage"], {"input_tokens": 5, "output_tokens": 7})
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_messages_resolves_aliases(self):
        srv, store = self._server({"model_aliases": {"citadel/fable": {"target": "anthropic/claude-fable-5"}}})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "citadel/fable", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
            with self._post(root, "/v1/messages", payload) as r:
                out = json.loads(r.read().decode())
            self.assertEqual(FakeAnthropicHandler.last_body["model"], "claude-fable-5")
            self.assertEqual(out["content"][1]["text"], "ok:claude-fable-5")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_messages_streaming_relays_sse_verbatim(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "anthropic/claude-fable-5",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            }
            with self._post(root, "/v1/messages", payload) as r:
                content_type = r.headers.get("Content-Type", "")
                raw = r.read()
            self.assertIn("text/event-stream", content_type)
            self.assertEqual(raw, ANTHROPIC_SSE)
            self.assertIs(FakeAnthropicHandler.last_body.get("stream"), True)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()


    def test_chat_completions_streaming_converts_anthropic_to_openai_sse(self):
        srv, store = self._server({"model_aliases": {"citadel/fable": {"target": "anthropic/claude-fable-5"}}})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "citadel/fable",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            }
            with self._post(root, "/v1/chat/completions", payload) as r:
                content_type = r.headers.get("Content-Type", "")
                raw = r.read()
            self.assertIn("text/event-stream", content_type)
            self.assertIn(b"data: ", raw)
            self.assertIn(b"ok:claude-fable-5", raw)
            self.assertIn(b"finish_reason", raw)
            self.assertIn(b"data: [DONE]", raw)
            self.assertEqual(FakeAnthropicHandler.last_body["model"], "claude-fable-5")
            self.assertNotEqual(FakeAnthropicHandler.last_body.get("stream"), True)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()


    def test_chat_completions_tools_convert_to_anthropic_and_back(self):
        srv, store = self._server({"model_aliases": {"citadel/fable": {"target": "anthropic/claude-fable-5"}}})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {
                "model": "citadel/fable",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "call the tool"}],
                "tools": [{"type": "function", "function": {"name": "record_smoke", "description": "record", "parameters": {"type": "object", "properties": {"ok": {"type": "boolean"}}}}}],
            }
            with self._post(root, "/v1/chat/completions", payload) as r:
                raw = r.read()
            self.assertIn(b"tool_calls", raw)
            self.assertIn(b"record_smoke", raw)
            self.assertIn(b"finish_reason", raw)
            self.assertEqual(FakeAnthropicHandler.last_body["tools"][0]["name"], "record_smoke")
            self.assertEqual(FakeAnthropicHandler.last_body["tools"][0]["input_schema"]["type"], "object")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_messages_forwards_anthropic_beta_header(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "anthropic/claude-fable-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
            with self._post(root, "/v1/messages", payload, headers={"anthropic-beta": "server-side-fallback-2026-06-01"}):
                pass
            self.assertEqual(FakeAnthropicHandler.last_headers.get("anthropic-beta"), "server-side-fallback-2026-06-01")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_messages_rejects_cross_dialect_upstream(self):
        srv, store = self._server(endpoint_kind="openai")
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "anthropic/claude-fable-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/messages", payload)
            self.assertEqual(ctx.exception.code, 400)
            out = json.loads(ctx.exception.read().decode())
            self.assertEqual(out["type"], "error")
            self.assertEqual(out["error"]["type"], "invalid_request_error")
            self.assertIn("/v1/chat/completions", out["error"]["message"])
            # nothing reached the upstream
            self.assertEqual(FakeAnthropicHandler.last_body, {})
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_messages_unknown_model_404(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "nope/missing", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/messages", payload)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_messages_forwards_upstream_error_verbatim(self):
        FakeAnthropicHandler.forced_error_status = 429
        FakeAnthropicHandler.forced_error_body = {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "slow down"},
        }
        FakeAnthropicHandler.forced_error_headers = {"retry-after": "7"}
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "anthropic/claude-fable-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/messages", payload)
            self.assertEqual(ctx.exception.code, 429)
            self.assertEqual(ctx.exception.headers.get("retry-after"), "7")
            out = json.loads(ctx.exception.read().decode())
            self.assertEqual(out["error"]["type"], "rate_limit_error")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_proxy_auth_accepts_bearer_and_x_api_key(self):
        os.environ["CITADEL_TEST_PROXY_TOKEN"] = "sekrit"
        srv, store = self._server({"proxy_api_key_env": "CITADEL_TEST_PROXY_TOKEN"})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            payload = {"model": "anthropic/claude-fable-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
            with self._post(root, "/v1/messages", payload, headers={"Authorization": "Bearer sekrit"}) as r:
                self.assertEqual(r.status, 200)
            with self._post(root, "/v1/messages", payload, headers={"x-api-key": "sekrit"}) as r:
                self.assertEqual(r.status, 200)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/messages", payload, headers={"x-api-key": "wrong"})
            self.assertEqual(ctx.exception.code, 401)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/messages", payload)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()


if __name__ == "__main__":
    unittest.main()
