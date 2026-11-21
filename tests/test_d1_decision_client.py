from __future__ import annotations

import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest import mock

from lmo.config import load_config
from lmo.decision_api import parse_decision_clients
from lmo.server import create_server
from lmo.state import StateStore


D1_2B = "citadel/d1-2b"
D1_3B = "citadel/d1-3b"
PROXY_KEY = "proxy-key-for-tests-only-0123456789abcdef"
CLIENT_KEY = "castlem-decision-key-for-tests-0123456789"
UPSTREAM_KEY = "d1-upstream-key-for-tests-0123456789"
MARKER = "ZEBRA-HOUSEHOLD-MARKER"
ANSWER_LABEL = "PELICANLABEL"
PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + MARKER.encode() * 4).decode()


class Upstream(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict, str | None]] = []
    mode = "ok"
    redirect_to = ""

    def log_message(self, *_args):
        pass

    def do_POST(self):  # noqa: N802
        size = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(size).decode("utf-8")) if size else {}
        type(self).calls.append((self.path, body, self.headers.get("Authorization")))
        if type(self).mode == "redirect":
            self.send_response(302)
            self.send_header("Location", type(self).redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if type(self).mode == "malformed":
            self._send(200, {"content": "not a decision"})
            return
        if self.path == "/v1/systemone":
            if self.headers.get("Authorization") != f"Bearer {UPSTREAM_KEY}":
                self._send(401, {"error": {"message": "Invalid API Key"}})
                return
            self._send(200, {
                "model": "/private/runtime/models/d1-2B-Q8_0.gguf",
                "answers": {"pick": {"type": "choice", "choice": ANSWER_LABEL,
                                     "probabilities": {ANSWER_LABEL: 0.9, "other": 0.1}, "confidence": 0.9}},
                "usage": {"input_tokens": 50, "output_tokens": 0},
                "timings": {"prompt_ms": 12.5},
                "slot_path": "/private/runtime/slots",
            })
            return
        if self.path == "/system_one":
            self._send(200, {
                "answers": {"pick": {"type": "noul", "noul": 0.8}},
                "usage": {"input_tokens": 7, "output_tokens": 0},
                "model": "LiquidAI/d1-3B",
                "revision": "051bcc464b01b9f92942b364d9586b0ef5912432",
            })
            return
        if self.path == "/v1/chat/completions":
            self._send(200, {"id": "c", "object": "chat.completion", "model": body.get("model"),
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": "chat-ok"}, "finish_reason": "stop"}]})
            return
        self._send(404, {"error": {"message": "not found"}})

    def _send(self, status: int, payload: dict):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Elsewhere(Upstream):
    calls: list[tuple[str, dict, str | None]] = []


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class DecisionClientTests(unittest.TestCase):
    d1_2b_overrides: dict = {}

    def setUp(self):
        Upstream.calls = []
        Upstream.mode = "ok"
        Elsewhere.calls = []
        self.upstream, self.upstream_thread = _serve(Upstream)
        self.elsewhere, self.elsewhere_thread = _serve(Elsewhere)
        Upstream.redirect_to = f"http://127.0.0.1:{self.elsewhere.server_port}/v1/systemone"
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        secrets = self.root / "secrets"
        secrets.mkdir(mode=0o700)
        self.client_key_file = secrets / "castlem-decision-key"
        self.client_key_file.write_text(CLIENT_KEY + "\n")
        os.chmod(self.client_key_file, 0o600)
        upstream_key_file = secrets / "d1-2b-upstream-key"
        upstream_key_file.write_text(UPSTREAM_KEY + "\n")
        os.chmod(upstream_key_file, 0o600)
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        d1_2b = {
            "name": "d1-2b", "base_url": base, "kind": "openai", "static_only": True,
            "static_models": ["d1-2b"], "requires_auth": True, "auth_header": True,
            "api_key_command": f"cat {upstream_key_file}", "local_inference": True,
            "capability_profile": "typed_decisions",
            **self.d1_2b_overrides,
        }
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps({
            "state_path": str(self.root / "state" / "state.sqlite"),
            "receipt_dir": str(self.root / "state" / "receipts"),
            "proxy_api_key_env": "CITADEL_DECISION_TEST_PROXY_KEY",
            "observability_wave1_enabled": True,
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [
                d1_2b,
                {"name": "d1-3b", "base_url": base, "kind": "openai", "static_only": True,
                 "static_models": ["d1-3B"], "requires_auth": False, "capability_profile": "typed_decisions"},
                {"name": "chat", "base_url": f"{base}/v1", "kind": "openai", "static_only": True,
                 "static_models": ["chat-model"], "requires_auth": False},
            ],
            "policies": {"default": {}, "d1-2b": {"max_concurrent_requests": 1}, "d1-3b": {"max_concurrent_requests": 1}},
            "decision_clients": [{"name": "castlem", "api_key_file": str(self.client_key_file), "allowed_aliases": [D1_2B]}],
        }))
        self.env = mock.patch.dict("os.environ", {"CITADEL_DECISION_TEST_PROXY_KEY": PROXY_KEY})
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
        for server, thread in ((self.upstream, self.upstream_thread), (self.elsewhere, self.elsewhere_thread)):
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.store.close()
        self.env.stop()
        self.tempdir.cleanup()

    @staticmethod
    def _eventually(probe, timeout: float = 3.0):
        # Admission release and trace persistence run in the handler's
        # finally block, after the response bytes have been sent.
        deadline = time.monotonic() + timeout
        while True:
            value = probe()
            if value or time.monotonic() >= deadline:
                return value
            time.sleep(0.02)

    def _call(self, method: str, path: str, payload: dict | None = None, *, key: str | None = CLIENT_KEY, headers: dict | None = None):
        merged = {"Content-Type": "application/json", **(headers or {})}
        if key is not None:
            merged["Authorization"] = f"Bearer {key}"
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers=merged,
            method=method,
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            with exc:
                raw = exc.read().decode("utf-8")
                return exc.code, json.loads(raw) if raw.startswith("{") else {"raw": raw}

    @staticmethod
    def _decision(model: str = D1_2B, **question_extra) -> dict:
        return {
            "model": model,
            "state": {"message": f"{MARKER} wants to add a car named Ford Explorer"},
            "questions": {"pick": {
                "type": "choice",
                "instructions": "Which option fits?",
                "criteria": {ANSWER_LABEL: "first option", "other": "second option"},
                **question_extra,
            }},
        }

    def _upstream_decision_calls(self) -> list:
        return [call for call in Upstream.calls if call[0] in {"/v1/systemone", "/system_one"}]


class RestrictedClientTests(DecisionClientTests):
    def test_limited_key_typed_d1_2b_succeeds_with_public_envelope_only(self):
        body = self._decision()
        body["images"] = [f"data:image/png;base64,{PNG_B64}"]
        status, payload = self._call("POST", "/v1/decisions", body)
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"model", "revision", "answers", "usage"})
        self.assertEqual(payload["model"], D1_2B)
        self.assertEqual(payload["revision"], "e968f6575f0d4fad928312d7af15cad90fd365c0")
        self.assertEqual(payload["answers"]["pick"]["choice"], ANSWER_LABEL)
        self.assertNotIn("/private/", json.dumps(payload))
        path, upstream_body, auth = Upstream.calls[-1]
        self.assertEqual((path, auth), ("/v1/systemone", f"Bearer {UPSTREAM_KEY}"))
        self.assertNotIn("model", upstream_body)
        self.assertNotIn(CLIENT_KEY, json.dumps(Upstream.calls))

    def test_missing_wrong_and_x_api_key_credentials_are_unauthorized(self):
        for key, headers in ((None, None), ("wrong-key-0123456789abcdef0123456789", None), (None, {"x-api-key": CLIENT_KEY})):
            with self.subTest(key=bool(key), headers=bool(headers)):
                status, payload = self._call("POST", "/v1/decisions", self._decision(), key=key, headers=headers)
                self.assertEqual(status, 401)
                self.assertEqual(payload["error"], {"scope": "proxy", "type": "unauthorized"})
        self.assertEqual(Upstream.calls, [])

    def test_limited_key_other_models_are_forbidden_before_upstream(self):
        for model in (D1_3B, "d1-2b/d1-2b", "chat-model", "citadel/unknown"):
            with self.subTest(model=model):
                status, payload = self._call("POST", "/v1/decisions", self._decision(model=model))
                self.assertEqual(status, 403)
                self.assertEqual(payload["error"]["reason"], "model_not_allowed")
        self.assertEqual(Upstream.calls, [])

    def test_limited_key_other_paths_and_admin_are_forbidden(self):
        forged = {"X-Citadel-Caller": "root", "X-OpenClaw-Agent": "admin", "X-Citadel-Principal": "citadel-proxy"}
        cases = [
            ("GET", "/v1/models", None),
            ("GET", "/", None),
            ("GET", "/admin/status", None),
            ("GET", "/admin/traces", None),
            ("POST", "/admin/catalog/refresh", {}),
            ("POST", "/admin/canaries/run", {}),
            ("POST", "/v1/chat/completions", {"model": D1_2B, "messages": [{"role": "user", "content": "hi"}]}),
            ("POST", "/v1/chat/completions", {"model": "chat-model", "messages": [{"role": "user", "content": "hi"}]}),
            ("POST", "/v1/completions", {"model": "chat-model", "prompt": "hi"}),
            ("POST", "/v1/responses", {"model": "chat-model", "input": "hi"}),
            ("POST", "/v1/messages", {"model": "chat-model", "messages": []}),
            ("POST", "/v1/decisions/", self._decision()),
        ]
        for method, path, body in cases:
            for headers in (None, forged):
                with self.subTest(method=method, path=path, forged=bool(headers)):
                    status, payload = self._call(method, path, body, headers=headers)
                    self.assertEqual(status, 403)
                    self.assertEqual(payload["error"]["scope"], "decision_client")
                    self.assertEqual(payload["error"]["reason"], "path_not_allowed")
        self.assertEqual(Upstream.calls, [])

    def test_unsupported_gguf_features_and_private_media_are_rejected_before_upstream(self):
        cases = [
            (self._decision(multiple=True), "unsupported_field"),
            ({**self._decision(), "questions": {"x": {"type": "extraction", "instructions": "List items"}}}, "invalid_question_type"),
            ({**self._decision(), "questions": {"x": {"type": "estimates", "instructions": "How many?"}}}, "invalid_question_type"),
            ({**self._decision(), "questions": {"x": {"type": "boxes", "instructions": "Where?"}}}, "invalid_question_type"),
            ({**self._decision(), "files": ["data:video/mp4;base64,AAAA"]}, "unsupported_field"),
            ({**self._decision(), "stream": True}, "unsupported_field"),
            ({**self._decision(), "images": ["file:///Users/enterprise/.citadel/secrets/proxy-api-key"]}, "invalid_image"),
            ({**self._decision(), "images": ["/Users/enterprise/Pictures/receipt.png"]}, "invalid_image"),
            ({**self._decision(), "images": ["https://example.invalid/receipt.png"]}, "invalid_image"),
            ({**self._decision(), "images": ["data:image/png,not-base64"]}, "invalid_image"),
        ]
        for body, error_type in cases:
            with self.subTest(error_type=error_type, keys=sorted(body)):
                status, payload = self._call("POST", "/v1/decisions", body)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["type"], error_type)
        self.assertEqual(Upstream.calls, [])

    def test_upstream_redirect_is_refused_and_never_followed(self):
        Upstream.mode = "redirect"
        status, payload = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["type"], "upstream_redirect_refused")
        self.assertEqual(Elsewhere.calls, [])
        self.assertTrue(self._eventually(lambda: self.store.get_model("d1-2b/d1-2b")["active_requests"] == 0))

    def test_sequential_decisions_release_admission_with_observability_enabled(self):
        self.assertTrue(self.config.observability_wave1_enabled)
        for _ in range(3):
            status, _ = self._call("POST", "/v1/decisions", self._decision())
            self.assertEqual(status, 200)
            self.assertTrue(self._eventually(lambda: self.store.get_model("d1-2b/d1-2b")["active_requests"] == 0))
        rows = self.store.conn.execute("select count(*) as count from active_model_requests").fetchone()["count"]
        self.assertEqual(rows, 0)

    def test_malformed_upstream_response_fails_closed(self):
        Upstream.mode = "malformed"
        status, payload = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["type"], "typed_decision_response_malformed")

    def test_traces_and_state_hold_metadata_only(self):
        body = self._decision()
        body["images"] = [f"data:image/png;base64,{PNG_B64}"]
        status, _ = self._call("POST", "/v1/decisions", body)
        self.assertEqual(status, 200)
        trace = self._eventually(lambda: next(
            (t for t in self.store.recent_traces(20) if t.get("path") == "/v1/decisions"), None
        ))
        self.assertIsNotNone(trace)
        self.assertEqual(trace["decision_client"], "castlem")
        self.assertEqual(trace["payload_mode"], "metadata_only")
        self.assertEqual(trace["decision_question_count"], 1)
        self.assertEqual(trace["decision_question_types"], ["choice"])
        self.assertEqual(trace["decision_image_count"], 1)
        self.assertGreater(trace["request_bytes"], 0)
        self.assertGreater(trace["response_bytes"], 0)
        self.assertNotIn("prompt_hash", trace)
        self.assertNotIn("response_hash", trace)
        stored = b"".join(
            path.read_bytes() for path in (self.root / "state").rglob("*") if path.is_file()
        )
        for needle in (MARKER, ANSWER_LABEL, PNG_B64[:24], "Ford Explorer", CLIENT_KEY, UPSTREAM_KEY):
            with self.subTest(needle=needle[:12]):
                self.assertNotIn(needle.encode(), stored)


