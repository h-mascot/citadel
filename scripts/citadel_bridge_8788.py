#!/usr/bin/env python3
"""Tiny reverse proxy: 100.104.229.62:8787 -> 100.104.229.62:18100 (Citadel).

Listens on the tailnet IP so same-tailnet devices can reach Citadel on the
:8787 port the iOS app expects. Forwarded URL is /v1/... -> /v1/...

Reads the binding from argv (default host=100.104.229.62, port=8787) and the
upstream target from --upstream (default http://127.0.0.1:18100).

Use --bind 127.0.0.1 if you want to keep it loopback-only and rely on
tailscale serve / tailscale funnel to expose it. That's the recommended
mode because Funnel terminates TLS at the Tailscale edge.

Stdlib only. No deps. Single file.
"""
from __future__ import annotations

import argparse
import http.client
import http.server
import socketserver
import sys
import urllib.error
import urllib.request


class CitadelProxyHandler(http.server.BaseHTTPRequestHandler):
    upstream_base: str = "http://127.0.0.1:18100"
    server_version = "CitadelBridge/1.0"

    def _proxy(self, method: str) -> None:
        # Strip the leading slash for the upstream join
        target_path = self.path
        upstream_url = self.upstream_base.rstrip("/") + target_path

        # Read incoming body
        content_length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(content_length) if content_length else b""

        # Build upstream request, forwarding only the headers we care about
        fwd_headers = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ("host", "content-length", "connection", "accept-encoding"):
                continue
            fwd_headers[k] = v

        req = urllib.request.Request(
            upstream_url,
            data=body if body else None,
            method=method,
            headers=fwd_headers,
        )

        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                resp_body = r.read()
                resp_status = r.status
                resp_headers = dict(r.headers.items())
        except urllib.error.HTTPError as e:
            resp_body = e.read()
            resp_status = e.code
            resp_headers = dict(e.headers.items())
        except (urllib.error.URLError, http.client.RemoteDisconnected, ConnectionError, TimeoutError) as e:
            msg = f"upstream error: {type(e).__name__}: {e}".encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return

        self.send_response(resp_status)
        skip = {"transfer-encoding", "connection", "content-length"}
        for k, v in resp_headers.items():
            if k.lower() in skip:
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        self.wfile.write(resp_body)

    def do_GET(self) -> None: self._proxy("GET")
    def do_POST(self) -> None: self._proxy("POST")
    def do_PUT(self) -> None: self._proxy("PUT")
    def do_DELETE(self) -> None: self._proxy("DELETE")
    def do_PATCH(self) -> None: self._proxy("PATCH")
    def do_OPTIONS(self) -> None: self._proxy("OPTIONS")

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        sys.stderr.write("[bridge] " + (format % args) + "\n")


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8787, help="bind port (default 8787)")
    p.add_argument("--upstream", default="http://127.0.0.1:18100", help="Citadel base URL")
    args = p.parse_args()

    handler = CitadelProxyHandler
    handler.upstream_base = args.upstream

    srv = ThreadingHTTPServer((args.host, args.port), handler)
    sys.stderr.write(f"[bridge] listening on http://{args.host}:{args.port} -> {args.upstream}\n")
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())