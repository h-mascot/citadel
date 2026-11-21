from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import lmo.server as server_module
from lmo.config import load_config
from lmo.decision_api import D1_2B_PROFILE, decision_profile_for_alias
from lmo.server import DECISION_ERROR_BODY_MAX_BYTES, DECISION_RESPONSE_MAX_BYTES, create_server
from lmo.state import StateStore


BOUND_SECONDS = 0.5
DRIP_SECONDS = 3.0
UPSTREAM_KEY = "upstream-test-key"
CLIENT_KEY = "castlem-decision-client-test-key-0123456789"
STATE_MARKER = "STATE-MARKER-3f1a"
ERROR_MARKER = "UPSTREAM-ERROR-TEXT-77c2"
GOOD = json.dumps({
    "model": "/private/runtime/models/d1-2B-Q8_0.gguf",
    "answers": {"intent": {"type": "choice", "choice": "create",
                           "probabilities": {"create": 0.9, "update": 0.05, "query": 0.05}, "confidence": 0.9}},
    "usage": {"input_tokens": 41, "output_tokens": 0},
}).encode()


def _sized_good(size: int) -> bytes:
    prefix = GOOD[:-1] + b', "pad": "'
    return prefix + b"p" * (size - len(prefix) - 2) + b'"}'


def _head(status: str, length: int | None) -> bytes:
    lines = [f"HTTP/1.1 {status}", "Content-Type: application/json", "Connection: close"]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


class ScriptedUpstream:
    """Raw loopback HTTP/1.1 upstream that can drip or overrun its reply."""

    def __init__(self) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.mode = "ok"
        self.size = len(GOOD)
        self.calls = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self.sock.close()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, body = data.split(b"\r\n\r\n", 1)
            length = next((int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                           if line.lower().startswith(b"content-length:")), 0)
            while len(body) < length:
                body += conn.recv(65536)
            self.calls += 1
            try:
                self._reply(conn)
            except OSError:
                pass

    def _drip(self, conn: socket.socket, data: bytes) -> None:
        until = time.monotonic() + DRIP_SECONDS
        sent = 0
        while sent < len(data) and time.monotonic() < until:
            conn.sendall(data[sent:sent + 1])
            sent += 1
            time.sleep(0.1)
        conn.sendall(data[sent:])

    def _reply(self, conn: socket.socket) -> None:
        mode = self.mode
        if mode == "ok":
            conn.sendall(_head("200 OK", len(GOOD)) + GOOD)
        elif mode == "header_drip":
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            self._drip(conn, b"X-Drip: " + b"d" * 100 + b"\r\n")
            conn.sendall(_head("200 OK", len(GOOD)).split(b"\r\n", 1)[1] + GOOD)
        elif mode == "body_drip":
            conn.sendall(_head("200 OK", len(GOOD)))
            self._drip(conn, GOOD)
        elif mode == "error_body_drip":
            err = json.dumps({"error": {"message": ERROR_MARKER}}).encode()
            conn.sendall(_head("503 Service Unavailable", len(err)))
            self._drip(conn, err)
        elif mode in {"sized_declared", "sized_undeclared"}:
            raw = _sized_good(self.size)
            conn.sendall(_head("200 OK", len(raw) if mode == "sized_declared" else None) + raw)
        elif mode == "large_error":
            err = json.dumps({"error": {"message": ERROR_MARKER, "pad": "e" * (4 * DECISION_ERROR_BODY_MAX_BYTES)}}).encode()
            conn.sendall(_head("500 Internal Server Error", len(err)) + err)


