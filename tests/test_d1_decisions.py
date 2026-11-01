from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest import mock

from lmo.config import load_config
from lmo.server import create_server
from lmo.state import StateStore


D1_ALIAS = "citadel/d1-3b"
D1_REVISION = "051bcc464b01b9f92942b364d9586b0ef5912432"


class D1UpstreamHandler(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict]] = []
    forced_status: int | None = None

    def log_message(self, *_args):
        pass

    def do_POST(self):  # noqa: N802
        size = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(size).decode("utf-8")) if size else {}
        type(self).calls.append((self.path, body))
        if type(self).forced_status is not None:
            self._send(type(self).forced_status, {"error": {"message": "forced failure"}})
            return
        if self.path == "/system_one":
            self._send(200, {
                "answers": {"refund": {"type": "noul", "noul": 0.9}},
                "usage": {"input_tokens": 7, "output_tokens": 0},
                "model": "LiquidAI/d1-3B",
                "revision": D1_REVISION,
            })
            return
        if self.path == "/v1/chat/completions":
            self._send(200, {
                "id": "chat-ok",
                "object": "chat.completion",
                "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "chat-ok"}, "finish_reason": "stop"}],
            })
            return
        self._send(404, {"error": {"message": "not found"}})

    def _send(self, status: int, payload: dict):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class D1DecisionHTTPTests(unittest.TestCase):
    def setUp(self):
        D1UpstreamHandler.calls = []
        D1UpstreamHandler.forced_status = None
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), D1UpstreamHandler)
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        config_path = root / "config.json"
        config_path.write_text(json.dumps({
            "state_path": str(root / "state.sqlite"),
            "receipt_dir": str(root / "receipts"),
            "proxy_api_key_env": "CITADEL_D1_TEST_KEY",
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [
                {
                    "name": "d1-3b",
                    "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
                    "kind": "openai",
                    "static_only": True,
                    "static_models": ["d1-3B"],
                    "requires_auth": False,
                    "capability_profile": "typed_decisions",
                },
                {
                    "name": "chat",
                    "base_url": f"http://127.0.0.1:{self.upstream.server_port}/v1",
                    "kind": "openai",
                    "static_only": True,
                    "static_models": ["chat-model"],
                    "requires_auth": False,
                },
            ],
            "policies": {"default": {}, "d1-3b": {"max_concurrent_requests": 1}},
        }))
        self.env = mock.patch.dict("os.environ", {"CITADEL_D1_TEST_KEY": "secret"})
        self.env.start()
        self.config = load_config(config_path)
        self.store = StateStore(self.config.state_path)
        self.server = create_server("127.0.0.1", 0, self.config, self.store, codex_adapters={})
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=2)
        self.env.stop()
        self.tempdir.cleanup()

    def _request(self, path: str, payload: dict | None = None, *, auth: bool = True, api_key: bool = False):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["x-api-key" if api_key else "Authorization"] = "secret" if api_key else "Bearer secret"
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers=headers,
            method="POST" if path != "/v1/models" else "GET",
        )
        if path == "/v1/models":
            request = Request(request.full_url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    @staticmethod
    def _valid_request(model: str = D1_ALIAS) -> dict:
        return {
            "model": model,
            "state": {"message": "refund requested"},
            "questions": {
                "refund": {
                    "type": "noul",
                    "instructions": "Is this a refund request?",
                }
            },
        }

    def test_proxy_auth_alias_scope_and_catalog_metadata(self):
        status, payload = self._request("/v1/decisions", self._valid_request(), auth=False)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["scope"], "proxy")
        self.assertEqual(D1UpstreamHandler.calls, [])

        status, payload = self._request("/v1/models", auth=True, api_key=True)
        self.assertEqual(status, 200)
        models = payload["data"]
        self.assertNotIn("d1-3b/d1-3B", {model["id"] for model in models})
        decision_model = next(model for model in models if model["id"] == D1_ALIAS)
        self.assertEqual(decision_model["capabilities"]["typed_decisions"], True)
        self.assertFalse(decision_model["capabilities"]["chat"])
        self.assertFalse(decision_model["capabilities"]["completions"])
        self.assertFalse(decision_model["capabilities"]["responses"])
        self.assertEqual(decision_model["typed_decision"]["revision"], D1_REVISION)
        self.assertEqual(decision_model["metadata"]["revision"], D1_REVISION)

        status, payload = self._request("/v1/decisions", self._valid_request(model="d1-3b/d1-3B"))
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["type"], "model_not_routeable")

        status, payload = self._request("/v1/decisions", self._valid_request(model="chat-model"))
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["type"], "model_not_routeable")

    def test_typed_schema_and_native_route(self):
        invalid = self._valid_request()
        invalid["questions"]["refund"]["unexpected"] = True
        status, payload = self._request("/v1/decisions", invalid)
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "unsupported_field")
        self.assertEqual(D1UpstreamHandler.calls, [])

        status, payload = self._request("/v1/decisions", self._valid_request())
        self.assertEqual(status, 200)
        self.assertEqual(payload["model"], D1_ALIAS)
        self.assertEqual(payload["revision"], D1_REVISION)
        self.assertEqual(payload["answers"]["refund"]["type"], "noul")
        self.assertEqual(D1UpstreamHandler.calls[-1][0], "/system_one")
        self.assertNotIn("model", D1UpstreamHandler.calls[-1][1])
        self.assertEqual(self.store.get_model("d1-3b/d1-3B")["active_requests"], 0)

    def test_decision_only_alias_rejects_chat_completions_and_responses(self):
        for path, body in (
            ("/v1/chat/completions", {"messages": []}),
            ("/v1/completions", {"prompt": "hello"}),
            ("/v1/responses", {"input": "hello"}),
        ):
            with self.subTest(path=path):
                request_body = {"model": D1_ALIAS, **body}
                status, payload = self._request(path, request_body)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["type"], "decision_only_model")
                self.assertEqual(payload["error"]["supported_endpoint"], "/v1/decisions")
        self.assertEqual(D1UpstreamHandler.calls, [])
        self.assertEqual(self.store.get_model("d1-3b/d1-3B")["active_requests"], 0)

    def test_admission_cleanup_after_upstream_failure(self):
        D1UpstreamHandler.forced_status = 503
        status, payload = self._request("/v1/decisions", self._valid_request())
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["type"], "upstream_5xx")
        self.assertEqual(self.store.get_model("d1-3b/d1-3B")["active_requests"], 0)

    def test_existing_chat_path_is_unchanged(self):
        status, payload = self._request("/v1/chat/completions", {
            "model": "chat-model",
            "messages": [{"role": "user", "content": "hello"}],
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["choices"][0]["message"]["content"], "chat-ok")
        self.assertEqual(D1UpstreamHandler.calls[-1], ("/v1/chat/completions", {"model": "chat-model", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 4096}))


if __name__ == "__main__":
    unittest.main()
