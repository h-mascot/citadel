#!/usr/bin/env python3
"""Deterministic V07 streamed TTFB benchmark for the complete HTTP path.

The benchmark owns two real loopback HTTP hops:

* a deterministic local upstream that emits the same SSE bytes with two
  different write chunkings; and
* Citadel's real HTTP server, configured with the feature flag off or on and
  a file-backed SQLite state database.

TTFB is measured from the return of ``HTTPConnection.endheaders(body)`` (the
client request body has been sent) to the first non-empty bytes returned by
``HTTPResponse.read``. Response headers are intentionally not part of the
measurement. The full-scale run is refused unless the parent creates
``.lane/v07-run-authorized``.

This script only exercises the existing runtime. It does not modify runtime
code, production state, dependencies, or the shared checkout.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import http.client
import json
import logging
import math
import os
import platform
import resource
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from lmo.catalog import ModelRecord
from lmo.config import EndpointConfig, LMOConfig, Policy
from lmo.server import LMOHTTPServer
from lmo.state import StateStore

MODEL_ID = "v07/stream-fixture"
UPSTREAM_MODEL = "stream-fixture"
UPSTREAM_PATH = "/v1/chat/completions"
REQUEST_PATH = "/v1/chat/completions"
SMALL_CHUNK_BYTES = 64
LARGE_CHUNK_BYTES = 8192
DEFAULT_AUTHORIZATION_FILE = REPO_ROOT / ".lane" / "v07-run-authorized"
DEFAULT_JSON = REPO_ROOT / ".lane" / "v07-results.json"
DEFAULT_REPORT = REPO_ROOT / ".lane" / "v07-results.md"
DEFAULT_DOCS_REPORT = (
    REPO_ROOT / "docs" / "plans" / "2026-10-29-obs-wave1-v07-performance.md"
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def round_or_none(value: float | None, places: int = 3) -> float | None:
    return None if value is None else round(value, places)


def rss_bytes() -> int:
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    # macOS reports bytes; Linux and most other Unix systems report KiB.
    return value if sys.platform == "darwin" else value * 1024


def current_rss_bytes() -> int | None:
    """Return current RSS; unlike ru_maxrss this is not a high-water mark."""
    try:
        kilobytes = int(
            subprocess.check_output(
                ["ps", "-o", "rss=", "-p", str(os.getpid())],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        )
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
    return kilobytes * 1024


def logging_settings() -> dict[str, Any]:
    root = logging.getLogger()
    return {
        "root_level": root.level,
        "root_effective_level": root.getEffectiveLevel(),
        "root_effective_name": logging.getLevelName(root.getEffectiveLevel()),
        "handlers": [type(handler).__name__ for handler in root.handlers],
        "disable_level": logging.root.manager.disable,
    }


def sqlite_pragmas(connection: sqlite3.Connection) -> dict[str, Any]:
    synchronous_names = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}
    values: dict[str, Any] = {}
    for name in ("journal_mode", "synchronous", "busy_timeout", "wal_autocheckpoint"):
        value = connection.execute(f"PRAGMA {name}").fetchone()[0]
        values[name] = value
        if name == "synchronous":
            values["synchronous_name"] = synchronous_names.get(value, str(value))
    return values


def sqlite_path_pragmas(path: Path, *, timeout: float) -> dict[str, Any]:
    connection = sqlite3.connect(path, timeout=timeout)
    try:
        return sqlite_pragmas(connection)
    finally:
        connection.close()


def git_metadata() -> dict[str, Any]:
    def run(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()

    try:
        sha = run("rev-parse", "HEAD")
        dirty = bool(run("status", "--porcelain", "--untracked-files=no"))
        branch = run("branch", "--show-current")
    except (OSError, subprocess.CalledProcessError) as exc:
        return {
            "sha": None,
            "branch": None,
            "tracked_worktree_dirty": None,
            "error": type(exc).__name__,
        }
    return {"sha": sha, "branch": branch, "tracked_worktree_dirty": dirty}


def environment_metadata() -> dict[str, Any]:
    return {
        "python": sys.version.split()[0],
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "cwd": str(Path.cwd()),
        "network": "loopback only; no external network calls",
        "logging": logging_settings(),
        "sqlite_version": sqlite3.sqlite_version,
    }


def discover_fleet_config(path: Path) -> dict[str, Any]:
    """Discover configured concurrency without reading outside this worktree."""
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "max_concurrent_requests": None,
        "additional_scenario": None,
        "note": "No additional scenario: required c16 exceeds the discovered fleet maximum.",
    }
    if not path.exists():
        result["note"] = (
            "Fleet config not present in worktree; required scenarios only."
        )
        return result
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        result["note"] = f"Fleet config could not be read: {type(exc).__name__}."
        return result
    values: list[int] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            candidate = value.get("max_concurrent_requests")
            if (
                isinstance(candidate, int)
                and not isinstance(candidate, bool)
                and candidate > 0
            ):
                values.append(candidate)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(payload)
    maximum = max(values) if values else None
    result["max_concurrent_requests"] = maximum
    if maximum is not None and maximum > 16:
        result["additional_scenario"] = {
            "concurrency": maximum,
            "reason": "fleet config exceeds required c16",
        }
        result["note"] = (
            "An additional fleet concurrency scenario was discovered and included."
        )
    return result


@dataclass(frozen=True)
class Scenario:
    name: str
    chunk_mode: str
    concurrency: int


REQUIRED_SCENARIOS = (
    Scenario("small-c1", "small", 1),
    Scenario("large-c1", "large", 1),
    Scenario("small-c16", "small", 16),
    Scenario("large-c16", "large", 16),
)


@dataclass
class Sample:
    ttfb_ms: float | None
    status: int | None
    body_bytes: int
    valid: bool
    error: str | None = None


@dataclass
class PhaseResult:
    attempted: int
    valid: int
    errors: list[str]
    samples: list[float]
    wall_seconds: float

    def as_dict(self, *, include_samples: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "attempted": self.attempted,
            "valid": self.valid,
            "errors": len(self.errors),
            "error_kinds": dict(
                sorted((kind, self.errors.count(kind)) for kind in set(self.errors))
            ),
            "wall_seconds": round(self.wall_seconds, 6),
            "throughput_attempted_per_second": round(
                self.attempted / self.wall_seconds, 3
            )
            if self.wall_seconds
            else None,
            "throughput_valid_per_second": round(self.valid / self.wall_seconds, 3)
            if self.wall_seconds
            else None,
        }
        if include_samples:
            result["ttfb_samples_ms"] = [round(value, 6) for value in self.samples]
        return result


def make_stream_body() -> bytes:
    frames: list[bytes] = []
    total = 0
    index = 0
    # Keep the fixture valid SSE while making the observer retain and parse a
    # real multi-chunk body. The loop is deterministic and guarantees that
    # large mode emits at least four complete 8192-byte writes.
    while total < 32 * 1024:
        event = {
            "id": "v07-fixture",
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": f"chunk-{index:05d}"},
                    "finish_reason": None,
                }
            ],
        }
        frame = (
            b"data: "
            + json.dumps(event, sort_keys=True, separators=(",", ":")).encode("ascii")
            + b"\n\n"
        )
        frames.append(frame)
        total += len(frame)
        index += 1
    return b"".join(frames) + b"data: [DONE]\n\n"


STREAM_BODY = make_stream_body()


class DeterministicUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        return

    def _reply(
        self, status: int, body: bytes, content_type: str = "application/json"
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/v1/models" or self.path.rstrip("/") == "/models":
            body = json.dumps(
                {"object": "list", "data": [{"id": UPSTREAM_MODEL}]}
            ).encode()
            self._reply(200, body)
            return
        self._reply(404, b"{}")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._reply(400, b'{"error":"invalid_json"}')
            return
        if self.path.rstrip("/") not in {UPSTREAM_PATH, "/chat/completions"}:
            self._reply(404, b"{}")
            return
        if payload.get("stream") is not True:
            self._reply(400, b'{"error":"stream_required"}')
            return
        chunk_mode = payload.get("v07_chunk_mode")
        if chunk_mode not in {"small", "large"}:
            self._reply(400, b'{"error":"chunk_mode_required"}')
            return
        chunk_size = SMALL_CHUNK_BYTES if chunk_mode == "small" else LARGE_CHUNK_BYTES
        server = self.server
        with server.counter_lock:
            server.request_count += 1
            server.mode_counts[chunk_mode] = server.mode_counts.get(chunk_mode, 0) + 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(STREAM_BODY)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        write_sizes: list[int] = []
        for offset in range(0, len(STREAM_BODY), chunk_size):
            chunk = STREAM_BODY[offset : offset + chunk_size]
            write_sizes.append(len(chunk))
            self.wfile.write(chunk)
            self.wfile.flush()
        with server.counter_lock:
            server.write_size_counts.setdefault(chunk_mode, {})
            for size in write_sizes:
                key = str(size)
                server.write_size_counts[chunk_mode][key] = (
                    server.write_size_counts[chunk_mode].get(key, 0) + 1
                )
            examples = server.write_size_examples.setdefault(chunk_mode, [])
            if len(examples) < 3:
                examples.append(write_sizes)


class DeterministicUpstream(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), DeterministicUpstreamHandler)
        self.counter_lock = threading.Lock()
        self.request_count = 0
        self.mode_counts: dict[str, int] = {"small": 0, "large": 0}
        self.write_size_counts: dict[str, dict[str, int]] = {"small": {}, "large": {}}
        self.write_size_examples: dict[str, list[list[int]]] = {
            "small": [],
            "large": [],
        }


class QueueTelemetry:
    """Poll both enabled-path writers so queue bounds are observable."""

    def __init__(self, server: LMOHTTPServer, store: StateStore) -> None:
        self.server = server
        self.store = store
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="v07-queue-sampler", daemon=True
        )
        self._lock = threading.Lock()
        self._samples = 0
        self._peak: dict[str, float] = {
            "ledger_pending": 0,
            "ledger_pending_bytes": 0,
            "ledger_oldest_pending_age": 0.0,
            "stream_pending": 0,
            "stream_pending_bytes": 0,
            "stream_oldest_pending_age": 0.0,
        }
        self._last: dict[str, Any] = {}

    def start(self) -> None:
        self._thread.start()

    def _read(self) -> dict[str, Any]:
        ledger = self.server.ledger_writer
        ledger_status = ledger.status() if ledger is not None else {}
        stream_writer = getattr(self.store, "_stream_outcome_writer", None)
        stream_status = stream_writer.stats() if stream_writer is not None else {}
        return {
            "ledger_pending": int(ledger_status.get("pending", 0)),
            "ledger_pending_bytes": int(ledger_status.get("pending_bytes", 0)),
            "ledger_oldest_pending_age": float(
                ledger_status.get("oldest_pending_age", 0.0)
            ),
            "ledger_dropped": int(ledger_status.get("dropped", 0)),
            "ledger_write_failures": int(ledger_status.get("write_failures", 0)),
            "ledger_committed": int(ledger_status.get("committed", 0)),
            "stream_pending": int(stream_status.get("pending", 0)),
            "stream_pending_bytes": int(stream_status.get("pending_bytes", 0)),
            "stream_oldest_pending_age": float(
                stream_status.get("oldest_pending_age", 0.0)
            ),
            "stream_dropped": int(stream_status.get("dropped", 0)),
            "stream_write_failures": int(stream_status.get("write_failures", 0)),
            "stream_committed": int(stream_status.get("committed", 0)),
        }

    def sample(self) -> None:
        current = self._read()
        with self._lock:
            self._samples += 1
            for key in self._peak:
                self._peak[key] = max(self._peak[key], float(current[key]))
            self._last = current

    def _run(self) -> None:
        while not self._stop.wait(0.005):
            try:
                self.sample()
            except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error):
                # The benchmark must not change the request path if telemetry
                # itself becomes unavailable. The final report records the
                # absence of a sample only through the sample count.
                continue

    def stop(self) -> dict[str, Any]:
        self.sample()
        self._stop.set()
        self._thread.join(timeout=1)
        self.sample()
        with self._lock:
            return {
                "samples": self._samples,
                "peak": dict(self._peak),
                "last": dict(self._last),
            }


class ModeRuntime:
    def __init__(
        self, *, enabled: bool, db_path: Path, upstream_port: int, concurrency: int
    ) -> None:
        self.enabled = enabled
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        endpoint = EndpointConfig(
            name="v07-fixture",
            base_url=f"http://127.0.0.1:{upstream_port}",
            kind="openai",
            static_models=[UPSTREAM_MODEL],
            static_only=True,
            requires_auth=False,
        )
        config = LMOConfig(
            state_path=db_path,
            receipt_dir=db_path.parent / "receipts",
            endpoints=[endpoint],
            policies={
                "default": Policy(
                    max_concurrent_requests=max(16, concurrency),
                    expose_to_openclaw=True,
                )
            },
            ram_gate={"min_free_gb": 0.0, "warn_free_gb": 0.0},
            model_roots=[],
            idle_reaper_interval_seconds=0,
            canary_interval_seconds=0,
            trace_enabled=True,
            trace_payload_hashes=False,
            trace_retention_limit=100_000,
            upstream_timeout_seconds=10,
            observability_wave1_enabled=enabled,
        )
        self.config = config
        self.store = StateStore(db_path)
        # Mirror the production flag-on wiring: the server routes wave-1
        # observability to a sibling isolated SQLite file.
        self.observability_path = db_path.with_name("observability.sqlite")
        self.store.save_catalog(
            [
                ModelRecord(
                    id=MODEL_ID,
                    provider=endpoint.name,
                    endpoint=endpoint.base_url,
                    route_model=UPSTREAM_MODEL,
                    configured=True,
                    routeable=True,
                    healthy=True,
                    loaded=True,
                    state="ready",
                    benchmark_eligible=False,
                    expose_to_openclaw=True,
                )
            ]
        )
        self.server = LMOHTTPServer(
            ("127.0.0.1", 0),
            config,
            self.store,
            proxy_timeout=10,
        )
        # Snapshot after server init (the isolated observability file is
        # created there with WAL) but before any measured traffic.
        self.sqlite_pragmas_before = {
            "state_store": sqlite_pragmas(self.store.conn),
            "stream_outcome_writer_connection": (
                sqlite_path_pragmas(self.observability_path, timeout=0.05)
                if enabled
                else None
            ),
        }
        # The isolated observability file is shared by every enabled block
        # of the run (it is a sibling of the per-block state database), so
        # per-block accounting must compare against the row count at the
        # start of THIS block — cumulative totals would misreport every
        # block after the first as a count mismatch.
        self.obs_rows_before: dict[str, int] | None = None
        if enabled:
            probe = sqlite3.connect(self.observability_path, timeout=0.05)
            try:
                self.obs_rows_before = {
                    table: int(
                        probe.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    )
                    for table in ("attempt_usage_ledger", "request_stream_outcomes")
                }
            finally:
                probe.close()
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name=f"v07-{'on' if enabled else 'off'}",
            daemon=True,
        )
        self.thread.start()
        wait_for_port("127.0.0.1", self.server.server_port)
        self.telemetry = QueueTelemetry(self.server, self.store)
        self.telemetry.start()
        self.closed = False

    def writer_status(self) -> dict[str, Any]:
        ledger = self.server.ledger_writer
        stream_writer = getattr(self.store, "_stream_outcome_writer", None)
        return {
            "ledger": ledger.status() if ledger is not None else {},
            "stream_outcome": stream_writer.stats()
            if stream_writer is not None
            else {},
        }

    def close(self) -> dict[str, Any]:
        if self.closed:
            return {}
        before = self.writer_status()
        ledger_drained = True
        stream_drained = True
        if self.enabled and self.server.ledger_writer is not None:
            ledger_drained = self.server.ledger_writer.drain(timeout=10)
            stream_drained = self.store.drain_stream_outcomes(timeout=10)
            # Deferred finalization (V07): a request's outcome tail can land
            # on the parse worker a few milliseconds after its writer queue
            # drained. Wait for the isolated file to go quiet before the
            # per-block accounting reads it, so late rows are not counted
            # into (or missed from) the wrong block.
            deadline = time.monotonic() + 5.0
            last: tuple[int, ...] | None = None
            stable = 0
            while time.monotonic() < deadline and stable < 3:
                probe = sqlite3.connect(self.observability_path, timeout=0.05)
                try:
                    counts = tuple(
                        int(probe.execute(
                            f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                        for table in ("attempt_usage_ledger",
                                      "request_stream_outcomes")
                    )
                finally:
                    probe.close()
                if counts == last:
                    stable += 1
                else:
                    stable = 0
                    last = counts
                time.sleep(0.02)
            ledger_drained = (
                ledger_drained
                and self.server.ledger_writer.drain(timeout=10)
            )
            stream_drained = (
                stream_drained
                and self.store.drain_stream_outcomes(timeout=10)
            )
        telemetry = self.telemetry.stop()
        after = self.writer_status()
        sqlite_pragmas_after = {
            "state_store": sqlite_pragmas(self.store.conn),
            "stream_outcome_writer_connection": (
                sqlite_path_pragmas(self.observability_path, timeout=0.05)
                if self.enabled
                else None
            ),
        }
        # Observability rows live in the isolated file in enabled mode; the
        # state database keeps the additive tables but no observability rows.
        if self.enabled:
            obs_probe = sqlite3.connect(self.observability_path, timeout=0.05)
            try:
                persisted_rows = {
                    table: int(
                        obs_probe.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    )
                    for table in ("attempt_usage_ledger", "request_stream_outcomes")
                }
            finally:
                obs_probe.close()
            if self.obs_rows_before is not None:
                # Report THIS block's delta: the isolated file is shared
                # across the run's enabled blocks (see __init__).
                persisted_rows = {
                    table: count - int(self.obs_rows_before.get(table, 0))
                    for table, count in persisted_rows.items()
                }
        else:
            persisted_rows = {
                table: int(
                    self.store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in ("attempt_usage_ledger", "request_stream_outcomes")
            }
        persisted_rows["traces"] = int(
            self.store.conn.execute("SELECT COUNT(*) FROM traces").fetchone()[0]
        )
        ledger_after = after.get("ledger", {})
        stream_after = after.get("stream_outcome", {})
        persistence_issues = (
            int(ledger_after.get("write_failures", 0))
            + int(ledger_after.get("dropped", 0))
            + int(stream_after.get("write_failures", 0))
            + int(stream_after.get("dropped", 0))
        )
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.store.close()
        self.closed = True
        try:
            db_bytes = self.db_path.stat().st_size
        except OSError:
            db_bytes = None
        return {
            "healthy_writer_drain": bool(ledger_drained and stream_drained),
            "writer_persistence_health": "healthy"
            if persistence_issues == 0
            else "contended_or_failed",
            "writer_persistence_issue_count": persistence_issues,
            "ledger_drained": ledger_drained,
            "stream_outcome_drained": stream_drained,
            "writer_before_close": before,
            "writer_after_drain": after,
            "persisted_rows": persisted_rows,
            "sqlite_pragmas_before": self.sqlite_pragmas_before,
            "sqlite_pragmas_after": sqlite_pragmas_after,
            "logging": logging_settings(),
            "queue_telemetry": telemetry,
            "database_bytes": db_bytes,
            "database_path": str(self.db_path),
        }


class StorageLocker:
    """Hold a short SQLite writer lock to expose storage-stress behavior."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="v07-storage-locker", daemon=True
        )
        self.lock_acquisitions = 0
        self.lock_failures = 0

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(self.path, timeout=0.02)
                conn.execute("BEGIN IMMEDIATE")
                self.lock_acquisitions += 1
                self._stop.wait(0.025)
                conn.rollback()
            except sqlite3.OperationalError:
                self.lock_failures += 1
            finally:
                if conn is not None:
                    conn.close()
            self._stop.wait(0.005)

    def stop(self) -> dict[str, int]:
        self._stop.set()
        self._thread.join(timeout=2)
        return {
            "lock_acquisitions": self.lock_acquisitions,
            "lock_failures": self.lock_failures,
        }


