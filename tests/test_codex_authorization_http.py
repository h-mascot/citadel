from __future__ import annotations

import json
import http.client
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from lmo.config import load_config
from lmo.catalog import ModelRecord
from lmo.failover_policy import PrincipalContext
from lmo.server import create_server
from lmo.state import StateStore


CODEX_ROUTE = "openai-codex/gpt-5.6-luna"
CODEX_ALIAS = "citadel/luna"


def _codex_aliases():
    return {CODEX_ALIAS: {"target": CODEX_ROUTE, "expose": True}}


class Adapter:
    def chat_completions(self, request, *, stream=False):
        if stream:
            return iter(({
                "id": "ok",
                "object": "chat.completion.chunk",
                "model": request["model"],
                "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
            },))
        return {"id": "ok", "object": "chat.completion", "model": request["model"], "choices": []}


class Runtime:
    def __init__(self, adapter=None):
        route = CODEX_ROUTE
        self.route_adapters = {route: adapter or Adapter()}
        self.route_authorization_groups = {route: "henry-authorized"}
        self.catalog_records = ({
            "id": route, "provider": "openai-codex", "endpoint": "",
            "route_model": "gpt-5.6-luna", "configured": True,
            "routeable": True, "healthy": True, "loaded": True,
            "state": "ready", "benchmark_eligible": False,
            "expose_to_openclaw": False, "error": None,
            "context_window": None, "max_output_tokens": None,
            "context_source": None, "max_output_source": None,
            "checked_at": 1.0, "failure_domain": "openai-codex-service",
        },)
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class BlockingStream:
    def __init__(self):
        self.release = threading.Event()
        self.first_yielded = threading.Event()
        self.completed = threading.Event()
        self.closed = threading.Event()
        self.close_calls = 0
        self._index = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self._index == 0:
            self._index = 1
            self.first_yielded.set()
            return {
                "id": "first",
                "object": "chat.completion.chunk",
                "model": "gpt-5.6-luna",
                "choices": [{"index": 0, "delta": {"content": "first"}, "finish_reason": None}],
            }
        if self._index == 1:
            if not self.release.wait(5):
                raise RuntimeError("stream test release timed out")
            self._index = 2
            self.completed.set()
            return {
                "id": "last",
                "object": "chat.completion.chunk",
                "model": "gpt-5.6-luna",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        raise StopIteration

    def close(self):
        self.close_calls += 1
        self.closed.set()


class StreamingAdapter(Adapter):
    def __init__(self, stream):
        self.stream = stream

    def chat_completions(self, request, *, stream=False):
        if stream:
            return self.stream
        return super().chat_completions(request, stream=False)


class Resolver:
    def __init__(self, principal):
        self.principal = principal

    def resolve(self, _request):
        return self.principal


class CodexAuthorizationHTTPTests(unittest.TestCase):
    def test_codex_stream_relays_first_chunk_incrementally_and_closes_upstream(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "state_path": str(root / "state.sqlite"),
                "ram_gate": {"min_free_gb": 0},
                "endpoints": [],
                "aliases": _codex_aliases(),
                "policies": {"default": {}},
            }))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            stream = BlockingStream()
            runtime = Runtime(StreamingAdapter(stream))
            server = create_server(
                "127.0.0.1",
                0,
                config,
                store,
                codex_runtime=runtime,
                principal_resolver=Resolver(PrincipalContext("henry", frozenset({"henry-authorized"}))),
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            try:
                connection.request(
                    "POST",
                    "/v1/chat/completions",
                    body=json.dumps({
                        "model": CODEX_ALIAS,
                        "messages": [],
                        "stream": True,
                    }),
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIsNone(response.getheader("Content-Length"))
                first_line = response.fp.readline()
                self.assertIn(b'"content": "first"', first_line)
                self.assertEqual(response.fp.readline(), b"\n")
                self.assertTrue(stream.first_yielded.is_set())
                self.assertFalse(stream.completed.is_set())

                stream.release.set()
                remaining = response.read()
                self.assertIn(b'"finish_reason": "stop"', remaining)
                self.assertIn(b"data: [DONE]\n\n", remaining)
                self.assertTrue(stream.completed.is_set())
                self.assertTrue(stream.closed.wait(2))
                self.assertEqual(stream.close_calls, 1)
            finally:
                stream.release.set()
                connection.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()

    def _request(self, principal, model=CODEX_ALIAS, path="/v1/chat/completions"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"state_path": str(root / "state.sqlite"), "ram_gate": {"min_free_gb": 0}, "endpoints": [], "aliases": _codex_aliases(), "policies": {"default": {}}}))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            runtime = Runtime()
            server = create_server("127.0.0.1", 0, config, store, codex_runtime=runtime, principal_resolver=Resolver(principal))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}{path}",
                    data=json.dumps({"model": model, "messages": []}).encode(),
                    headers={"Content-Type": "application/json", "X-Citadel-Caller": "spoofed"},
                )
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        return response.status, json.loads(response.read())
                except urllib.error.HTTPError as error:
                    try:
                        return error.code, json.loads(error.read())
                    finally:
                        error.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()

    def _production_request(self, groups, headers):
        """Exercise the built-in resolver and the real proxy auth gate."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "state_path": str(root / "state.sqlite"),
                "ram_gate": {"min_free_gb": 0},
                "proxy_api_key_env": "CITADEL_TEST_PROXY",
                "codex_authorization_groups": groups,
                "endpoints": [],
                "aliases": _codex_aliases(),
                "policies": {"default": {}},
            }))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            runtime = Runtime()
            with mock.patch.dict(os.environ, {"CITADEL_TEST_PROXY": "secret"}, clear=False):
                server = create_server("127.0.0.1", 0, config, store, codex_runtime=runtime)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    request_headers = {
                        "Content-Type": "application/json",
                        **headers,
                    }
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                        data=json.dumps({"model": CODEX_ALIAS, "messages": []}).encode(),
                        headers=request_headers,
                    )
                    try:
                        with urllib.request.urlopen(request, timeout=5) as response:
                            return response.status, json.loads(response.read())
                    except urllib.error.HTTPError as error:
                        try:
                            return error.code, json.loads(error.read())
                        finally:
                            error.close()
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)
                    store.close()

    def test_production_resolver_requires_proxy_authentication(self):
        status, payload = self._production_request(
            ["henry-authorized"],
            {"X-Citadel-Caller": "henry-authorized"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["type"], "unauthorized")

    def test_production_resolver_ignores_spoofed_group_with_valid_proxy_auth(self):
        status, payload = self._production_request(
            [],
            {
                "Authorization": "Bearer secret",
                "X-Citadel-Caller": "henry-authorized",
            },
        )
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["type"], "codex_authorization_denied")

    def test_production_resolver_grants_only_configured_groups(self):
        status, payload = self._production_request(
            ["henry-authorized"],
            {
                "Authorization": "Bearer secret",
                "X-Citadel-Caller": "untrusted-header",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["id"], "ok")

    def test_spoofed_header_without_trusted_principal_is_denied(self):
        status, payload = self._request(None)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["type"], "codex_authorization_denied")

    def test_trusted_authorized_principal_reaches_route(self):
        status, payload = self._request(PrincipalContext("henry", frozenset({"henry-authorized"})))
        self.assertEqual(status, 200)
        self.assertEqual(payload["id"], "ok")

    def test_direct_canonical_codex_route_is_not_publicly_callable(self):
        for path in ("/v1/chat/completions", "/v1/responses"):
            with self.subTest(path=path):
                status, payload = self._request(
                    PrincipalContext("henry", frozenset({"henry-authorized"})),
                    model=CODEX_ROUTE,
                    path=path,
                )

                self.assertEqual(status, 404)
                self.assertEqual(payload["error"]["type"], "model_not_routeable")

    def test_direct_codex_adapter_without_route_metadata_is_denied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"state_path": str(root / "state.sqlite"), "ram_gate": {"min_free_gb": 0}, "endpoints": [], "aliases": _codex_aliases(), "policies": {"default": {}}}))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            runtime = Runtime()
            server = create_server(
                "127.0.0.1",
                0,
                config,
                store,
                codex_adapters=runtime.route_adapters,
                principal_resolver=Resolver(PrincipalContext("henry", frozenset({"henry-authorized"}))),
            )
            # Direct adapter injection has no runtime catalog to contribute;
            # install the already-sanitized record as a test fixture.
            store.save_catalog([ModelRecord(**runtime.catalog_records[0])])
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    data=json.dumps({"model": CODEX_ALIAS, "messages": []}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        status, payload = response.status, json.loads(response.read())
                except urllib.error.HTTPError as error:
                    try:
                        status, payload = error.code, json.loads(error.read())
                    finally:
                        error.close()
                self.assertEqual(status, 403)
                self.assertEqual(payload["error"]["type"], "codex_authorization_metadata_missing")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()

    def test_successful_stream_is_recorded_as_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"state_path": str(root / "state.sqlite"), "ram_gate": {"min_free_gb": 0}, "endpoints": [], "aliases": _codex_aliases(), "policies": {"default": {}}}))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            runtime = Runtime()
            server = create_server(
                "127.0.0.1", 0, config, store,
                codex_runtime=runtime,
                principal_resolver=Resolver(PrincipalContext("henry", frozenset({"henry-authorized"}))),
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            route = CODEX_ROUTE
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    data=json.dumps({"model": CODEX_ALIAS, "messages": [], "stream": True}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"data:", response.read())
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    record = store.get_model(route)
                    if record and record.get("active_requests") == 0:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(record)
                self.assertEqual(record["active_requests"], 0)
                self.assertIsNone(record.get("error"))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                store.close()


if __name__ == "__main__":
    unittest.main()
