#!/usr/bin/env python3
"""Hermetic HTTP proxy benchmark for Citadel's request hot path.

Both the fake upstream and Citadel bind to loopback. The benchmark exercises
non-streaming, streaming, concurrent, unknown-model, and upstream-failure
requests without contacting production or an external provider.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import argparse
from datetime import datetime, timezone
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import statistics
import tempfile
import threading
import time
import urllib.error
import urllib.request
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lmo.config import EndpointConfig, LMOConfig, Policy
from lmo.server import create_server
from lmo.state import StateStore


MODEL_COUNT = 104
MODEL_ID = "fake/model-050"


class FakeOpenAIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    request_count = 0
    failure_count = 0
    lock = threading.Lock()

    def log_message(self, *_args: object) -> None:
        return

    @classmethod
    def reset(cls) -> None:
        with cls.lock:
            cls.request_count = 0
            cls.failure_count = 0

    def _write(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self._write(404, b"{}")
            return
        models = {"object": "list", "data": [{"id": f"model-{i:03d}"} for i in range(MODEL_COUNT)]}
        self._write(200, json.dumps(models).encode())

    def do_POST(self) -> None:
        with self.lock:
            type(self).request_count += 1
            should_fail = type(self).failure_count > 0
            if should_fail:
                type(self).failure_count -= 1
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path != "/v1/chat/completions":
            self._write(404, b"{}")
            return
        if should_fail:
            self._write(503, b'{"error":{"message":"synthetic upstream failure"}}')
            return
        if body.get("stream") is True:
            payload = {"id": "synthetic-stream", "choices": [{"delta": {"content": "ok"}}]}
            response = b"data: " + json.dumps(payload).encode() + b"\n\ndata: [DONE]\n\n"
            self._write(200, response, "text/event-stream")
            return
        payload = {
            "id": "synthetic-completion",
            "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        self._write(200, json.dumps(payload).encode())


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize(rows: list[tuple[float, int]]) -> dict[str, object]:
    values = [elapsed for elapsed, _status in rows]
    return {
        "trials": len(rows),
        "statuses": {str(status): sum(1 for _elapsed, code in rows if code == status) for status in sorted({code for _elapsed, code in rows})},
        "p50_ms": round(percentile(values, 0.50), 3),
        "p95_ms": round(percentile(values, 0.95), 3),
        "mean_ms": round(statistics.mean(values), 3),
    }


def call(opener: urllib.request.OpenerDirector, url: str, *, model: str = MODEL_ID, stream: bool = False) -> tuple[float, int, bytes]:
    body = {"model": model, "messages": [{"role": "user", "content": "Reply exactly OK"}], "max_tokens": 8}
    if stream:
        body["stream"] = True
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.perf_counter()
    try:
        with opener.open(request, timeout=10) as response:
            payload = response.read()
            return (time.perf_counter() - started) * 1000, response.status, payload
    except urllib.error.HTTPError as error:
        return (time.perf_counter() - started) * 1000, error.code, error.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=50)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--concurrent-trials", type=int, default=12)
    parser.add_argument("--out-json", type=Path)
    args = parser.parse_args(argv)
    if min(args.trials, args.concurrency, args.concurrent_trials) <= 0:
        parser.error("benchmark sizes must be positive")

    FakeOpenAIHandler.reset()
    with tempfile.TemporaryDirectory(prefix="citadel-http-bench-") as temporary:
        root = Path(temporary)
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        endpoint = EndpointConfig(
            name="fake",
            base_url=f"http://127.0.0.1:{upstream.server_port}/v1",
            kind="openai",
            requires_auth=False,
            failure_domain="synthetic",
        )
        config = LMOConfig(
            state_path=root / "state.sqlite",
            receipt_dir=root / "receipts",
            endpoints=[endpoint],
            policies={"default": Policy(max_concurrent_requests=64, expose_to_openclaw=True)},
            ram_gate={"min_free_gb": 0},
            model_roots=[],
            idle_reaper_interval_seconds=0,
            canary_interval_seconds=0,
            trace_enabled=True,
            trace_payload_hashes=True,
            trace_retention_limit=10000,
            upstream_timeout_seconds=10,
        )
        store = StateStore(config.state_path)
        server = create_server("127.0.0.1", 0, config, store)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        proxy_url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        try:
            for _ in range(5):
                call(opener, proxy_url)
                call(opener, proxy_url, stream=True)

            nonstream = [call(opener, proxy_url)[:2] for _ in range(args.trials)]
            stream = [call(opener, proxy_url, stream=True)[:2] for _ in range(args.trials)]

            before_unknown = FakeOpenAIHandler.request_count
            cold_elapsed, cold_status, _ = call(opener, proxy_url, model="fake/does-not-exist")
            cold_upstream_delta = FakeOpenAIHandler.request_count - before_unknown

            with FakeOpenAIHandler.lock:
                FakeOpenAIHandler.failure_count = 1
            failure_elapsed, failure_status, _ = call(opener, proxy_url)

            def concurrent_call(_: int) -> tuple[float, int]:
                return call(opener, proxy_url)[:2]

            concurrent_jobs = list(range(args.concurrency * args.concurrent_trials))
            started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
                concurrent = list(executor.map(concurrent_call, concurrent_jobs))
            concurrent_wall_ms = (time.perf_counter() - started) * 1000
            result = {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "environment": {
                    "python": __import__("sys").version.split()[0],
                    "endpoint": "loopback fake OpenAI upstream only",
                    "models": MODEL_COUNT,
                    "sequential_trials": args.trials,
                    "concurrency": args.concurrency,
                    "concurrent_trials_per_worker": args.concurrent_trials,
                },
                "sequential_nonstream": summarize(nonstream),
                "sequential_stream": summarize(stream),
                "concurrent_nonstream": {
                    **summarize(concurrent),
                    "wall_ms": round(concurrent_wall_ms, 3),
                },
                "cold_unknown_model": {
                    "status": cold_status,
                    "latency_ms": round(cold_elapsed, 3),
                    "upstream_request_delta": cold_upstream_delta,
                },
                "upstream_failure": {
                    "status": failure_status,
                    "latency_ms": round(failure_elapsed, 3),
                },
                "upstream_requests": FakeOpenAIHandler.request_count,
                "network": "none outside 127.0.0.1",
            }
        finally:
            server.shutdown()
            server.server_close()
            store.close()
            upstream.shutdown()
            upstream.server_close()
            upstream_thread.join(timeout=2)

    encoded = json.dumps(result, indent=2) + "\n"
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(encoded)
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