def wait_for_port(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"server did not listen on {host}:{port}")
            time.sleep(0.01)


def call_http(
    runtime: ModeRuntime,
    scenario: Scenario,
    sequence: int,
    *,
    timeout: float,
) -> Sample:
    body = json.dumps(
        {
            "model": MODEL_ID,
            "messages": [{"role": "user", "content": "V07"}],
            "stream": True,
            "max_tokens": 8,
            "v07_chunk_mode": scenario.chunk_mode,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    connection: http.client.HTTPConnection | None = None
    send_completed_ns: int | None = None
    response_status: int | None = None
    response_body = bytearray()
    first_body_ns: int | None = None
    error: str | None = None
    try:
        connection = http.client.HTTPConnection(
            "127.0.0.1", runtime.server.server_port, timeout=timeout
        )
        connection.putrequest("POST", REQUEST_PATH, skip_accept_encoding=True)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Accept", "text/event-stream")
        connection.putheader("Connection", "close")
        connection.putheader("X-Citadel-Trace-Id", f"v07-{scenario.name}-{sequence}")
        connection.putheader("Content-Length", str(len(body)))
        # endheaders(message_body=...) sends the request body synchronously.
        connection.endheaders(body)
        send_completed_ns = time.perf_counter_ns()
        response = connection.getresponse()
        response_status = response.status
        while True:
            chunk = response.read(1 if first_body_ns is None else 65536)
            if not chunk:
                break
            if first_body_ns is None:
                first_body_ns = time.perf_counter_ns()
            response_body.extend(chunk)
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        error = type(exc).__name__
    finally:
        if connection is not None:
            connection.close()

    body_bytes = bytes(response_body)
    valid = (
        response_status == 200
        and first_body_ns is not None
        and body_bytes == STREAM_BODY
    )
    if error is None and response_status != 200:
        error = f"http_status_{response_status}"
    elif error is None and first_body_ns is None:
        error = "empty_body"
    elif error is None and body_bytes != STREAM_BODY:
        error = "body_mismatch"
    ttfb_ms = None
    if send_completed_ns is not None and first_body_ns is not None:
        ttfb_ms = (first_body_ns - send_completed_ns) / 1_000_000
    return Sample(ttfb_ms, response_status, len(body_bytes), valid, error)


def run_requests(
    runtime: ModeRuntime,
    scenario: Scenario,
    count: int,
    *,
    concurrency: int,
    timeout: float,
    collect_samples: bool,
    sequence_offset: int,
) -> PhaseResult:
    started = time.perf_counter()

    def one(sequence: int) -> Sample:
        return call_http(runtime, scenario, sequence, timeout=timeout)

    if concurrency == 1:
        samples = [one(sequence_offset + index) for index in range(count)]
    else:
        with ThreadPoolExecutor(
            max_workers=concurrency, thread_name_prefix="v07-client"
        ) as executor:
            samples = list(
                executor.map(one, (sequence_offset + index for index in range(count)))
            )
    elapsed = time.perf_counter() - started
    valid = [
        sample for sample in samples if sample.valid and sample.ttfb_ms is not None
    ]
    errors = [
        sample.error or "invalid_response" for sample in samples if not sample.valid
    ]
    return PhaseResult(
        attempted=count,
        valid=len(valid),
        errors=errors,
        samples=[float(sample.ttfb_ms) for sample in valid if collect_samples],
        wall_seconds=elapsed,
    )


def measurement_summary(
    phases: list[PhaseResult], *, include_samples: bool = True
) -> dict[str, Any]:
    all_samples = [value for phase in phases for value in phase.samples]
    attempted = sum(phase.attempted for phase in phases)
    valid = sum(phase.valid for phase in phases)
    errors = [error for phase in phases for error in phase.errors]
    wall = sum(phase.wall_seconds for phase in phases)
    summary: dict[str, Any] = {
        "attempted": attempted,
        "valid": valid,
        "errors": len(errors),
        "error_kinds": dict(sorted((kind, errors.count(kind)) for kind in set(errors))),
        "p50_ms": round_or_none(percentile(all_samples, 0.50), 6),
        "p95_ms": round_or_none(percentile(all_samples, 0.95), 6),
        "p99_ms": round_or_none(percentile(all_samples, 0.99), 6),
        "mean_ms": round_or_none(
            statistics.mean(all_samples) if all_samples else None, 6
        ),
        "min_ms": round_or_none(min(all_samples) if all_samples else None, 6),
        "max_ms": round_or_none(max(all_samples) if all_samples else None, 6),
        "wall_seconds_sum": round(wall, 6),
        "throughput_attempted_per_second": round(attempted / wall, 3) if wall else None,
        "throughput_valid_per_second": round(valid / wall, 3) if wall else None,
    }
    if include_samples:
        summary["ttfb_samples_ms"] = [round(value, 6) for value in all_samples]
    return summary


def block_variation(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    values = [
        float(block["measurement"]["p50_ms"])
        for block in blocks
        if block["measurement"].get("p50_ms") is not None
    ]
    if not values:
        return {
            "block_count": len(blocks),
            "p50_ms": {
                "min": None,
                "max": None,
                "range": None,
                "mean": None,
                "stdev": None,
            },
        }
    return {
        "block_count": len(blocks),
        "p50_ms": {
            "min": round(min(values), 6),
            "max": round(max(values), 6),
            "range": round(max(values) - min(values), 6),
            "mean": round(statistics.mean(values), 6),
            "stdev": round(statistics.stdev(values), 6) if len(values) > 1 else 0.0,
        },
    }


def assess_scenario(
    disabled: dict[str, Any],
    enabled: dict[str, Any],
    *,
    required_samples: int,
    noise_threshold_ms: float,
    spec_complete: bool,
) -> dict[str, Any]:
    disabled_p50 = disabled.get("p50_ms")
    enabled_p50 = enabled.get("p50_ms")
    added = (
        None
        if disabled_p50 is None or enabled_p50 is None
        else round(enabled_p50 - disabled_p50, 6)
    )
    disabled_range = disabled.get("block_variation", {}).get("p50_ms", {}).get("range")
    enabled_range = enabled.get("block_variation", {}).get("p50_ms", {}).get("range")
    noisy = (
        disabled_range is None
        or enabled_range is None
        or float(disabled_range) > noise_threshold_ms
        or float(enabled_range) > noise_threshold_ms
    )
    reasons: list[str] = []
    if (
        disabled.get("valid", 0) < required_samples
        or enabled.get("valid", 0) < required_samples
    ):
        reasons.append("valid_sample_count_below_requirement")
    if disabled.get("errors", 0) or enabled.get("errors", 0):
        reasons.append("invalid_or_failed_http_samples")
    enabled_writer_issues = sum(
        int(block["runtime"].get("writer_persistence_issue_count", 0))
        for block in enabled.get("blocks", [])
    )
    if enabled_writer_issues:
        reasons.append("enabled_writer_contended_or_failed")
    if not all(
        block.get("health", {}).get("healthy", False)
        for block in disabled.get("blocks", []) + enabled.get("blocks", [])
    ):
        reasons.append("healthy_writer_or_persistence_gate_failed")
    if not spec_complete:
        reasons.append("below_spec_sample_or_block_counts")
    if noisy:
        reasons.append("block_variation_exceeds_noise_threshold")
    if added is None or noisy or reasons:
        verdict = "inconclusive"
    elif added >= 1.0:
        verdict = "fail"
    else:
        verdict = "pass"
    return {
        "added_p50_ms": added,
        "acceptance_limit_ms": 1.0,
        "noise_threshold_ms": noise_threshold_ms,
        "noise_assessment": "noisy" if noisy else "stable",
        "health_gate": "healthy"
        if not any(
            reason
            in {
                "warmup_invalid",
                "measurement_invalid",
                "writer_drops_or_failures",
                "writer_not_drained",
                "committed_count_mismatch",
                "attempt_row_count_mismatch",
                "stream_summary_row_count_mismatch",
                "healthy_writer_or_persistence_gate_failed",
            }
            for reason in reasons
        )
        else "failed",
        "verdict": verdict,
        "reasons": reasons,
    }


def run_mode_block(
    *,
    scenario: Scenario,
    enabled: bool,
    block_number: int,
    warmup_requests: int,
    measured_requests: int,
    timeout: float,
    work_dir: Path,
    upstream_port: int,
    storage_stress: bool = False,
    storage_stress_samples: int = 0,
) -> dict[str, Any]:
    db_path = (
        work_dir
        / f"{scenario.name}-{'enabled' if enabled else 'disabled'}-block-{block_number:02d}.sqlite"
    )
    gc.collect()
    rss_before = current_rss_bytes()
    runtime = ModeRuntime(
        enabled=enabled,
        db_path=db_path,
        upstream_port=upstream_port,
        concurrency=scenario.concurrency,
    )
    locker: StorageLocker | None = None
    sequence = 0
    try:
        warmup = run_requests(
            runtime,
            scenario,
            warmup_requests,
            concurrency=scenario.concurrency,
            timeout=timeout,
            collect_samples=False,
            sequence_offset=sequence,
        )
        sequence += warmup_requests
        if storage_stress:
            locker = StorageLocker(db_path)
            locker.start()
        count = storage_stress_samples if storage_stress else measured_requests
        measurement = run_requests(
            runtime,
            scenario,
            count,
            concurrency=scenario.concurrency,
            timeout=timeout,
            collect_samples=True,
            sequence_offset=sequence,
        )
        sequence += count
        if locker is not None:
            lock_result = locker.stop()
            locker = None
        else:
            lock_result = None
        if enabled:
            # Sample a final state before drain so the report can distinguish
            # a healthy drained writer from a queue that merely looked empty
            # after a late sample.
            runtime.telemetry.sample()
        runtime_result = runtime.close()
        gc.collect()
        rss_after = current_rss_bytes()
        runtime_result["memory"] = {
            "rss_before_bytes": rss_before,
            "rss_after_bytes": rss_after,
            "rss_delta_bytes": (
                None
                if rss_before is None or rss_after is None
                else rss_after - rss_before
            ),
            "ru_maxrss_after_bytes": rss_bytes(),
        }
    finally:
        if locker is not None:
            locker.stop()
        if not runtime.closed:
            runtime.close()
    expected_requests = warmup.attempted + measurement.attempted
    ledger_status = runtime_result["writer_after_drain"].get("ledger", {})
    stream_status = runtime_result["writer_after_drain"].get("stream_outcome", {})
    persisted_rows = runtime_result["persisted_rows"]
    health_reasons: list[str] = []
    if warmup.valid != warmup.attempted:
        health_reasons.append("warmup_invalid")
    if measurement.valid != measurement.attempted:
        health_reasons.append("measurement_invalid")
    if not runtime_result["healthy_writer_drain"]:
        health_reasons.append("writer_not_drained")
    if any(
        int(status.get(key, 0))
        for status in (ledger_status, stream_status)
        for key in ("dropped", "write_failures")
    ):
        health_reasons.append("writer_drops_or_failures")
    expected_committed = expected_requests if enabled else 0
    if int(ledger_status.get("committed", 0)) != expected_committed:
        health_reasons.append("committed_count_mismatch")
    expected_rows = expected_requests if enabled else 0
    if persisted_rows["attempt_usage_ledger"] != expected_rows:
        health_reasons.append("attempt_row_count_mismatch")
    if persisted_rows["request_stream_outcomes"] != expected_rows:
        health_reasons.append("stream_summary_row_count_mismatch")
    # V07 isolation proof: in enabled mode every observability row lives in
    # the isolated file and the state database keeps zero observability rows.
    state_obs_rows = -1
    if enabled:
        state_probe = sqlite3.connect(runtime.db_path, timeout=0.05)
        try:
            state_obs_rows = int(
                state_probe.execute(
                    "SELECT (SELECT COUNT(*) FROM attempt_usage_ledger)"
                    " + (SELECT COUNT(*) FROM request_stream_outcomes)"
                ).fetchone()[0]
            )
        finally:
            state_probe.close()
        if state_obs_rows != 0:
            health_reasons.append("observability_rows_leaked_into_state_db")
    health = {
        "healthy": not health_reasons,
        "reasons": health_reasons,
        "expected_requests": expected_requests,
        "expected_ledger_committed": expected_committed,
        "expected_persisted_rows": expected_rows,
        "actual_ledger_committed": int(ledger_status.get("committed", 0)),
        "actual_persisted_rows": persisted_rows,
        "state_db_observability_rows": state_obs_rows,
    }
    return {
        "block_number": block_number,
        "mode": "enabled" if enabled else "disabled",
        "scenario": scenario.name,
        "chunk_mode": scenario.chunk_mode,
        "concurrency": scenario.concurrency,
        "warmup": warmup.as_dict(),
        "measurement": measurement_summary([measurement]),
        "measurement_phase": measurement.as_dict(include_samples=True),
        "runtime": runtime_result,
        "health": health,
        "storage_stress": lock_result,
    }


def run_storage_stress(
    *,
    scenario: Scenario,
    warmup_requests: int,
    stress_samples: int,
    timeout: float,
    work_dir: Path,
    upstream_port: int,
) -> dict[str, Any]:
    return run_mode_block(
        scenario=scenario,
        enabled=True,
        block_number=999,
        warmup_requests=warmup_requests,
        measured_requests=0,
        timeout=timeout,
        work_dir=work_dir,
        upstream_port=upstream_port,
        storage_stress=True,
        storage_stress_samples=stress_samples,
    )


def render_report(result: dict[str, Any]) -> str:
    verdict = result["verdict"]
    lines = [
        "# V07 streamed TTFB benchmark",
        "",
        f"Verdict: **{verdict.upper()}**",
        "",
        f"- Measured revision: `{result['commit'].get('sha')}`",
        f"- Branch: `{result['commit'].get('branch')}`",
        f"- Started: `{result['started_at_utc']}`",
        f"- Finished: `{result['finished_at_utc']}`",
        f"- Network: `{result['environment']['network']}`",
        f"- Storage: file-backed SQLite per mode/block; logging settings `{result['environment']['logging']}`",
        "",
        "## Method",
        "",
        "TTFB is measured from the return of `HTTPConnection.endheaders(body)` to the first nonempty bytes returned by `HTTPResponse.read`; response headers do not count. The upstream and client are real loopback HTTP endpoints. Small and large scenarios use identical SSE bytes and different upstream write chunk sizes.",
        "",
        f"Warmup: `{result['configuration']['warmup_requests']}` per mode/scenario/block. Measured: `{result['configuration']['measured_requests']}` per mode/scenario, split across `{result['configuration']['alternating_pairs']}` off/on alternations (`{result['configuration']['measurement_blocks_total']}` mode blocks; five per mode in the required run).",
        "",
        f"Spec-scale complete: `{result['configuration']['spec_complete']}`. Below-spec runs are always reported as `INCONCLUSIVE`.",
        f"Fixture body: `{result['upstream_fixture']['body_bytes']}` bytes, SHA-256 `{result['upstream_fixture']['body_sha256']}`. Actual upstream write-size counts: `{result['upstream_fixture']['actual_write_size_counts']}`.",
        "",
        "## SQLite and logging settings",
        "",
        "The raw JSON records settings before and after every block. A representative block is shown here:",
        "",
        f"- Logging: `{result['environment']['logging']}`",
        f"- SQLite before block: `{next(iter(next(iter(result['scenarios'].values()))['enabled']['blocks']))['runtime']['sqlite_pragmas_before']}`",
        f"- SQLite after block: `{next(iter(next(iter(result['scenarios'].values()))['enabled']['blocks']))['runtime']['sqlite_pragmas_after']}`",
        "",
        "## Fleet discovery",
        "",
        f"`{result['fleet_discovery']['path']}` discovered maximum configured concurrency `{result['fleet_discovery']['max_concurrent_requests']}`. {result['fleet_discovery']['note']}",
        "",
        "## Scenario results",
        "",
        "| Scenario | Disabled p50/p95/p99 ms | Enabled p50/p95/p99 ms | Added p50 ms | Valid off/on | Block variation off/on ms | Verdict |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for name, scenario in result["scenarios"].items():
        off = scenario["disabled"]
        on = scenario["enabled"]
        comparison = scenario["comparison"]
        off_q = "/".join(str(off.get(key)) for key in ("p50_ms", "p95_ms", "p99_ms"))
        on_q = "/".join(str(on.get(key)) for key in ("p50_ms", "p95_ms", "p99_ms"))
        variation = f"{scenario['disabled']['block_variation']['p50_ms']['range']}/{scenario['enabled']['block_variation']['p50_ms']['range']}"
        valid = f"{off['valid']}/{on['valid']}"
        lines.append(
            f"| {name} | {off_q} | {on_q} | {comparison['added_p50_ms']} | {valid} | {variation} | {comparison['verdict']} |"
        )
        lines.append(
            f"  Health gate: `{comparison.get('health_gate', 'see reasons')}`; reasons: `{comparison['reasons']}`."
        )
    lines.extend(
        [
            "",
            "Per-scenario block p50 variation is reported as disabled/enabled range in milliseconds. A noisy or incomplete scenario is inconclusive, not a pass.",
            "",
            "## Writer, queue, and memory",
            "",
        ]
    )
    for name, scenario in result["scenarios"].items():
        lines.append(f"### {name}")
        for mode in ("disabled", "enabled"):
            blocks = scenario[mode]["blocks"]
            peak_pending = max(
                (
                    block["runtime"]["queue_telemetry"]["peak"]["ledger_pending"]
                    for block in blocks
                ),
                default=0,
            )
            peak_bytes = max(
                (
                    block["runtime"]["queue_telemetry"]["peak"]["ledger_pending_bytes"]
                    for block in blocks
                ),
                default=0,
            )
            failures = sum(
                block["runtime"]["writer_after_drain"]
                .get("ledger", {})
                .get("write_failures", 0)
                for block in blocks
            )
            drops = sum(
                block["runtime"]["writer_after_drain"]
                .get("ledger", {})
                .get("dropped", 0)
                for block in blocks
            )
            drained = all(block["runtime"]["healthy_writer_drain"] for block in blocks)
            persistence_health = (
                "healthy" if failures == 0 and drops == 0 else "contended_or_failed"
            )
            lines.append(
                f"- {mode}: drained=`{drained}`, persistence-health=`{persistence_health}`, peak ledger queue=`{peak_pending}` records/`{peak_bytes}` charged bytes, write failures=`{failures}`, drops=`{drops}`, RSS before/after bytes=`{[(block['runtime']['memory']['rss_before_bytes'], block['runtime']['memory']['rss_after_bytes']) for block in blocks]}`."
            )
    lines.extend(
        [
            "",
            f"Process max RSS observed: `{result['memory']['process_max_rss_bytes']}` bytes. Queue charged bytes are the retained persistence-memory measurement; the writer limits are 4,096 records and 32 MiB.",
            "",
            "## Storage stress",
            "",
        ]
    )
    stress = result["storage_stress"]
    if stress is None:
        lines.append("Not run.")
    else:
        lines.append(
            f"Representative `{stress['scenario']}` enabled c{stress['concurrency']} run with a short SQLite `BEGIN IMMEDIATE` contention loop: `{stress['measurement']['valid']}/{stress['measurement']['attempted']}` valid responses, p50/p95/p99 `{stress['measurement']['p50_ms']}/{stress['measurement']['p95_ms']}/{stress['measurement']['p99_ms']}` ms, writer drained=`{stress['runtime']['healthy_writer_drain']}`, persistence-health=`{stress['runtime']['writer_persistence_health']}`, writer status=`{stress['runtime']['writer_after_drain']['ledger']}`."
        )
        lines.append(
            f"Lock acquisitions/failures: `{stress['storage_stress']}`. Storage stress is diagnostic and is not included in the healthy-writer acceptance verdict."
        )
    lines.extend(
        [
            "",
            "## Limitations",
            "",
            "The benchmark uses a deterministic OpenAI-compatible chat/SSE fixture and the current complete HTTP relay path. It does not claim provider-fleet coverage or production behavior. The exact measured revision and tracked-worktree state are recorded in the raw JSON. If block variation exceeds the configured noise threshold, rerun with increased samples and treat the result as inconclusive until stable.",
            "",
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run a bounded method-check run; bypasses the full-run authorization gate.",
    )
    parser.add_argument("--warmup-requests", type=int, default=None)
    parser.add_argument("--measured-requests", type=int, default=None)
    parser.add_argument(
        "--alternating-pairs",
        type=int,
        default=None,
        help="Number of off/on alternations; required run is 5.",
    )
    parser.add_argument("--storage-stress-samples", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--noise-threshold-ms", type=float, default=1.0)
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Directory retaining per-block file databases.",
    )
    parser.add_argument(
        "--fleet-config",
        type=Path,
        default=REPO_ROOT / "config" / "enterprise.example.json",
    )
    parser.add_argument(
        "--authorization-file", type=Path, default=DEFAULT_AUTHORIZATION_FILE
    )
    parser.add_argument("--out-json", type=Path, default=None)
    parser.add_argument("--out-report", type=Path, default=None)
    parser.add_argument("--docs-report", type=Path, default=None)
    args = parser.parse_args(argv)
    defaults = {
        "warmup_requests": 3 if args.smoke else 100,
        "measured_requests": 8 if args.smoke else 1000,
        "alternating_pairs": 1 if args.smoke else 5,
        "storage_stress_samples": 8 if args.smoke else 100,
    }
    for key, value in defaults.items():
        if getattr(args, key) is None:
            setattr(args, key, value)
    if (
        min(
            args.warmup_requests,
            args.measured_requests,
            args.alternating_pairs,
            args.storage_stress_samples,
        )
        <= 0
    ):
        parser.error("request and block counts must be positive")
    if args.timeout <= 0 or args.noise_threshold_ms < 0:
        parser.error("timeout must be positive and noise threshold cannot be negative")
    if args.smoke and (
        args.warmup_requests > 20
        or args.measured_requests > 100
        or args.alternating_pairs > 2
    ):
        parser.error(
            "--smoke is bounded to <=20 warmup, <=100 measured, and <=2 alternating pairs"
        )
    if not args.smoke and not args.authorization_file.exists():
        parser.error(
            f"full V07 benchmark is gated; create {args.authorization_file} after the harness commit"
        )
    args.work_dir = args.work_dir or (
        REPO_ROOT / ".lane" / ("v07-smoke-work" if args.smoke else "v07-work")
    )
    args.out_json = args.out_json or (
        REPO_ROOT / ".lane" / ("v07-smoke.json" if args.smoke else "v07-results.json")
    )
    args.out_report = args.out_report or (
        REPO_ROOT / ".lane" / ("v07-smoke.md" if args.smoke else "v07-results.md")
    )
    if args.docs_report is None and not args.smoke:
        args.docs_report = DEFAULT_DOCS_REPORT
    return args


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    started = utc_now()
    work_dir: Path = args.work_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    fleet = discover_fleet_config(args.fleet_config)
    scenarios = list(REQUIRED_SCENARIOS)
    extra = fleet.get("additional_scenario")
    if extra:
        scenarios.append(
            Scenario(
                f"large-c{extra['concurrency']}", "large", int(extra["concurrency"])
            )
        )
    upstream = DeterministicUpstream()
    upstream_thread = threading.Thread(
        target=upstream.serve_forever, name="v07-upstream", daemon=True
    )
    upstream_thread.start()
    wait_for_port("127.0.0.1", upstream.server_port)
    scenario_results: dict[str, Any] = {}
    block_number = 0
    spec_complete = (
        args.warmup_requests >= 100
        and args.measured_requests >= 1000
        and args.alternating_pairs >= 5
    )
    try:
        for scenario in scenarios:
            by_mode: dict[str, list[dict[str, Any]]] = {"disabled": [], "enabled": []}
            per_block = math.ceil(args.measured_requests / args.alternating_pairs)
            for pair in range(args.alternating_pairs):
                for enabled in (False, True):
                    block_number += 1
                    block = run_mode_block(
                        scenario=scenario,
                        enabled=enabled,
                        block_number=block_number,
                        warmup_requests=args.warmup_requests,
                        measured_requests=per_block,
                        timeout=args.timeout,
                        work_dir=work_dir,
                        upstream_port=upstream.server_port,
                    )
                    by_mode["enabled" if enabled else "disabled"].append(block)
            summaries: dict[str, Any] = {}
            for mode in ("disabled", "enabled"):
                blocks = by_mode[mode]
                summary = measurement_summary(
                    [
                        PhaseResult(
                            attempted=block["measurement_phase"]["attempted"],
                            valid=block["measurement_phase"]["valid"],
                            errors=[
                                kind
                                for kind, count in block["measurement_phase"][
                                    "error_kinds"
                                ].items()
                                for _ in range(count)
                            ],
                            samples=block["measurement_phase"].get(
                                "ttfb_samples_ms", []
                            ),
                            wall_seconds=block["measurement_phase"]["wall_seconds"],
                        )
                        for block in blocks
                    ]
                )
                summary["block_variation"] = block_variation(blocks)
                summary["blocks"] = blocks
                summaries[mode] = summary
            scenario_results[scenario.name] = {
                "chunk_mode": scenario.chunk_mode,
                "concurrency": scenario.concurrency,
                "disabled": summaries["disabled"],
                "enabled": summaries["enabled"],
                "comparison": assess_scenario(
                    summaries["disabled"],
                    summaries["enabled"],
                    required_samples=args.measured_requests,
                    noise_threshold_ms=args.noise_threshold_ms,
                    spec_complete=spec_complete,
                ),
            }
        stress_scenario = next(
            scenario for scenario in scenarios if scenario.name == "large-c16"
        )
        stress = run_storage_stress(
            scenario=stress_scenario,
            warmup_requests=args.warmup_requests,
            stress_samples=args.storage_stress_samples,
            timeout=args.timeout,
            work_dir=work_dir,
            upstream_port=upstream.server_port,
        )
    finally:
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=2)
    comparisons = [scenario["comparison"] for scenario in scenario_results.values()]
    if not spec_complete:
        verdict = "inconclusive"
    elif any(item["verdict"] == "fail" for item in comparisons):
        verdict = "fail"
    elif all(item["verdict"] == "pass" for item in comparisons):
        verdict = "pass"
    else:
        verdict = "inconclusive"
    return {
        "schema_version": 1,
        "kind": "citadel_obs_wave1_v07_ttfb",
        "started_at_utc": started,
        "finished_at_utc": utc_now(),
        "commit": git_metadata(),
        "environment": environment_metadata(),
        "configuration": {
            "warmup_requests": args.warmup_requests,
            "measured_requests": args.measured_requests,
            "alternating_pairs": args.alternating_pairs,
            "measurement_blocks_total": args.alternating_pairs * 2,
            "storage_stress_samples": args.storage_stress_samples,
            "timeout_seconds": args.timeout,
            "noise_threshold_ms": args.noise_threshold_ms,
            "spec_complete": spec_complete,
            "ttfb_start": "after HTTPConnection.endheaders(body) returns",
            "ttfb_end": "perf_counter_ns at first nonempty HTTPResponse.read result",
            "headers_excluded": True,
            "same_mode_settings": True,
            "authorization_file": str(args.authorization_file),
        },
        "fleet_discovery": fleet,
        "upstream_fixture": {
            "body_sha256": hashlib.sha256(STREAM_BODY).hexdigest(),
            "body_bytes": len(STREAM_BODY),
            "small_chunk_bytes": SMALL_CHUNK_BYTES,
            "large_chunk_bytes": LARGE_CHUNK_BYTES,
            "request_path": UPSTREAM_PATH,
            "upstream_requests": upstream.request_count,
            "mode_counts": dict(upstream.mode_counts),
            "actual_write_size_counts": upstream.write_size_counts,
            "actual_write_size_examples": upstream.write_size_examples,
        },
        "scenarios": scenario_results,
        "storage_stress": stress,
        "memory": {"process_max_rss_bytes": rss_bytes()},
        "verdict": verdict,
    }


def write_outputs(
    result: dict[str, Any],
    *,
    out_json: Path,
    out_report: Path,
    docs_report: Path | None,
) -> None:
    encoded = json.dumps(result, indent=2, sort_keys=True) + "\n"
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(encoded)
    report = render_report(result)
    out_report.parent.mkdir(parents=True, exist_ok=True)
    out_report.write_text(report)
    if docs_report is not None:
        docs_report.parent.mkdir(parents=True, exist_ok=True)
        docs_report.write_text(report)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Keep off/on logging identical and bounded. Queue counters and the raw
    # result retain failure evidence even when logs are quiet.
    logging.basicConfig(level=logging.ERROR, force=True)
    result = run_benchmark(args)
    write_outputs(
        result,
        out_json=args.out_json,
        out_report=args.out_report,
        docs_report=args.docs_report,
    )
    print(
        json.dumps(
            {
                "verdict": result["verdict"],
                "commit": result["commit"],
                "out_json": str(args.out_json),
                "out_report": str(args.out_report),
            },
            sort_keys=True,
        )
    )
    return 0 if result["verdict"] == "pass" else 2 if result["verdict"] == "fail" else 3


if __name__ == "__main__":
    raise SystemExit(main())
