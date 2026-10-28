"""End-to-end credential-pool rotation through the Citadel proxy.

A fake Responses-API upstream answers per bearer token: account ``a`` is out
of balance (402), account ``b`` is rate limited (429), account ``c`` works.
The proxy must rotate accounts inside one client request, without the client
seeing an error, and record the rotation in the trace.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from lmo.config import load_config
from lmo.server import create_server
from lmo.state import StateStore


class FakePooledUpstream(BaseHTTPRequestHandler):
    # token -> (status, body) ; None means success
    behaviour: dict[str, tuple[int, dict] | None] = {}
    seen: list[dict] = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        auth = self.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        type(self).seen.append({"token": token, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        forced = type(self).behaviour.get(token)
        if forced is not None:
            status, payload = forced
            self._send(status, payload, headers={"retry-after": "3"} if status == 429 else None)
            return
        if self.path.endswith("/responses"):
            self._send(
                200,
                {
                    "id": "resp_1",
                    "object": "response",
                    "model": body.get("model", ""),
                    "status": "completed",
                    "output": [{"type": "message", "id": "m", "role": "assistant", "content": [{"type": "output_text", "text": f"ok:{token}"}]}],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            )
            return
        self._send(
            200,
            {
                "id": "chat_1",
                "object": "chat.completion",
                "model": body.get("model", ""),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": f"ok:{token}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    def _send(self, status: int, obj: dict, headers: dict[str, str] | None = None):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class CredentialPoolHttpCase(unittest.TestCase):
    def setUp(self):
        FakePooledUpstream.behaviour = {
            "tok-a": (402, {"error": "Grok Build usage balance exhausted"}),
            "tok-b": (429, {"error": {"message": "rate limited"}}),
        }
        FakePooledUpstream.seen = []
        for account in ("a", "b", "c"):
            os.environ[f"POOL_HTTP_{account.upper()}"] = f"tok-{account}"
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakePooledUpstream)
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.fake.server_port}"
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown()
        self.fake.server_close()
        self.tmp.cleanup()
        for account in ("a", "b", "c"):
            os.environ.pop(f"POOL_HTTP_{account.upper()}", None)

    def _server(self, kind: str = "openai-responses", compat: dict | None = None):
        cfg_path = Path(self.tmp.name) / "config.json"
        config = {
            "state_path": str(Path(self.tmp.name) / "state.sqlite"),
            "ram_gate": {"min_free_gb": 0},
            "credential_pools": {
                "subs": {
                    "rate_limit_cooldown_seconds": 300,
                    "accounts": {
                        "a": {"priority": 100, "source": {"kind": "env", "env": "POOL_HTTP_A"}},
                        "b": {"priority": 200, "source": {"kind": "env", "env": "POOL_HTTP_B"}},
                        "c": {"priority": 300, "source": {"kind": "env", "env": "POOL_HTTP_C"}},
                    },
                }
            },
            "endpoints": [
                {
                    "name": "grok",
                    "base_url": self.base,
                    "kind": kind,
                    "enabled": True,
                    "static_only": True,
                    "static_models": ["grok-test"],
                    "auth_header": True,
                    "credential_pool": "subs",
                    "headers": {"x-grok-model-override": "{model}", "x-client": "citadel"},
                    "compat": compat or {},
                }
            ],
            "aliases": {"citadel/grok": {"target": "grok/grok-test"}},
            "policies": {"default": {"expose_to_openclaw": True}},
        }
        cfg_path.write_text(json.dumps(config))
        cfg = load_config(cfg_path)
        store = StateStore(cfg.state_path)
        srv = create_server("127.0.0.1", 0, cfg, store)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, store

    def _post(self, root: str, path: str, payload: dict):
        req = urllib.request.Request(root + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode()), dict(r.headers)

    def _latest_trace(self, store: StateStore) -> dict:
        # The trace is persisted after the response is written; poll briefly.
        deadline = time.time() + 5.0
        while True:
            traces = store.recent_traces(1)
            if traces and traces[0].get("credential_pool") is not None:
                return traces[0]
            if time.time() > deadline:
                return traces[0] if traces else {}
            time.sleep(0.05)

    def test_chat_completion_rotates_to_healthy_account(self):
        srv, store = self._server(compat={"system_as_instructions": True})
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            status, out, _ = self._post(
                root,
                "/v1/chat/completions",
                {"model": "citadel/grok", "messages": [{"role": "system", "content": "Be terse."}, {"role": "user", "content": "hi"}]},
            )
            self.assertEqual(status, 200)
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tok-c")
            tokens = [s["token"] for s in FakePooledUpstream.seen]
            self.assertEqual(tokens, ["tok-a", "tok-b", "tok-c"])
            last = FakePooledUpstream.seen[-1]
            # Header templating + static headers survive rotation.
            self.assertEqual(last["headers"]["x-grok-model-override"], "grok-test")
            self.assertEqual(last["headers"]["x-client"], "citadel")
            # system_as_instructions lifted the system message out of input.
            self.assertEqual(last["body"]["instructions"], "Be terse.")
            self.assertTrue(all(item.get("role") != "system" for item in last["body"]["input"]))
            trace = self._latest_trace(store)
            self.assertEqual(trace.get("credential_pool"), "subs")
            self.assertEqual(trace.get("credential_account"), "c")
            self.assertEqual(trace.get("credential_pool_attempts"), 3)
            self.assertEqual(trace.get("credential_pool_rotations"), ["a:quota_exhausted", "b:rate_limited"])

            # Exhausted accounts stay on cooldown: the next request goes
            # straight to `c` without re-trying a/b.
            FakePooledUpstream.seen = []
            status, out, _ = self._post(root, "/v1/chat/completions", {"model": "citadel/grok", "messages": [{"role": "user", "content": "again"}]})
            self.assertEqual(status, 200)
            self.assertEqual([s["token"] for s in FakePooledUpstream.seen], ["tok-c"])
            snapshot = srv.credential_pools.snapshot()["subs"]
            by_id = {a["account_id"]: a for a in snapshot["accounts"]}
            self.assertEqual(by_id["a"]["status"], "quota_exhausted")
            self.assertEqual(by_id["b"]["status"], "rate_limited")
            self.assertEqual(by_id["c"]["status"], "healthy")
            self.assertEqual(by_id["c"]["successes"], 2)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_responses_passthrough_rotates(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            status, out, _ = self._post(root, "/v1/responses", {"model": "citadel/grok", "input": [{"role": "user", "content": "hi"}]})
            self.assertEqual(status, 200)
            self.assertEqual(out["output"][0]["content"][0]["text"], "ok:tok-c")
            self.assertEqual([s["token"] for s in FakePooledUpstream.seen], ["tok-a", "tok-b", "tok-c"])
            self.assertEqual(FakePooledUpstream.seen[-1]["headers"]["x-grok-model-override"], "grok-test")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_all_accounts_exhausted_returns_pool_error(self):
        FakePooledUpstream.behaviour["tok-c"] = (402, {"error": "Grok Build usage balance exhausted"})
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/chat/completions", {"model": "citadel/grok", "messages": [{"role": "user", "content": "hi"}]})
            # Final upstream error is surfaced through the normal classifier.
            self.assertEqual(ctx.exception.code, 402)
            self.assertEqual([s["token"] for s in FakePooledUpstream.seen], ["tok-a", "tok-b", "tok-c"])
            # With every account cooling down, the next request is refused
            # before any upstream call with a pool-specific classification.
            FakePooledUpstream.seen = []
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/chat/completions", {"model": "citadel/grok", "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(ctx.exception.code, 429)
            body = json.loads(ctx.exception.read().decode())
            self.assertEqual(body["error"]["type"], "credential_pool_exhausted")
            self.assertEqual(FakePooledUpstream.seen, [])
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_non_account_errors_do_not_rotate(self):
        FakePooledUpstream.behaviour = {"tok-a": (500, {"error": "boom"})}
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._post(root, "/v1/chat/completions", {"model": "citadel/grok", "messages": [{"role": "user", "content": "hi"}]})
            self.assertGreaterEqual(ctx.exception.code, 500)
            self.assertEqual([s["token"] for s in FakePooledUpstream.seen], ["tok-a"])
            by_id = {a["account_id"]: a for a in srv.credential_pools.snapshot()["subs"]["accounts"]}
            self.assertEqual(by_id["a"]["status"], "healthy")
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_admin_status_exposes_pool_snapshot(self):
        srv, store = self._server()
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root + "/admin/credential-pools", timeout=10) as r:
                payload = json.loads(r.read().decode())
            self.assertIn("subs", payload["pools"])
            self.assertNotIn("tok-a", json.dumps(payload))
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()


if __name__ == "__main__":
    unittest.main()