class GlobalProxyUnchangedTests(DecisionClientTests):
    def test_global_key_keeps_legacy_d1_3b_contract_models_and_chat(self):
        status, payload = self._call("POST", "/v1/decisions", self._decision(model=D1_3B), key=PROXY_KEY)
        self.assertEqual(status, 200)
        self.assertEqual(payload["model"], D1_3B)
        self.assertEqual(payload["revision"], "051bcc464b01b9f92942b364d9586b0ef5912432")
        self.assertEqual(Upstream.calls[-1][0], "/system_one")
        status, payload = self._call("POST", "/v1/decisions", self._decision(), key=PROXY_KEY)
        self.assertEqual(status, 200)
        status, payload = self._call("GET", "/v1/models", key=PROXY_KEY)
        self.assertEqual(status, 200)
        ids = {model["id"] for model in payload["data"]}
        self.assertTrue({D1_2B, D1_3B, "chat/chat-model"} <= ids)
        self.assertFalse({"d1-2b/d1-2b", "d1-3b/d1-3B"} & ids)
        status, payload = self._call("POST", "/v1/chat/completions", {
            "model": "chat-model", "messages": [{"role": "user", "content": "hi"}],
        }, key=PROXY_KEY)
        self.assertEqual(status, 200)
        self.assertEqual(payload["choices"][0]["message"]["content"], "chat-ok")
        status, payload = self._call("POST", "/v1/chat/completions", {
            "model": D1_2B, "messages": [{"role": "user", "content": "hi"}],
        }, key=PROXY_KEY)
        self.assertEqual((status, payload["error"]["type"]), (400, "decision_only_model"))

    def test_client_key_file_with_loose_mode_or_symlink_never_matches(self):
        os.chmod(self.client_key_file, 0o644)
        status, _ = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 401)
        os.chmod(self.client_key_file, 0o600)
        status, _ = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 200)
        real = self.client_key_file.with_name("real-key")
        self.client_key_file.rename(real)
        self.client_key_file.symlink_to(real)
        status, _ = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 401)


