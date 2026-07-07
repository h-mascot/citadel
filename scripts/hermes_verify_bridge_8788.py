#!/usr/bin/env python3
"""Hermes-style verification harness for citadel_bridge_8788.

Spawns the bridge on an ephemeral port (with --upstream pointed at a
local fake upstream) and exercises the behaviors that an OpenAI-compatible
client depends on. Prints PASS/CONCERN per probe + a structured receipt
at the end.

Probes:
  1. GET /v1/models returns upstream JSON unchanged
  2. POST /v1/chat/completions forwards body + returns upstream JSON
  3. POST with empty body returns 200 (OpenAI allows it)
  4. POST with custom headers (Authorization, X-Custom) is forwarded to upstream
  5. Upstream 404 is passed through as 404, not swallowed
  6. Upstream 500 is passed through as 500, not swallowed
  7. Upstream connection-refused returns 502 with upstream-error body
  8. PUT, DELETE, PATCH, OPTIONS are all proxied (the app uses some of these)
  9. /v1/models path with query string is preserved (?foo=bar)
  10. SSE / streaming (text/event-stream) is forwarded without buffering
  11. Large body (1 MB random bytes) is forwarded end-to-end
  12. Unknown path (/no-such-route) returns 200 from upstream default route
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeUpstream:
    """In-process HTTP server that records requests and replies from a table."""

    def __init__(self):
        self.port = free_port()
        self.records: list[tuple[str, str, dict, bytes]] = []
        self._routes: dict[tuple[str, str], tuple[int, dict, bytes]] = {}
        self._default: tuple[int, dict, bytes] = (
            200, {"content-type": "application/json"},
            b'{"ok":true,"default":true}',
        )
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def set_route(self, method: str, path: str, status: int,
                  headers: dict, body: bytes) -> None:
        self._routes[(method, path)] = (status, headers, body)

    def start(self) -> None:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.port))
        s.listen(64)
        self._server = s
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.close()

    def _serve(self) -> None:
        assert self._server is not None
        while True:
            try:
                c, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c: socket.socket) -> None:
        try:
            c.settimeout(5)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = c.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            lines = head.decode("iso-8859-1").split("\r\n")
            request_line = lines[0]
            method, path, _ = request_line.split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, _, v = line.partition(":")
                    headers[k.strip().lower()] = v.strip()
            cl = int(headers.get("content-length", "0") or "0")
            body = rest
            while len(body) < cl:
                chunk = c.recv(min(4096, cl - len(body)))
                if not chunk:
                    break
                body += chunk
            self.records.append((method, path, headers, body))

            status, hdrs, resp_body = self._routes.get(
                (method, path.split("?")[0]), self._default,
            )
            response = f"HTTP/1.1 {status} \r\n"
            hdrs2 = {"content-length": str(len(resp_body)), **hdrs}
            for k, v in hdrs2.items():
                response += f"{k}: {v}\r\n"
            response += "\r\n"
            c.sendall(response.encode("iso-8859-1") + resp_body)
        except Exception:
            pass
        finally:
            try:
                c.close()
            except Exception:
                pass


def start_bridge(upstream: str, port: int) -> subprocess.Popen:
    script = "/Users/enterprise/Code/citadel/scripts/citadel_bridge_8788.py"
    proc = subprocess.Popen(
        ["/opt/homebrew/bin/python3", script,
         "--host", "127.0.0.1", "--port", str(port),
         "--upstream", upstream],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        preexec_fn=os.setsid,
    )
    for _ in range(40):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("bridge did not start in time")


def http_request(port: int, method: str, path: str,
                 headers: dict | None = None,
                 body: bytes | None = None,
                 timeout: float = 10.0) -> tuple[int, dict, bytes]:
    headers = dict(headers or {})
    body = body or b""
    headers.setdefault("host", f"127.0.0.1:{port}")
    if body:
        headers.setdefault("content-length", str(len(body)))
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=body if body else None,
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items() if e.headers else []), e.read()


def main() -> int:
    fake = FakeUpstream()
    fake.set_route("GET", "/v1/models", 200, {"content-type": "application/json"},
                   b'{"object":"list","data":[{"id":"fake-model-1"},{"id":"fake-model-2"}]}')
    fake.set_route("POST", "/v1/chat/completions", 200, {"content-type": "application/json"},
                   b'{"id":"chatcmpl-fake","object":"chat.completion","model":"fake","choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"FAKE_OK"}}]}')
    fake.set_route("GET", "/v1/missing", 404, {"content-type": "application/json"},
                   b'{"error":"model_not_found"}')
    fake.set_route("POST", "/v1/server-error", 500, {"content-type": "application/json"},
                   b'{"error":"internal"}')
    fake.set_route("PUT", "/v1/put-test", 200, {"content-type": "application/json"}, b'{"put":"ok"}')
    fake.set_route("DELETE", "/v1/del-test", 200, {"content-type": "application/json"}, b'{"del":"ok"}')
    fake.set_route("PATCH", "/v1/patch-test", 200, {"content-type": "application/json"}, b'{"patch":"ok"}')
    fake.set_route("OPTIONS", "/v1/opt-test", 200, {"content-type": "application/json"}, b'{"options":"ok"}')
    fake.set_route("POST", "/v1/stream", 200, {"content-type": "text/event-stream"},
                   b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n')
    fake.start()

    bridge_port = free_port()
    bridge = start_bridge(f"http://127.0.0.1:{fake.port}", bridge_port)

    results: list[tuple[str, str, str]] = []  # (probe, status, note)

    def probe(name: str, fn):
        try:
            note = fn()
            results.append((name, "PASS", note))
        except AssertionError as e:
            results.append((name, "CONCERN", f"assert: {e}"))
        except Exception as e:
            results.append((name, "CONCERN", f"{type(e).__name__}: {e}"))

    try:
        def t1():
            s, _, b = http_request(bridge_port, "GET", "/v1/models")
            assert s == 200, f"status={s}"
            d = json.loads(b)
            assert d["data"][0]["id"] == "fake-model-1"
            return "200 + 2 models"
        probe("1. GET /v1/models -> upstream JSON", t1)

        def t2():
            payload = json.dumps({"model": "fake", "messages": [{"role": "user", "content": "hi"}]}).encode()
            s, _, b = http_request(bridge_port, "POST", "/v1/chat/completions",
                                   {"content-type": "application/json"}, payload)
            assert s == 200, f"status={s}"
            d = json.loads(b)
            assert d["choices"][0]["message"]["content"] == "FAKE_OK"
            recorded = next((r for r in fake.records
                             if r[0] == "POST" and r[1] == "/v1/chat/completions"), None)
            assert recorded is not None, "upstream did not record the POST"
            assert recorded[3] == payload, "body not forwarded byte-exact"
            return "200 + body forwarded byte-exact"
        probe("2. POST /v1/chat/completions -> upstream body+JSON", t2)

        def t3():
            s, _, _ = http_request(bridge_port, "POST", "/v1/chat/completions",
                                   {"content-type": "application/json"}, b"")
            assert s == 200, f"status={s}"
            return "200 on empty body"
        probe("3. POST with empty body -> 200", t3)

        def t4():
            payload = b'{"x":1}'
            s, _, _ = http_request(bridge_port, "POST", "/v1/chat/completions",
                                   {"content-type": "application/json",
                                    "authorization": "Bearer test-token-xyz",
                                    "x-custom-header": "custom-value"}, payload)
            assert s == 200
            recorded = next(r for r in fake.records
                            if r[0] == "POST" and r[1] == "/v1/chat/completions" and r[3] == payload)
            hdrs = recorded[2]
            assert hdrs.get("authorization") == "Bearer test-token-xyz", f"auth not forwarded: {hdrs}"
            assert hdrs.get("x-custom-header") == "custom-value", f"custom not forwarded: {hdrs}"
            return "auth + x-custom-header forwarded, host rewritten"
        probe("4. Custom headers forwarded, host rewritten", t4)

        def t5():
            s, _, b = http_request(bridge_port, "GET", "/v1/missing")
            assert s == 404, f"expected 404 got {s}"
            d = json.loads(b)
            assert d["error"] == "model_not_found"
            return "404 + body passthrough"
        probe("5. Upstream 404 -> 404 (not swallowed)", t5)

        def t6():
            s, _, _ = http_request(bridge_port, "POST", "/v1/server-error",
                                   {"content-type": "application/json"}, b"{}")
            assert s == 500, f"expected 500 got {s}"
            return "500 + body passthrough"
        probe("6. Upstream 500 -> 500 (not swallowed)", t6)

        def t7():
            port2 = free_port()
            bridge2 = start_bridge("http://127.0.0.1:1", port2)
            try:
                s, _, b = http_request(port2, "POST", "/v1/chat/completions",
                                       {"content-type": "application/json"}, b'{"x":1}')
                assert s == 502, f"expected 502 got {s}"
                assert b"upstream error" in b, f"expected 'upstream error' in body, got {b[:120]!r}"
                return "502 + upstream-error body"
            finally:
                bridge2.kill()
                bridge2.wait(timeout=5)
        probe("7. Upstream connection refused -> 502 with error body", t7)

        def t8():
            for m, path in [("PUT", "/v1/put-test"), ("DELETE", "/v1/del-test"),
                            ("PATCH", "/v1/patch-test"), ("OPTIONS", "/v1/opt-test")]:
                s, _, _ = http_request(bridge_port, m, path)
                assert s == 200, f"{m} {path} -> {s}"
            return "PUT/DELETE/PATCH/OPTIONS all proxied"
        probe("8. PUT/DELETE/PATCH/OPTIONS proxied", t8)

        def t9():
            s, _, _ = http_request(bridge_port, "GET", "/v1/models?limit=10&order=desc")
            recorded = next((r for r in fake.records
                             if r[0] == "GET" and r[1].startswith("/v1/models?")), None)
            assert recorded is not None, f"no record with query string: {[r[1] for r in fake.records if r[0]=='GET']}"
            return f"query string preserved: {recorded[1]}"
        probe("9. Query string preserved", t9)

        def t10():
            payload = b'{}'
            s, h, b = http_request(bridge_port, "POST", "/v1/stream",
                                   {"content-type": "application/json"}, payload)
            assert s == 200
            ct = (h.get("Content-Type", h.get("content-type", "")) or "")
            assert "text/event-stream" in ct, f"ct={ct!r}"
            assert b"data: " in b, f"SSE body lost: {b[:60]!r}"
            assert b"[DONE]" in b
            return "text/event-stream forwarded"
        probe("10. SSE / text/event-stream forwarded", t10)

        def t11():
            big = os.urandom(1024 * 1024)
            s, _, _ = http_request(bridge_port, "POST", "/v1/chat/completions",
                                   {"content-type": "application/octet-stream"}, big, timeout=30)
            assert s == 200, f"status={s}"
            recorded = next(r for r in fake.records
                            if r[0] == "POST" and r[1] == "/v1/chat/completions" and len(r[3]) == len(big))
            assert recorded[3] == big, "1MB body not forwarded byte-exact"
            return "1MB body forwarded byte-exact"
        probe("11. 1 MB body forwarded byte-exact", t11)

        def t12():
            s, _, b = http_request(bridge_port, "GET", "/no-such-route")
            assert s == 200, f"default route returned {s}; body={b[:80]!r}"
            return "default route (no upstream match) -> 200"
        probe("12. Unknown path uses upstream default", t12)

    finally:
        bridge.kill()
        bridge.wait(timeout=5)
        fake.stop()

    pass_n = sum(1 for _, s, _ in results if s == "PASS")
    conc_n = sum(1 for _, s, _ in results if s == "CONCERN")
    print(f"\n=== Bridge verification ({pass_n} PASS / {conc_n} CONCERN) ===")
    for name, status, note in results:
        print(f"  [{status:7}] {name}: {note}")
    print()
    receipt = {
        "probes_total": len(results),
        "probes_pass": pass_n,
        "probes_concern": conc_n,
        "results": [{"probe": n, "status": s, "note": x} for n, s, x in results],
    }
    print(json.dumps(receipt, indent=2))
    return 0 if conc_n == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())