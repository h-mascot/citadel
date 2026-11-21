from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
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


D1_2B_ALIAS = "citadel/d1-2b"
D1_2B_REVISION = "e968f6575f0d4fad928312d7af15cad90fd365c0"
UPSTREAM_KEY = "upstream-test-key"


class LlamaSystemOneHandler(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict, str | None]] = []

    def log_message(self, *_args):
        pass

    def do_POST(self):  # noqa: N802
        size = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(size).decode("utf-8")) if size else {}
        type(self).calls.append((self.path, body, self.headers.get("Authorization")))
        if self.headers.get("Authorization") != f"Bearer {UPSTREAM_KEY}":
            self._send(401, {"error": {"code": 401, "message": "Invalid API Key", "type": "authentication_error"}})
            return
        if self.path == "/v1/systemone":
            self._send(200, {
                "model": "/private/runtime/models/d1-2B-Q8_0.gguf",
                "answers": {"intent": {
                    "type": "choice",
                    "choice": "create",
                    "probabilities": {"create": 0.92, "update": 0.03, "query": 0.05},
                    "confidence": 0.92,
                }},
                "usage": {"input_tokens": 278, "output_tokens": 0},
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


class D1TwoBProfileTests(unittest.TestCase):
    def setUp(self):
        LlamaSystemOneHandler.calls = []
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), LlamaSystemOneHandler)
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        key_file = root / "d1-2b-key"
        key_file.write_text(UPSTREAM_KEY + "\n")
        os.chmod(key_file, 0o600)
        config_path = root / "config.json"
        config_path.write_text(json.dumps({
            "state_path": str(root / "state.sqlite"),
            "receipt_dir": str(root / "receipts"),
            "proxy_api_key_env": "CITADEL_D1_TEST_KEY",
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{
                "name": "d1-2b",
                "base_url": f"http://127.0.0.1:{self.upstream.server_port}",
                "kind": "openai",
                "static_only": True,
                "static_models": ["d1-2b"],
                "requires_auth": True,
                "auth_header": True,
                "api_key_command": f"cat {key_file}",
                "local_inference": True,
                "capability_profile": "typed_decisions",
            }],
            "policies": {"default": {}, "d1-2b": {"max_concurrent_requests": 1}},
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

    def _request(self, method: str, path: str, payload: dict | None = None):
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret"},
            method=method,
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    @staticmethod
    def _decision(**question_extra) -> dict:
        return {
            "model": D1_2B_ALIAS,
            "state": {"message": "I want to add a car named Ford Explorer"},
            "questions": {"intent": {
                "type": "choice",
                "instructions": "What does the user want Castlem to do?",
                "criteria": {"create": "Add a new record", "update": "Change a record", "query": "Ask only"},
                **question_extra,
            }},
        }

    def test_alias_is_synthesised_with_gguf_identity_and_raw_record_hidden(self):
        status, payload = self._request("GET", "/v1/models")
        self.assertEqual(status, 200)
        ids = {model["id"] for model in payload["data"]}
        self.assertNotIn("d1-2b/d1-2b", ids)
        model = next(model for model in payload["data"] if model["id"] == D1_2B_ALIAS)
        self.assertTrue(model["capabilities"]["typed_decisions"])
        self.assertFalse(model["capabilities"]["chat"])
        self.assertEqual(model["typed_decision"]["model"], "LiquidAI/d1-2B-GGUF")
        self.assertEqual(model["typed_decision"]["revision"], D1_2B_REVISION)
        self.assertNotIn("citadel/d1-3b", ids)

    def test_routes_to_native_systemone_with_endpoint_key_and_rewrites_identity(self):
        status, payload = self._request("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 200)
        path, body, auth = LlamaSystemOneHandler.calls[-1]
        self.assertEqual(path, "/v1/systemone")
        self.assertEqual(auth, f"Bearer {UPSTREAM_KEY}")
        self.assertNotIn("model", body)
        self.assertEqual(payload["model"], D1_2B_ALIAS)
        self.assertEqual(payload["revision"], D1_2B_REVISION)
        self.assertEqual(payload["answers"]["intent"]["choice"], "create")
        self.assertEqual(payload["usage"]["output_tokens"], 0)
        self.assertNotIn("/private/", json.dumps(payload))
        self.assertEqual(self.store.get_model("d1-2b/d1-2b")["active_requests"], 0)

    def test_multiple_true_is_rejected_before_upstream(self):
        status, payload = self._request("POST", "/v1/decisions", self._decision(multiple=True))
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "unsupported_field")
        self.assertEqual(LlamaSystemOneHandler.calls, [])

    def test_chat_on_decision_alias_is_refused_without_upstream_call(self):
        status, payload = self._request("POST", "/v1/chat/completions", {
            "model": D1_2B_ALIAS,
            "messages": [{"role": "user", "content": "hello"}],
        })
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "decision_only_model")
        self.assertEqual(LlamaSystemOneHandler.calls, [])


if __name__ == "__main__":
    unittest.main()