class NonLocalBackendTests(DecisionClientTests):
    d1_2b_overrides = {"local_inference": False}

    def test_local_only_alias_refuses_non_local_inference_backend(self):
        status, payload = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["type"], "model_not_routeable")
        self.assertEqual(Upstream.calls, [])


class NonLoopbackBackendTests(DecisionClientTests):
    d1_2b_overrides = {"base_url": "http://192.0.2.10:18650"}

    def test_local_only_alias_refuses_non_loopback_backend(self):
        status, payload = self._call("POST", "/v1/decisions", self._decision())
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["type"], "model_not_routeable")


class DecisionClientConfigTests(unittest.TestCase):
    def test_parse_rejects_unknown_alias_relative_path_extra_keys_and_duplicates(self):
        good = {"name": "castlem", "api_key_file": "/tmp/x", "allowed_aliases": [D1_2B]}
        for raw in (
            [{**good, "allowed_aliases": ["citadel/fast"]}],
            [{**good, "allowed_aliases": []}],
            [{**good, "api_key_file": "relative/key"}],
            [{**good, "api_key": "inline-secret"}],
            [{**good, "name": "Castlem Admin"}],
            [good, {**good, "name": "other"}],
            {"castlem": good},
        ):
            with self.subTest(raw=json.dumps(raw)[:60]):
                with self.assertRaises(ValueError):
                    parse_decision_clients(raw)
        self.assertEqual(parse_decision_clients(None), ())
        self.assertEqual(parse_decision_clients([good])[0].allowed_aliases, frozenset({D1_2B}))


if __name__ == "__main__":
    unittest.main()