class D1ResponseBoundTests(unittest.TestCase):
    def setUp(self):
        self.upstream = ScriptedUpstream()
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        for name, value in (("d1-2b-key", UPSTREAM_KEY), ("client-key", CLIENT_KEY)):
            (root / name).write_text(value + "\n")
            os.chmod(root / name, 0o600)
        config_path = root / "config.json"
        config_path.write_text(json.dumps({
            "state_path": str(root / "state.sqlite"),
            "receipt_dir": str(root / "receipts"),
            "proxy_api_key_env": "CITADEL_D1_TEST_KEY",
            "observability_wave1_enabled": True,
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{
                "name": "d1-2b",
                "base_url": f"http://127.0.0.1:{self.upstream.port}",
                "kind": "openai",
                "static_only": True,
                "static_models": ["d1-2b"],
                "requires_auth": True,
                "auth_header": True,
                "api_key_command": f"cat {root / 'd1-2b-key'}",
                "local_inference": True,
                "capability_profile": "typed_decisions",
            }],
            "policies": {"default": {}, "d1-2b": {"max_concurrent_requests": 1}},
            "decision_clients": [{"name": "castlem", "api_key_file": str(root / "client-key"),
                                  "allowed_aliases": ["citadel/d1-2b"]}],
        }))
        short = dataclasses.replace(D1_2B_PROFILE, upstream_timeout_seconds=BOUND_SECONDS)
        self.profile = mock.patch.object(
            server_module,
            "decision_profile_for_alias",
            lambda alias: short if alias == short.alias else decision_profile_for_alias(alias),
        )
        self.profile.start()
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
        self.upstream.close()
        self.env.stop()
        self.profile.stop()
        self.tempdir.cleanup()

    def _decide(self, key: str = CLIENT_KEY) -> tuple[int, bytes, float]:
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/decisions",
            data=json.dumps({
                "model": "citadel/d1-2b",
                "state": {"message": STATE_MARKER},
                "questions": {"intent": {"type": "choice", "instructions": "What does the user want?",
                                         "criteria": {"create": "Add", "update": "Change", "query": "Ask"}}},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        started = time.monotonic()
        try:
            with urlopen(request, timeout=10) as response:
                self.trace_id = response.headers.get("X-Citadel-Trace-Id")
                return response.status, response.read(), time.monotonic() - started
        except HTTPError as exc:
            with exc:
                self.trace_id = exc.headers.get("X-Citadel-Trace-Id")
                return exc.code, exc.read(), time.monotonic() - started

    def _assert_slot_released_and_next_call_succeeds(self):
        self.assertEqual(self.store.get_model("d1-2b/d1-2b")["active_requests"], 0)
        self.upstream.mode = "ok"
        status, raw, _ = self._decide()
        self.assertEqual(status, 200)
        self.assertEqual(sorted(json.loads(raw)), ["answers", "model", "revision", "usage"])

    def _last_decision_trace(self) -> dict:
        # The trace is saved after the response has been written.
        deadline = time.monotonic() + 3
        trace = self.store.get_trace(self.trace_id)
        while trace is None and time.monotonic() < deadline:
            time.sleep(0.02)
            trace = self.store.get_trace(self.trace_id)
        self.assertIsNotNone(trace)
        self.assertEqual(trace["payload_mode"], "metadata_only")
        self.assertNotIn("prompt_hash", trace)
        self.assertNotIn(STATE_MARKER, json.dumps(trace))
        self.assertNotIn(ERROR_MARKER, json.dumps(trace))
        return trace

    def test_dripped_status_headers_and_bodies_share_one_deadline(self):
        for mode in ("header_drip", "body_drip", "error_body_drip"):
            with self.subTest(mode=mode):
                self.upstream.mode = mode
                status, raw, elapsed = self._decide()
                self.assertEqual(status, 504)
                self.assertEqual(json.loads(raw)["error"]["type"], "upstream_timeout")
                self.assertLess(elapsed, BOUND_SECONDS + 0.5)
                self.assertNotIn(ERROR_MARKER.encode(), raw)
                self.assertEqual(self._last_decision_trace()["error_type"], "upstream_timeout")
                self._assert_slot_released_and_next_call_succeeds()

    def test_success_body_is_capped_with_or_without_content_length(self):
        for mode in ("sized_declared", "sized_undeclared"):
            with self.subTest(mode=mode, size="limit"):
                self.upstream.mode, self.upstream.size = mode, DECISION_RESPONSE_MAX_BYTES
                status, raw, _ = self._decide()
                self.assertEqual(status, 200)
                self.assertNotIn(b"ppp", raw)
                self.assertEqual(self._last_decision_trace()["response_bytes"], DECISION_RESPONSE_MAX_BYTES)
            with self.subTest(mode=mode, size="limit+1"):
                self.upstream.mode, self.upstream.size = mode, DECISION_RESPONSE_MAX_BYTES + 1
                status, raw, _ = self._decide()
                self.assertEqual(status, 502)
                self.assertEqual(json.loads(raw)["error"]["type"], "typed_decision_response_too_large")
                self.assertNotIn(b"ppp", raw)
                self.assertEqual(self._last_decision_trace()["error_type"], "typed_decision_response_too_large")
                self._assert_slot_released_and_next_call_succeeds()

    def test_error_body_is_read_only_to_its_cap_and_keeps_its_classification(self):
        self.upstream.mode = "large_error"
        status, raw, _ = self._decide()
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(raw)["error"]["type"], "upstream_5xx")
        self.assertNotIn(ERROR_MARKER.encode(), raw)
        self.assertEqual(self._last_decision_trace()["response_bytes"], DECISION_ERROR_BODY_MAX_BYTES)
        self._assert_slot_released_and_next_call_succeeds()

    def test_restricted_key_scope_is_unchanged(self):
        status, _, _ = self._decide(key="not-a-configured-key-0123456789abcdef")
        self.assertEqual(status, 401)
        request = Request(f"http://127.0.0.1:{self.server.server_port}/v1/models",
                          headers={"Authorization": f"Bearer {CLIENT_KEY}"}, method="GET")
        with self.assertRaises(HTTPError) as caught:
            urlopen(request, timeout=5)
        with caught.exception as exc:
            self.assertEqual(exc.code, 403)
            self.assertEqual(json.loads(exc.read())["error"]["reason"], "path_not_allowed")
        self.assertEqual(self.upstream.calls, 0)


if __name__ == "__main__":
    unittest.main()
