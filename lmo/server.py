from __future__ import annotations

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import IncompleteRead
import functools
import hashlib
import http.client
import contextvars
import logging
import hmac
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Mapping
from urllib.parse import urlencode, urlparse

from .catalog import ModelRecord, discover_catalog
from .live_alias import discover_live_alias
from .auth import AuthCache
from .config import CanaryConfig, Compat, EndpointConfig, LMOConfig, ModelAlias, Policy, is_local_inference_endpoint
from .credential_pool import CredentialOutcome, CredentialPoolRegistry, classify_http_failure
from .decision_api import (
    D1_DECISIONS_PATH,
    DECISION_PROFILES,
    DecisionClientKeys,
    DecisionRequestError,
    decision_profile_for_alias,
    decision_trace_metadata,
    is_typed_decision_record,
    typed_decision_metadata,
    validate_decision_request,
)
from .failover import FailureClass, FailureReason, FailureScope, RoutePlanner, classify_status_failure, derive_capability_requirements
from .failover_circuit import CircuitRegistry
from .failover_policy import PrincipalContext, evaluate_transition, resolve_trusted_principal
from .failover_router import AttemptResult, FailoverRouter, GateDecision, RouterHooks
from .fleet_sync import parse_fleet_sync_config, read_latest_fleet_receipt
from .http_failover import HttpFailoverBoundary, HttpFailoverDecision
from .ram import evaluate_ram_gate, macos_memory_status
from .residency import ensure_ready_in_scope, health_check, is_ollama_record, load_model, records_in_unload_scope, unload_record, unload_scope_key, warm_model
from .state import StateStore
from .usage_ledger import LedgerWriter, RequestLedger, ObservedResponse, current_ledger


TRACE_ID_MAX_BYTES = 128
request_identity: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "citadel_request_identity", default=None
)


class _RawHeaderReader:
    """Observe parser input without losing whitespace to email.parser."""

    def __init__(self, reader: Any) -> None:
        self.reader = reader
        self.lines: list[bytes] = []

    def readline(self, *args: Any) -> bytes:
        line = self.reader.readline(*args)
        self.lines.append(line)
        return line

    def __getattr__(self, name: str) -> Any:
        return getattr(self.reader, name)


def _select_trace_id(lines: list[bytes]) -> tuple[str, str | None]:
    values: list[bytes] = []
    previous_is_trace = False
    for line in lines:
        if line[:1] in (b" ", b"\t"):
            if previous_is_trace:
                values[-1] += b"\n" + line
            continue
        name, sep, value = line.partition(b":")
        previous_is_trace = bool(sep and name.lower() == b"x-citadel-trace-id")
        if previous_is_trace:
            value = value.removesuffix(b"\n").removesuffix(b"\r")
            # One SP belongs to the conventional field delimiter. Any further
            # whitespace belongs to the supplied value and is never stripped.
            values.append(value[1:] if value.startswith(b" ") else value)
    reason = "missing" if not values else "duplicate" if len(values) != 1 else None
    if reason is None:
        value = values[0]
        if not value:
            reason = "empty"
        elif len(value) > TRACE_ID_MAX_BYTES:
            reason = "oversize"
        elif b"," in value:
            reason = "comma"
        elif any(c < 33 or c > 126 for c in value):
            reason = "invalid_character"
        else:
            return value.decode("ascii"), None
    return str(uuid.uuid4()), reason


class _LocalNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _local_http_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalNoRedirect())


# A decision reply carries numbers plus the caller's own question names and
# option keys (at most 32 questions x 64 options); real d1 replies are a few
# hundred bytes. Error bodies are only classified, never forwarded.
DECISION_RESPONSE_MAX_BYTES = 1024 * 1024
DECISION_ERROR_BODY_MAX_BYTES = 64 * 1024


def _decision_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("decision upstream deadline exceeded")
    return remaining


class _DecisionDeadlineReader(io.RawIOBase):
    """Socket reads that share one absolute deadline; dripped bytes cannot renew it."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._raw = sock.makefile("rb", buffering=0)
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        self._sock.settimeout(_decision_remaining(self._deadline))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _DecisionDeadlineSocket:
    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BufferedReader:
        return io.BufferedReader(_DecisionDeadlineReader(self._sock, self._deadline))


class _DecisionDeadlineConnection(http.client.HTTPConnection):
    """Connect, send, status line, headers and body all share one deadline."""

    def __init__(self, *args: Any, deadline: float, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._deadline = deadline

    def connect(self) -> None:
        self.timeout = _decision_remaining(self._deadline)
        super().connect()

    def send(self, data: Any) -> None:
        if self.sock is None:
            self.connect()
        self.sock.settimeout(_decision_remaining(self._deadline))
        super().send(data)

    def response_class(self, sock: Any, *args: Any, **kwargs: Any) -> http.client.HTTPResponse:
        return http.client.HTTPResponse(_DecisionDeadlineSocket(sock, self._deadline), *args, **kwargs)


class _DecisionDeadlineHandler(urllib.request.HTTPHandler):
    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._deadline = deadline

    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(functools.partial(_DecisionDeadlineConnection, deadline=self._deadline), req)


def _decision_http_opener(deadline: float):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalNoRedirect(), _DecisionDeadlineHandler(deadline))


def _read_decision_body(response: Any, limit: int) -> bytes | None:
    """Return the whole body if it fits in ``limit`` bytes, else None."""
    declared = str(response.headers.get("Content-Length") or "").strip()
    if declared.isdigit() and int(declared) > limit:
        return None
    raw = response.read(limit + 1)
    return raw if len(raw) <= limit else None


def _read_local_response(response, deadline: float, *, limit: int | None = None) -> bytes:
    """Read within an absolute budget; keepalive bytes cannot renew it."""
    chunks = []
    size = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("local routing deadline exceeded")
        response.fp.raw._sock.settimeout(remaining)
        chunk = response.read1(min(65536, limit - size + 1) if limit is not None else 65536)
        if time.monotonic() >= deadline:
            raise TimeoutError("local routing deadline exceeded")
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if limit is not None and size > limit:
            raise ValueError("local response exceeds size limit")
        if response.isclosed():
            break
    return b"".join(chunks)


class BodyReadError(Exception):
    def __init__(self, status: int, error_type: str, message: str):
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message


class ProxyAuthenticatedPrincipalResolver:
    """Resolve the one principal established by Citadel's proxy auth gate.

    The client can provide attribution headers for observability, but those
    headers are intentionally not consulted here. Authorization groups are
    process configuration, and the handler marks the request only after the
    configured proxy credential has been validated.
    """

    def __init__(self, authorization_groups: Any = ()) -> None:
        if isinstance(authorization_groups, (str, bytes)):
            raise TypeError("authorization_groups must be an iterable of strings")
        try:
            groups = tuple(authorization_groups)
        except TypeError as exc:
            raise TypeError("authorization_groups must be an iterable of strings") from exc
        if not all(isinstance(group, str) and group.strip() for group in groups):
            raise ValueError("authorization_groups must contain non-empty strings")
        if len({group.strip().lower() for group in groups}) != len(groups):
            raise ValueError("authorization_groups must not contain duplicates")
        self._authorization_groups = frozenset(group.strip() for group in groups)

    def resolve(self, request: Any = None) -> PrincipalContext | None:
        if not bool(getattr(request, "_citadel_proxy_authenticated", False)):
            return None
        return PrincipalContext("citadel-proxy", self._authorization_groups)


def _authorized(header_value: str | None, token: str | None) -> bool:
    if not token:
        return False
    return bool(header_value and hmac.compare_digest(header_value, f"Bearer {token}"))


def _authorized_x_api_key(header_value: str | None, token: str | None) -> bool:
    """Anthropic-native clients authenticate with a bare ``x-api-key`` header
    instead of ``Authorization: Bearer``. Accept the same proxy token on
    either header so ``/v1/messages`` works with unmodified Anthropic SDKs."""
    if not token:
        return False
    return bool(header_value and hmac.compare_digest(header_value, token))


def _auth_token(env_name: str | None) -> tuple[bool, str | None]:
    if not env_name:
        return False, None
    return True, os.environ.get(env_name) or None


def _effective_ram_gate(global_gate: dict[str, float], policy: Policy) -> dict[str, float]:
    gate = dict(global_gate)
    for gate_key, policy_key in (
        ("min_free_gb", "min_free_ram_gb"),
        ("max_swap_used_gb", "max_swap_used_gb"),
        ("max_compressor_gb", "max_compressor_gb"),
    ):
        override = float(getattr(policy, policy_key, 0.0) or 0.0)
        if override > 0:
            gate[gate_key] = override
    return gate


def _auth_error(handler: BaseHTTPRequestHandler, scope: str) -> None:
    _json_response(handler, 401, {"error": {"type": "unauthorized", "scope": scope}})


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None, *, served: bool = False) -> None:
    body = json.dumps(payload, sort_keys=True).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    if headers:
        for key, value in headers.items():
            handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        setattr(handler, "_client_disconnected", True)
        if served:
            ledger = getattr(handler, "_ledger", None)
            if ledger is not None:
                # No complete response reached the client; do not claim served.
                ledger.mark_delivery_failed()
    except Exception:
        if served:
            ledger = getattr(handler, "_ledger", None)
            if ledger is not None:
                ledger.mark_delivery_failed()
        raise
    else:
        # A successful inference JSON write is downstream delivery of the
        # latest dispatched attempt; the request finalizer seals it as served.
        if served:
            ledger = getattr(handler, "_ledger", None)
            if ledger is not None:
                ledger.mark_served()


class _StreamFinalFlushWriter:
    """Report failures from the server's existing final flush without adding one."""

    def __init__(self, writer: Any, observation: Any) -> None:
        self.writer = writer
        self.observation = observation

    def flush(self) -> Any:
        try:
            return self.writer.flush()
        except BaseException as exc:
            self.observation.delivery_error(exc)
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self.writer, name)


class _StreamLifecycle:
    """Observation owner; existing reads and writes remain the execution owner."""

    def __init__(self, handler: Any, adapter: str) -> None:
        from .stream_observability import StreamObserver
        self.handler = handler
        try:
            self.observer = StreamObserver(adapter)
        except Exception:
            self.observer = None
        self._observe_handle = None
        if self.observer is not None:
            try:
                from . import obs_workers
                self._observe_handle = obs_workers.bind(
                    self.observer, 'feed', finish_method='finish', finish_uses_result=True)
            except Exception:
                self._observe_handle = None
        self.upstream = None
        self.sealed = False
        self.degraded = self.observer is None
        # Deferred completion (V07): upstream finalization and the outcome
        # row tail run on the parse worker behind this lifecycle's queued
        # feeds; the handler only waits at the bounded ledger barrier.
        self._upstream_started = False
        self._upstream_ready = threading.Event()
        self._finalized = threading.Event()
        self._tail_lock = threading.Lock()
        self._tail_started = False

    def feed(self, data: bytes) -> None:
        try:
            if self._observe_handle is not None:
                try:
                    self._observe_handle.call(data)
                    return
                except Exception:
                    pass
            self.observer.feed(data)
        except Exception:
            self.degraded = True

    def event(self, event: dict[str, Any]) -> None:
        try:
            self.observer.event(event)
        except Exception:
            self.degraded = True

    def end_upstream(self, reason: str = "eof") -> None:
        if self._upstream_started or self.upstream is not None:
            return
        self._upstream_started = True
        handle = self._observe_handle
        if handle is not None:
            try:
                # Deferred completion (V07): the worker drains this
                # lifecycle's queued feeds, finishes the observer, and
                # records the result in a continuation. The handler never
                # blocks on the parse drain.
                if handle.finish_async((reason,), lambda result: self._accept_upstream(result, reason)):
                    return
                # No task ever reached a worker: this thread is the sole
                # owner of the observer state, so finishing inline is
                # race-free and cheaper than a handoff.
                self._accept_upstream(handle.finish(reason), reason)
                return
            except Exception as exc:
                from .obs_workers import _InlineFallback
                if isinstance(exc, _InlineFallback):
                    # Pool never started; no worker ever touched the
                    # observer, so finishing inline is race-free.
                    self._observe_handle = None
                else:
                    # Worker failed mid-parse: never touch the observer
                    # from this thread; degrade honestly instead.
                    self._accept_upstream(None, reason)
                    return
        try:
            self._accept_upstream(self.observer.finish(reason), reason)
        except Exception:
            self._accept_upstream(None, reason)

    def _accept_upstream(self, result, reason: str) -> None:
        """Record the upstream outcome (worker or caller thread)."""
        try:
            if result is None:
                raise ValueError("observer_unavailable")
            self.upstream = dict(result)
        except Exception:
            self.degraded = True
            self.upstream = {
                "upstream_stream_outcome": "upstream_error" if reason == "upstream_error" else "incomplete",
                "provider_terminal_kind": None,
                "upstream_termination_reason": reason,
                "observation_status": "error",
                "observation_reason": "observer_error",
            }
        logging.getLogger(__name__).info(
            "stream_upstream_finalized outcome=%s terminal=%s termination=%s",
            self.upstream.get("upstream_stream_outcome"),
            self.upstream.get("provider_terminal_kind"),
            self.upstream.get("upstream_termination_reason"),
        )
        if self.degraded:
            self.upstream.update(observation_status="error", observation_reason="observer_error")
            if self.upstream["upstream_stream_outcome"] in ("completed", "truncated"):
                self.upstream["upstream_stream_outcome"] = "incomplete"
        self._upstream_ready.set()

    def upstream_now(self, timeout: float = 5e-3):
        """Bounded wait for deferred upstream evidence (error paths only).

        Reader/send failure classification consumes the upstream outcome
        synchronously; with deferred completion that evidence lands on the
        parse worker, so consumers wait briefly instead of classifying on
        a stale None. Off the first-byte path by construction.
        """
        if self.upstream is None and self._upstream_started:
            try:
                self._upstream_ready.wait(timeout)
            except Exception:
                pass
        return self.upstream

    def delivery_error(self, exc: BaseException, *, reader_failure: bool = False) -> None:
        if reader_failure:
            self.finish("incomplete", "upstream_interrupted")
        elif isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            self.finish("client_closed", "client_closed")
        elif isinstance(exc, Exception):
            self.finish("failed", "send_error")
        else:
            self.finish("incomplete", "cancelled")

    def finish(self, downstream: str, reason: str) -> None:
        if self.sealed:
            return
        self.sealed = True
        self.end_upstream("client_closed" if downstream == "client_closed" else "cancelled")
        # Capture the handler context NOW, on the handler thread: the
        # deferred tail runs after handle_one_request's finally has reset
        # these attributes to None (V07 deferred completion).
        ledger = getattr(self.handler, "_ledger", None)
        store = getattr(getattr(self.handler, "server", None), "store", None)
        identity = getattr(self.handler, "_boundary_identity", None)
        trace = dict(getattr(self.handler, "_stream_trace", {}) or {})
        ordinal_hint = getattr(self.handler, "_stream_attempt_ordinal", 1)
        handle = self._observe_handle
        if ledger is not None:
            # Take the finalize-gate ref BEFORE enqueueing: a fast worker
            # must never observe a negative ref count (V07).
            ledger.begin_async_observation()
        # Deferred completion (V07): the tail (row construction + ledger
        # attach/admit) runs on the parse worker AFTER this lifecycle's
        # queued finalization, same queue FIFO. The handler never blocks;
        # the ledger seals when the LAST async observation completes.
        if handle is not None and handle.run_async(
                lambda: self._finish_tail(downstream, reason, ledger, store, identity, trace, ordinal_hint)):
            return
        # Inline tail (no pool): _finish_tail's finally releases the ref.
        self._finish_tail(downstream, reason, ledger, store, identity, trace, ordinal_hint)

    def wait_finalized(self, timeout: float = 5e-3) -> bool:
        """Bounded barrier for the deferred tail (never raises)."""
        try:
            return self._finalized.wait(timeout)
        except Exception:
            return False

    def _finish_tail(self, downstream: str, reason: str, ledger=None, store=None,
                     identity=None, trace=None, ordinal_hint: int = 1) -> None:
        """Persist the stream-outcome row exactly once (worker or caller)."""
        with self._tail_lock:
            if self._tail_started:
                return
            self._tail_started = True
        try:
            try:
                from datetime import datetime, timezone
                if self.upstream is None:
                    # Upstream finalization produced no evidence (worker
                    # failure or barrier timeout): persist an honest
                    # degraded row so every finalized request keeps
                    # exactly one outcome row.
                    self._accept_upstream(None, "client_closed" if downstream == "client_closed" else reason)
                if ledger is not None:
                    native = ledger.serving_stream_evidence()
                    if native is not None:
                        self.upstream.update({key: value for key, value in native.items() if value is not None})
                    ledger.attach_stream_evidence(self.upstream)
                public, instance = identity if identity is not None else (None, None)
                trace = trace or {}
                serving_ordinal = ledger.serving_attempt_ordinal() if ledger is not None else None
                row = {
                    "request_instance_id": instance,
                    "correlation_id": public,
                    "trace_id": trace.get("trace_id"),
                    "attempt_ordinal": serving_ordinal or max(1, ordinal_hint or 1),
                    **self.upstream,
                    "downstream_stream_outcome": downstream,
                    "downstream_termination_reason": reason,
                    "finalized_at_utc": datetime.now(timezone.utc).isoformat(),
                    "record_schema_version": 1,
                }
                if ledger is not None and ledger.attach_stream_summary(row):
                    return
                if store is not None:
                    store.admit_stream_outcome(row)
            except Exception:
                logging.getLogger(__name__).warning("stream_outcome_admission_failed")
            finally:
                # Deferred-completion finalize gate (V07): this tail is one
                # async observation participant; release its ref wherever
                # the tail exits (attach-return included).
                if ledger is not None:
                    ledger.observation_complete()
        finally:
            self._finalized.set()


def _stream_lifecycle(handler: Any, adapter: str) -> _StreamLifecycle | None:
    if not getattr(getattr(handler.server, "config", None), "observability_wave1_enabled", False):
        return None
    try:
        return _StreamLifecycle(handler, adapter)
    except Exception:
        logging.getLogger(__name__).warning("stream_observer_initialization_failed")
        return None


def _sse_response(handler: "BaseHTTPRequestHandler", events: list[dict[str, Any]], headers: dict[str, str] | None = None) -> None:
    """Write OpenAI chat-completions SSE events and a final [DONE] frame.

    Citadel uses this for ``/v1/chat/completions`` requests that arrive with
    ``stream=true`` but whose upstream (e.g. openai-responses) is being
    driven non-streaming internally. The non-streaming response is
    converted to a single content chunk + a stop chunk, which is enough
    for OpenAI-compatible clients (and Hermes) to read it as a normal
    chat-completion stream.
    """
    observation = _stream_lifecycle(handler, "unknown-v1")
    if observation:
        # These paths intentionally execute a nonstream upstream request.
        # Its successful JSON reader boundary is explicit, not an SSE marker.
        observation.upstream = {
            "upstream_stream_outcome": "completed",
            "provider_terminal_kind": None,
            "upstream_termination_reason": "nonstream_reader_completed",
            "observation_status": "complete",
            "observation_reason": None,
        }
    body = b"".join(
        (b"data: " + json.dumps(ev, sort_keys=True).encode() + b"\n\n")
        for ev in events
    ) + b"data: [DONE]\n\n"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("X-Accel-Buffering", "no")
    if headers:
        for key, value in headers.items():
            handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(body)))
    try:
        handler.end_headers()
    except BaseException as exc:
        if observation:
            observation.delivery_error(exc)
        raise
    ledger = getattr(handler, "_ledger", None)
    if ledger is not None:
        ledger.mark_served()
    try:
        handler.wfile.write(body)
        handler.wfile.flush()
        if ledger is not None:
            ledger.downstream_finished('completed')
    except (BrokenPipeError, ConnectionResetError):
        # Client disconnected mid-stream. The response is already past the
        # end_headers boundary so the request side is satisfied; mark the
        # handler so the trace-update `finally` block can downgrade the
        # error to a non-failure status.
        setattr(handler, "_client_disconnected", True)
        if observation:
            observation.finish("client_closed", "client_closed")
        if ledger is not None:
            ledger.downstream_finished("client_closed", "disconnect")
    except BaseException as exc:
        if observation:
            observation.delivery_error(exc)
        raise
    else:
        if observation:
            observation.finish("completed", "final_send_completed")


def _sse_stream_response(
    handler: "BaseHTTPRequestHandler",
    events: Any,
    headers: dict[str, str] | None = None,
    *,
    trace_payload_hashes: bool = False,
) -> dict[str, str]:
    """Relay generated OpenAI SSE events without buffering the stream.

    The iterator is deliberately owned by the caller, which closes it in a
    ``finally`` block after this function returns or raises. A normal
    iterator exhaustion is the terminal boundary: only then is ``[DONE]``
    emitted. If the client disconnects, stop writing and let the caller
    close/cancel the accepted upstream turn.
    """
    # Pull and encode the first event before committing HTTP headers. This
    # preserves the legacy structured HTTP error when an accepted turn fails
    # before producing output, while still forwarding that first event as
    # soon as it is available.
    observation = _stream_lifecycle(handler, "codex-generated-chat-v1")
    iterator = iter(events)
    empty = object()
    try:
        first_event = next(iterator)
    except StopIteration:
        first_event = empty
    except BaseException as exc:
        if observation:
            # No 2xx downstream stream is committed yet: finalize upstream
            # evidence only; its attempt ledger belongs to the G4 owner.
            observation.end_upstream("upstream_error" if isinstance(exc, Exception) else "cancelled")
        raise
    first_wire = None if first_event is empty else json.dumps(first_event, sort_keys=True).encode()
    first_canonical = (
        None
        if first_event is empty
        else json.dumps(first_event, sort_keys=True, separators=(",", ":"), default=str).encode()
    )

    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Accel-Buffering", "no")
    if headers:
        for key, value in headers.items():
            handler.send_header(key, value)
    # Do not send Content-Length: the HTTP/1.0 connection close delimits the
    # response, allowing the first event to reach the client immediately.
    try:
        handler.end_headers()
    except BaseException as exc:
        if observation:
            observation.delivery_error(exc)
        raise
    ledger = getattr(handler, "_ledger", None)
    if ledger is not None:
        ledger.mark_served()

    def observed_events():
        try:
            yield from iterator
        except BaseException as exc:
            if observation:
                observation.end_upstream("upstream_error" if isinstance(exc, Exception) else "cancelled")
            raise
        else:
            if observation:
                observation.end_upstream()

    digest = hashlib.sha256() if trace_payload_hashes else None
    if digest is not None:
        digest.update(b"[")
    has_event = False
    try:
        if first_event is not empty:
            if digest is not None:
                digest.update(first_canonical)
            try:
                handler.wfile.write(b"data: " + first_wire + b"\n\n")
                handler.wfile.flush()
            finally:
                if observation:
                    observation.event(first_event)
            has_event = True
        for event in observed_events():
            wire_event = json.dumps(event, sort_keys=True).encode()
            if digest is not None:
                if has_event:
                    digest.update(b",")
                digest.update(json.dumps(event, sort_keys=True, separators=(",", ":"), default=str).encode())
            try:
                handler.wfile.write(b"data: " + wire_event + b"\n\n")
                handler.wfile.flush()
            finally:
                if observation:
                    observation.event(event)
            has_event = True
        if digest is not None:
            digest.update(b"]")
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()
        if ledger is not None:
            ledger.downstream_finished('completed')
    except (BrokenPipeError, ConnectionResetError) as exc:
        setattr(handler, "_client_disconnected", True)
        if observation:
            observation.delivery_error(exc, reader_failure=bool(observation.upstream_now() and observation.upstream_now()["upstream_termination_reason"] == "upstream_error"))
        if ledger is not None:
            ledger.downstream_finished("client_closed", "disconnect")
        return {}
    except BaseException as exc:
        if observation:
            observation.delivery_error(exc, reader_failure=bool(observation.upstream_now() and observation.upstream_now()["upstream_termination_reason"] in ("upstream_error", "cancelled")))
        raise
    else:
        if observation:
            observation.finish("completed", "final_send_completed")
    if digest is None:
        return {}
    return {"response_hash": digest.hexdigest()}


def _relay_stream_response(handler: "BaseHTTPRequestHandler", upstream: Any, headers: dict[str, str] | None = None) -> None:
    """Relay upstream SSE unchanged, observing reader and sender separately."""
    status = getattr(upstream, "status", 200)
    adapter = "anthropic-messages-v1" if handler.path.split("?", 1)[0] == "/v1/messages" else "openai-responses-v1"
    observation = _stream_lifecycle(handler, adapter) if 200 <= status < 300 else None
    handler.send_response(status)
    handler.send_header("Content-Type", upstream.headers.get("Content-Type", "text/event-stream; charset=utf-8"))
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Accel-Buffering", "no")
    if headers:
        for key, value in headers.items():
            handler.send_header(key, value)
    try:
        handler.end_headers()
    except BaseException as exc:
        if observation:
            observation.delivery_error(exc)
        raise
    ledger = getattr(handler, "_ledger", None)
    if ledger is not None:
        ledger.mark_served()
    try:
        while True:
            try:
                chunk = upstream.read(4096)
            except BaseException as exc:
                if observation:
                    observation.end_upstream("upstream_error" if isinstance(exc, Exception) else "cancelled")
                raise
            if not chunk:
                if observation:
                    observation.end_upstream()
                if ledger is not None:
                    ledger.downstream_finished('completed')
                break
            # Observe after the existing send: parsing never delays forwarding.
            try:
                handler.wfile.write(chunk)
                handler.wfile.flush()
            finally:
                if observation:
                    observation.feed(chunk)
    except (BrokenPipeError, ConnectionResetError) as exc:
        setattr(handler, "_client_disconnected", True)
        if observation:
            # A reader-side reset is an upstream error, even though the legacy
            # handler treats either side's reset as a benign disconnect.
            observation.delivery_error(exc, reader_failure=bool(observation.upstream_now() and observation.upstream_now()["upstream_termination_reason"] == "upstream_error"))
        if ledger is not None:
            ledger.downstream_finished("client_closed", "disconnect")
    except BaseException as exc:
        if observation:
            observation.delivery_error(exc, reader_failure=bool(observation.upstream_now() and observation.upstream_now()["upstream_termination_reason"] in ("upstream_error", "cancelled")))
        raise
    else:
        if observation:
            observation.finish("completed", "final_send_completed")


def _html_response(handler: BaseHTTPRequestHandler, status: int, body: str) -> None:
    data = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _dashboard_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Citadel</title>
<style>
:root{color-scheme:dark;--bg:#0b0d12;--panel:#121620;--panel2:#181d2a;--text:#edf2ff;--muted:#8e99b4;--ok:#35d08f;--bad:#ff6b6b;--warn:#ffd166;--line:#263047;--accent:#7aa2ff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at top left,#1a2440 0,#0b0d12 32rem);font:14px/1.45 ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:var(--text)}main{max-width:1180px;margin:0 auto;padding:32px 20px 48px}.hero{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;margin-bottom:22px}h1{font-size:34px;margin:0;letter-spacing:-.04em}.sub{color:var(--muted);margin-top:6px}.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}.card{background:linear-gradient(180deg,var(--panel),#0f131c);border:1px solid var(--line);border-radius:18px;padding:18px;box-shadow:0 20px 70px rgba(0,0,0,.22)}.wide{grid-column:span 2}.full{grid-column:1/-1}.label{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.08em}.value{font-size:28px;font-weight:700;margin-top:8px}.chip{display:inline-flex;align-items:center;gap:7px;border:1px solid var(--line);border-radius:999px;padding:6px 10px;background:var(--panel2);color:var(--muted)}.dot{width:9px;height:9px;border-radius:999px;background:var(--warn)}.ok .dot{background:var(--ok)}.bad .dot{background:var(--bad)}table{width:100%;border-collapse:collapse;margin-top:10px}th,td{text-align:left;border-bottom:1px solid var(--line);padding:10px 8px;vertical-align:top}th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.06em}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#cbd5ff}.muted{color:var(--muted)}button{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:10px;padding:8px 12px;cursor:pointer}button:hover{border-color:var(--accent)}@media(max-width:850px){.grid{grid-template-columns:1fr}.wide{grid-column:auto}.hero{display:block}}
</style>
</head>
<body><main>
<div class="hero"><div><h1>Citadel</h1><div class="sub">Central model gateway · fleet sync · health receipts</div></div><button onclick="load()">Refresh</button></div>
<section class="grid">
  <div class="card"><div class="label">Service</div><div id="service" class="value">—</div><div id="serviceSub" class="sub">Loading</div></div>
  <div class="card"><div class="label">Catalog</div><div id="catalog" class="value">—</div><div class="sub">routeable models</div></div>
  <div class="card"><div class="label">Fleet sync</div><div id="fleet" class="value">—</div><div id="fleetSub" class="sub">No receipt yet</div></div>
  <div class="card"><div class="label">RAM gate</div><div id="ram" class="value">—</div><div id="ramSub" class="sub">—</div></div>
  <div class="card wide"><div class="label">Fleet targets</div><table><thead><tr><th>Target</th><th>Kind</th><th>Status</th><th>Models</th></tr></thead><tbody id="targets"><tr><td class="muted" colspan="4">Loading</td></tr></tbody></table></div>
  <div class="card wide"><div class="label">Recent events</div><table><thead><tr><th>Event</th><th>Detail</th></tr></thead><tbody id="events"><tr><td class="muted" colspan="2">Loading</td></tr></tbody></table></div>
</section>
</main>
<script>
const chip=(ok,text)=>`<span class="chip ${ok===true?'ok':ok===false?'bad':''}"><span class="dot"></span>${text}</span>`;
async function load(){
const [s,f,w]=await Promise.all([fetch('/admin/status').then(r=>r.json()),fetch('/admin/fleet-sync').then(r=>r.json()),fetch('/admin/who').then(r=>r.json())]);
 document.getElementById('service').innerHTML=chip(s.ok,'Live');
 document.getElementById('serviceSub').textContent=s.host||'enterprise';
 document.getElementById('catalog').textContent=s.catalog_count ?? '—';
 const mem=s.memory||{}; document.getElementById('ram').innerHTML=chip(s.ram_gate?.ok, s.ram_gate?.ok?'OK':'Check');
 document.getElementById('ramSub').textContent=`free ${mem.free_gb ?? '?'}GB · swap ${mem.swap_used_gb ?? '?'}GB`;
 const latest=f.latest; document.getElementById('fleet').innerHTML=latest?chip(latest.ok, latest.ok?'OK':'Issue'):'—';
 document.getElementById('fleetSub').textContent=latest?`${latest.timestamp} · ${latest.model_count||0} models`:'No sync receipt';
 const targets=(latest&&latest.targets)||[]; document.getElementById('targets').innerHTML=targets.length?targets.map(t=>`<tr><td class="mono">${t.id}</td><td>${t.kind}</td><td>${chip(t.ok,t.ok?'synced':'failed')}</td><td>${(t.files||[])[0]?.model_count ?? '—'}</td></tr>`).join(''):'<tr><td class="muted" colspan="4">No targets in latest receipt</td></tr>';
 const active=Object.entries(w.active_by_caller||{}); document.getElementById('events').innerHTML=active.length?active.map(([caller,count])=>`<tr><td class="mono">${caller}</td><td>${count} active</td></tr>`).join(''):(s.recent_events||[]).slice(0,8).map(e=>`<tr><td class="mono">${e.event_type||e.type||'event'}</td><td class="muted">${JSON.stringify(e.payload||e).slice(0,140)}</td></tr>`).join('')||'<tr><td class="muted" colspan="2">No events</td></tr>';
}
load().catch(e=>{document.getElementById('service').innerHTML=chip(false,'Error');document.getElementById('serviceSub').textContent=e.message});
</script>
</body></html>"""


def _model_metadata(record: dict[str, Any], *, max_concurrent_requests: int | None = None) -> dict[str, Any]:
    active_requests = int(record.get("active_requests", 0) or 0)
    available_concurrency = None
    if max_concurrent_requests is not None:
        available_concurrency = max(0, int(max_concurrent_requests) - active_requests)
    recommended_max_tokens = _recommended_max_tokens(record)
    recommended_reasoning_effort = _recommended_reasoning_effort(record)
    metadata = {
        "configured": record.get("configured"),
        "routeable": record.get("routeable"),
        "loaded": record.get("loaded"),
        "healthy": record.get("healthy"),
        "runtime_state": record.get("state"),
        "active_requests": active_requests,
        "max_concurrent_requests": max_concurrent_requests,
        "available_concurrency": available_concurrency,
        "last_used_at": record.get("last_used_at"),
        "benchmark_eligible": record.get("benchmark_eligible"),
        "registry_exposed": record.get("expose_to_openclaw"),
        "provider": record.get("provider"),
        "context_window": record.get("context_window"),
        "max_output_tokens": record.get("max_output_tokens"),
        "recommended_max_tokens": recommended_max_tokens,
        "recommended_reasoning_effort": recommended_reasoning_effort,
        "context_source": record.get("context_source"),
        "max_output_source": record.get("max_output_source"),
    }
    if _record_supports_reasoning(record):
        metadata["reasoning"] = True
        metadata["thinkingLevelMap"] = _thinking_level_map_for_record(record)
        metadata["supported_reasoning_efforts"] = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
    explicit_metadata = record.get("metadata")
    if isinstance(explicit_metadata, dict):
        metadata.update(explicit_metadata)
    capabilities = record.get("capabilities")
    if isinstance(capabilities, dict):
        metadata["capabilities"] = dict(capabilities)
    return metadata


def _record_supports_reasoning(record: dict[str, Any] | None) -> bool:
    if not record:
        return False
    provider = str(record.get("provider") or "")
    model_id = str(record.get("id") or "")
    route_model = str(record.get("route_model") or "")
    if provider == "openai-codex" and route_model.startswith("gpt-5"):
        return True
    if provider in {"azure-openai-responses", "openai-responses", "openai"} and (route_model.startswith("gpt-5") or model_id.endswith("/gpt-5.5")):
        return True
    return provider == "anthropic" and route_model in {"claude-opus-4-8", "claude-opus-4-6", "claude-sonnet-4-6"}


def _thinking_level_map_for_record(record: dict[str, Any] | None) -> dict[str, Any]:
    return {"off": None, "minimal": "minimal", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}


def _recommended_reasoning_effort(record: dict[str, Any] | None) -> str:
    if not record or not _record_supports_reasoning(record):
        return ""
    provider = str(record.get("provider") or "")
    route_model = str(record.get("route_model") or "")
    if (provider in {"azure-openai-responses", "openai-responses", "openai"}) and route_model.startswith("gpt-5"):
        return "medium"
    return ""


def _recommended_max_tokens(record: dict[str, Any] | None, policy: Policy | None = None) -> int | None:
    if not record:
        return None
    max_output = record.get("max_output_tokens")
    try:
        max_output_int = int(max_output or 0)
    except Exception:
        max_output_int = 0
    if policy and policy.default_max_tokens:
        return min(int(policy.default_max_tokens), max_output_int or int(policy.default_max_tokens))
    if max_output_int <= 0:
        return None
    if _record_supports_reasoning(record) or str(record.get("id") or "").lower().find("glm") >= 0 or str(record.get("route_model") or "").lower().find("glm") >= 0:
        return min(max(4096, int(max_output_int * 0.5)), 16384, max_output_int)
    return min(4096, max_output_int)


def _apply_policy_token_defaults(body: dict[str, Any], record: dict[str, Any], policy: Policy) -> tuple[dict[str, Any], list[str]]:
    """Apply safe token defaults and warnings before provider translation.

    Citadel keeps caller-provided caps authoritative, but if a caller omits
    max_tokens entirely it now uses route metadata/policy to avoid silently
    starving reasoning models. Low explicit caps are not overwritten; they are
    annotated so clients and traces can see the risk.
    """
    out = dict(body)
    warnings: list[str] = []
    recommended = _recommended_max_tokens(record, policy)
    max_output = record.get("max_output_tokens")
    effort = _reasoning_effort_from_chat_body(body)
    requested_raw = out.get("max_tokens") or out.get("max_output_tokens")
    if requested_raw is None and recommended:
        out["max_tokens"] = int(recommended)
        warnings.append(f"applied_default_max_tokens={recommended}")
    else:
        try:
            requested = int(requested_raw or 0)
        except Exception:
            requested = 0
        minimum = 0
        if policy and policy.min_reasoning_max_tokens and effort:
            minimum = int(policy.min_reasoning_max_tokens.get(effort) or policy.min_reasoning_max_tokens.get("default") or 0)
        elif effort in {"high", "xhigh", "max"}:
            minimum = 8192 if effort == "high" else 16384
        elif effort in {"medium"}:
            minimum = 4096
        if requested and minimum and requested < minimum:
            warnings.append(f"low_reasoning_headroom requested={requested} recommended_min={minimum} effort={effort}")
        if requested and max_output:
            try:
                max_output_int = int(max_output)
                if max_output_int and requested > max_output_int:
                    # Clamp instead of just warning — otherwise the upstream
                    # silently drops the request or returns truncated output.
                    out["max_tokens"] = max_output_int
                    warnings.append(
                        f"clamped_max_tokens requested={requested} route_max={max_output_int}"
                    )
            except Exception:
                pass
    return out, warnings


def _apply_reasoning_fields(obj: dict[str, Any], record: dict[str, Any] | None) -> dict[str, Any]:
    if _record_supports_reasoning(record):
        obj["reasoning"] = True
        obj["thinkingLevelMap"] = _thinking_level_map_for_record(record)
        obj["compat"] = {"supportsReasoningEffort": True}
        recommended_effort = _recommended_reasoning_effort(record)
        if recommended_effort:
            obj["recommended_reasoning_effort"] = recommended_effort
    return obj


def _model_object(record: dict[str, Any], *, max_concurrent_requests: int | None = None) -> dict[str, Any]:
    metadata = _model_metadata(record, max_concurrent_requests=max_concurrent_requests)
    obj = {
        "id": record["id"],
        "object": "model",
        "owned_by": record["provider"],
        "context_window": record.get("context_window"),
        "contextWindow": record.get("context_window"),
        "max_output_tokens": record.get("max_output_tokens"),
        "maxTokens": record.get("max_output_tokens"),
        "recommended_max_tokens": _recommended_max_tokens(record),
        "recommended_reasoning_effort": _recommended_reasoning_effort(record),
        "max_concurrent_requests": max_concurrent_requests,
        "available_concurrency": metadata.get("available_concurrency"),
        "metadata": metadata,
    }
    if isinstance(record.get("capabilities"), dict):
        obj["capabilities"] = dict(record["capabilities"])
    if isinstance(record.get("metadata"), dict) and isinstance(record["metadata"].get("typed_decision"), dict):
        obj["typed_decision"] = dict(record["metadata"]["typed_decision"])
    return _apply_reasoning_fields(obj, record)


def _alias_model_object(alias: ModelAlias, target: dict[str, Any] | None, *, max_concurrent_requests: int | None = None) -> dict[str, Any]:
    active_requests = int((target or {}).get("active_requests", 0) or 0)
    available_concurrency = None
    if max_concurrent_requests is not None:
        available_concurrency = max(0, int(max_concurrent_requests) - active_requests)
    recommended_max_tokens = _recommended_max_tokens(target)
    recommended_reasoning_effort = _recommended_reasoning_effort(target)
    metadata = {
        "alias": True,
        "target": alias.target,
        "target_routeable": bool(target and target.get("routeable")),
        "endpoint": target.get("endpoint") if target else None,
        "upstream_model": target.get("route_model") if target else None,
        "capacity_source": target.get("capacity_source") if target else None,
        "description": alias.description,
        "fail_closed": alias.fail_closed,
        "provider": target.get("provider") if target else None,
        "runtime_state": target.get("state") if target else None,
        "healthy": target.get("healthy") if target else False,
        "active_requests": active_requests,
        "max_concurrent_requests": max_concurrent_requests,
        "available_concurrency": available_concurrency,
        "recommended_max_tokens": recommended_max_tokens,
        "recommended_reasoning_effort": recommended_reasoning_effort,
    }
    if _record_supports_reasoning(target):
        metadata["reasoning"] = True
        metadata["thinkingLevelMap"] = _thinking_level_map_for_record(target)
        metadata["supported_reasoning_efforts"] = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
    explicit_metadata = (target or {}).get("metadata")
    if isinstance(explicit_metadata, dict):
        metadata.update(explicit_metadata)
    capabilities = (target or {}).get("capabilities")
    if isinstance(capabilities, dict):
        metadata["capabilities"] = dict(capabilities)
    obj = {
        "id": alias.id,
        "object": "model",
        "owned_by": "citadel-alias",
        "context_window": target.get("context_window") if target else None,
        "contextWindow": target.get("context_window") if target else None,
        "max_output_tokens": target.get("max_output_tokens") if target else None,
        "maxTokens": target.get("max_output_tokens") if target else None,
        "recommended_max_tokens": _recommended_max_tokens(target),
        "recommended_reasoning_effort": _recommended_reasoning_effort(target),
        "max_concurrent_requests": max_concurrent_requests,
        "available_concurrency": available_concurrency,
        "metadata": metadata,
    }
    if isinstance(capabilities, dict):
        obj["capabilities"] = dict(capabilities)
    if isinstance(explicit_metadata, dict) and isinstance(explicit_metadata.get("typed_decision"), dict):
        obj["typed_decision"] = dict(explicit_metadata["typed_decision"])
    return _apply_reasoning_fields(obj, target)


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _usage_from_response(payload: dict[str, Any] | None) -> dict[str, Any]:
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return usage if isinstance(usage, dict) else {}


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in {"text", "input_text", None} and part.get("text") is not None:
                    parts.append(str(part.get("text")))
                elif part.get("content") is not None:
                    parts.append(str(part.get("content")))
            elif part is not None:
                parts.append(str(part))
        return "\n".join(parts)
    return "" if content is None else str(content)


def _chat_text(body: dict[str, Any]) -> str:
    chunks = []
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            role = message.get("role") or "user"
            text = _message_text(message.get("content"))
            if text:
                chunks.append(f"{role}: {text}")
    return "\n".join(chunks)


def _openai_chat_response(record: dict[str, Any], content: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": f"citadel-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": record["route_model"],
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": usage or {},
    }


def _normalize_responses_usage(usage: dict[str, Any]) -> dict[str, Any]:
    """Map Responses-API usage keys to chat-completions keys.

    Responses reports ``input_tokens``/``output_tokens``; OpenAI-compatible
    chat clients expect ``prompt_tokens``/``completion_tokens``.
    """
    if not usage:
        return {}
    normalized = dict(usage)
    if "prompt_tokens" not in normalized and "input_tokens" in normalized:
        normalized["prompt_tokens"] = normalized["input_tokens"]
    if "completion_tokens" not in normalized and "output_tokens" in normalized:
        normalized["completion_tokens"] = normalized["output_tokens"]
    if "total_tokens" not in normalized:
        prompt = normalized.get("prompt_tokens")
        completion = normalized.get("completion_tokens")
        if isinstance(prompt, (int, float)) and isinstance(completion, (int, float)):
            normalized["total_tokens"] = int(prompt) + int(completion)
    return normalized


def _extract_responses_result(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Extract (text, tool_calls) from a Responses-API payload.

    Citadel drives the Responses API non-streaming internally and converts
    the result back to chat-completion shape. The Responses API separates
    text (``type=message``) and function calls (``type=function_call``) into
    distinct output items, while chat-completions packs them into a single
    assistant ``message`` with optional ``tool_calls``. This helper bridges
    the two shapes.
    """
    if isinstance(payload.get("output_text"), str) and not payload.get("output"):
        return payload["output_text"], []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for idx, item in enumerate(payload.get("output") or []):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind in {"message", None} or (kind and "message" in str(kind)):
            for part in item.get("content") or []:
                if isinstance(part, dict):
                    text = part.get("text") or part.get("output_text")
                    if text:
                        text_parts.append(str(text))
        elif kind == "function_call":
            name = item.get("name") or ""
            raw_args = item.get("arguments")
            if not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args) if raw_args is not None else "{}"
            call_id = item.get("call_id") or item.get("id") or f"call_{idx}"
            tool_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": raw_args},
                }
            )
    return "".join(text_parts), tool_calls


def _extract_responses_text(payload: dict[str, Any]) -> str:
    """Backwards-compatible text-only helper. New code should prefer
    ``_extract_responses_result``."""
    text, _ = _extract_responses_result(payload)
    return text


def _extract_google_text(payload: dict[str, Any]) -> str:
    texts: list[str] = []
    for cand in payload.get("candidates") or []:
        content = cand.get("content") if isinstance(cand, dict) else None
        for part in (content or {}).get("parts") or []:
            if isinstance(part, dict) and part.get("text") is not None:
                texts.append(str(part.get("text")))
    return "".join(texts)


def _extract_google_audio(payload: dict[str, Any]) -> dict[str, str] | None:
    """Return an OpenAI-style audio object from Gemini inlineData parts, if any."""
    inline = None
    for cand in payload.get("candidates") or []:
        content = cand.get("content") if isinstance(cand, dict) else None
        for part in (content or {}).get("parts") or []:
            data = part.get("inlineData") or part.get("inline_data")
            if isinstance(data, dict) and data.get("data"):
                inline = data
    if not inline:
        return None
    mime = str(inline.get("mimeType") or "audio/mpeg")
    return {
        "id": f"citadel-audio-{int(time.time() * 1000)}",
        "format": "wav" if "wav" in mime else "mp3",
        "b64_json": str(inline["data"]),
    }


def _extract_anthropic_text(payload: dict[str, Any]) -> str:
    texts: list[str] = []
    for part in payload.get("content") or []:
        if isinstance(part, dict) and part.get("text") is not None:
            texts.append(str(part.get("text")))
    return "".join(texts)


def _extract_anthropic_result(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    """Convert an Anthropic Messages response to OpenAI chat-completion pieces."""
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for idx, part in enumerate(payload.get("content") or []):
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text") is not None:
            texts.append(str(part.get("text")))
        elif part.get("type") == "tool_use":
            raw_args = part.get("input")
            if not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args if raw_args is not None else {})
            tool_calls.append(
                {
                    "id": part.get("id") or f"toolu_{idx}",
                    "type": "function",
                    "function": {"name": part.get("name") or "", "arguments": raw_args},
                }
            )
    stop_reason = str(payload.get("stop_reason") or "")
    finish_reason = "tool_calls" if tool_calls or stop_reason == "tool_use" else "stop"
    return "".join(texts), tool_calls, finish_reason


def _anthropic_content_from_chat_content(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in {"text", "input_text", None} and part.get("text") is not None:
                    parts.append({"type": "text", "text": str(part.get("text"))})
                elif part.get("content") is not None:
                    parts.append({"type": "text", "text": str(part.get("content"))})
            elif part is not None:
                parts.append({"type": "text", "text": str(part)})
        return parts or ""
    return _message_text(content)


def _anthropic_tools_from_chat_body(body: dict[str, Any]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name") if isinstance(fn, dict) else None
        if not isinstance(name, str) or not name:
            continue
        item: dict[str, Any] = {
            "name": name,
            "input_schema": fn.get("parameters") or fn.get("input_schema") or {"type": "object", "properties": {}},
        }
        if fn.get("description") is not None:
            item["description"] = str(fn.get("description"))
        tools.append(item)
    return tools


def _anthropic_tool_choice_from_chat_body(body: dict[str, Any]) -> dict[str, Any] | None:
    choice = body.get("tool_choice")
    if choice is None:
        return None
    if isinstance(choice, str):
        if choice in {"auto", "none"}:
            return {"type": choice}
        if choice in {"required", "any"}:
            return {"type": "any"}
        return None
    if isinstance(choice, dict):
        if choice.get("type") == "function" and isinstance(choice.get("function"), dict):
            name = choice["function"].get("name")
            if isinstance(name, str) and name:
                return {"type": "tool", "name": name}
        if choice.get("type") in {"auto", "any", "none"}:
            return {"type": choice.get("type")}
        if choice.get("type") == "tool" and isinstance(choice.get("name"), str):
            return {"type": "tool", "name": choice.get("name")}
    return None


def _reasoning_effort_from_chat_body(body: dict[str, Any]) -> str | None:
    raw = body.get("reasoning")
    if isinstance(raw, dict):
        enabled = raw.get("enabled")
        effort = raw.get("effort") or raw.get("reasoning_effort")
        if enabled is False or effort == "off":
            return None
        return str(effort) if effort else None
    effort = body.get("reasoning_effort") or body.get("reasoningEffort") or body.get("thinking") or body.get("thought_level")
    if isinstance(effort, str) and effort and effort != "off":
        return effort
    return None


def _reasoning_payload_from_chat_body(body: dict[str, Any]) -> dict[str, Any] | None:
    effort = _reasoning_effort_from_chat_body(body)
    if effort:
        return {"effort": effort, "summary": body.get("reasoning_summary") or body.get("reasoningSummary") or "auto"}
    return None


def _anthropic_reasoning_fields_from_chat_body(body: dict[str, Any]) -> dict[str, Any]:
    effort = _reasoning_effort_from_chat_body(body)
    if not effort:
        return {}
    effort_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}
    return {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort_map.get(effort, effort)}}


# Gemini ``generationConfig.thinkingConfig`` translation.
#
# The Gemini Vertex / Gemini API family accepts a ``thinkingConfig`` sub-object
# inside ``generationConfig``. Most routes use ``thinkingBudget`` (integer
# tokens). Gemini 3.7/3.8 Flash use the native ``thinkingLevel`` enum instead.
# Sending ``0`` disables budgeted thinking (matches user-supplied "minimal");
# sending ``-1`` would request auto/dynamic but we never ask for that here —
# the caller picks an explicit level.
#
# Off / disabled maps to "do nothing": we omit ``thinkingConfig`` entirely so
# the route falls back to its native non-thinking default. All other supported
# efforts map to a concrete token budget.
_GEMINI_THINKING_BUDGET_BY_EFFORT: dict[str, int] = {
    "minimal": 0,
    "low": 512,
    "medium": 2048,
    "high": 8192,
    "xhigh": 16384,
    "max": 32768,
}
_GEMINI_THINKING_LEVEL_MODELS = {"gemini-3.7-flash", "gemini-3.8-flash", "gemini-4-argon"}
_GEMINI_THINKING_LEVEL_BY_EFFORT = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}


def _gemini_summary_from_chat_body(body: dict[str, Any]) -> str | None:
    """Return the caller's requested reasoning-summary mode, normalized to lowercase.

    Accepts the same shapes as the rest of Citadel's reasoning layer:
      - ``body["reasoning"]["summary"]`` (preferred; Anthropic/OpenAI style)
      - ``body["reasoning_summary"]``  (OpenAI-style top-level)
      - ``body["reasoningSummary"]``   (camelCase mirror)

    Returns ``None`` if no summary field is present so the caller can decide
    whether to surface ``includeThoughts`` at all.
    """
    raw = body.get("reasoning")
    if isinstance(raw, dict):
        summary = raw.get("summary")
        if isinstance(summary, str) and summary:
            return summary.lower()
    summary = body.get("reasoning_summary") or body.get("reasoningSummary")
    if isinstance(summary, str) and summary:
        return summary.lower()
    return None


def _gemini_thinking_config_from_chat_body(body: dict[str, Any], route_model: str | None = None) -> dict[str, Any]:
    """Translate a Chat-Completions reasoning dial into Gemini ``thinkingConfig``.

    Returns an empty dict when no reasoning is requested — caller should merge
    the result into ``generationConfig`` and silently no-op when empty.

    ``includeThoughts`` is only surfaced when the caller asked for a detailed
    summary (``"detailed"`` or ``"auto"``). Default ``False`` keeps the route
    from accidentally flooding the response with thought traces.
    """
    effort = _reasoning_effort_from_chat_body(body)
    if not effort:
        return {}
    include_thoughts = _gemini_summary_from_chat_body(body) in {"detailed", "auto"}
    if route_model in _GEMINI_THINKING_LEVEL_MODELS:
        level = _GEMINI_THINKING_LEVEL_BY_EFFORT.get(effort)
        if level is None:
            return {}
        return {"thinkingLevel": level, "includeThoughts": include_thoughts}
    budget = _GEMINI_THINKING_BUDGET_BY_EFFORT.get(effort)
    if budget is None:
        return {}
    return {"thinkingBudget": budget, "includeThoughts": include_thoughts}


def _translate_tool(chat_tool: Any) -> dict[str, Any] | None:
    """Translate a chat-completions tool descriptor to Responses-API shape.

    Returns ``None`` when the descriptor is not a usable tool. Citadel never
    raises on a bad descriptor; it just drops it to keep the upstream call
    usable for the rest of the request.
    """
    if not isinstance(chat_tool, dict):
        return None
    if chat_tool.get("type") == "function" and isinstance(chat_tool.get("function"), dict):
        fn = chat_tool["function"]
        out: dict[str, Any] = {
            "type": "function",
            "name": fn.get("name") or "",
            "parameters": fn.get("parameters") or {},
        }
        if fn.get("description") is not None:
            out["description"] = fn.get("description")
        if "strict" in fn:
            out["strict"] = fn.get("strict")
        return out
    if isinstance(chat_tool.get("name"), str):
        out = {
            "type": chat_tool.get("type") or "function",
            "name": chat_tool.get("name"),
        }
        if chat_tool.get("description") is not None:
            out["description"] = chat_tool.get("description")
        if chat_tool.get("parameters") is not None:
            out["parameters"] = chat_tool.get("parameters")
        if "strict" in chat_tool:
            out["strict"] = chat_tool.get("strict")
        return out
    return None


def _translate_tool_choice(chat_tool_choice: Any) -> str | dict[str, Any] | None:
    """Translate chat-completions ``tool_choice`` to Responses-API shape.

    Chat Completions encodes forced function selection as
    ``{"type":"function","function":{"name":"fn"}}``. The Responses API
    expects the selected function name at the top level. Pass through string
    modes such as ``auto``/``none``/``required`` and already-normalized dicts.
    """
    if chat_tool_choice is None:
        return None
    if isinstance(chat_tool_choice, str):
        return chat_tool_choice
    if not isinstance(chat_tool_choice, dict):
        return None
    if chat_tool_choice.get("type") == "function" and isinstance(chat_tool_choice.get("function"), dict):
        name = chat_tool_choice["function"].get("name")
        if isinstance(name, str) and name:
            return {"type": "function", "name": name}
    if isinstance(chat_tool_choice.get("name"), str):
        return chat_tool_choice
    return None


def _compat(endpoint: "EndpointConfig | None") -> "Compat":
    """Typed view of `endpoint.compat`. Returns a default Compat if the
    endpoint is None (e.g. alias without a backing endpoint).
    """
    if endpoint is None:
        return Compat()
    return Compat.from_dict(endpoint.compat)


# Fable 5 hardening (2026-06-17): structured upstream-error classification.
# Replaces the bare `except urllib.error.HTTPError` and `except Exception`
# paths that previously forwarded the upstream body verbatim. Now every
# upstream failure is rewritten into a stable, agent-friendly shape:
#   { status, error_type, retryable, retry_after_ms, hint, upstream_status }
# The same shape is used to set `X-Citadel-Error-Type`,
# `X-Citadel-Retry-After-Ms`, and `X-Citadel-Upstream-Status` headers so
# agents can self-tune backoff, distinguish content-filter (400) from
# upstream-overload (429) from timeout (504), and know when to fall back.
class _CredentialPoolExhausted(RuntimeError):
    """Every account in a credential pool is cooling down or unresolvable."""

    def __init__(self, pool_id: str, recovery_at: float | None) -> None:
        super().__init__(f"credential pool {pool_id} exhausted")
        self.pool_id = pool_id
        self.recovery_at = recovery_at


def _classify_upstream_exception(
    exc: BaseException,
    *,
    default_timeout: float = 300.0,
    body_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Map an exception raised by ``urllib.request.urlopen`` to a structured
    error dict. Always returns at least ``status``, ``error_type``, and
    ``retryable``. The full error payload for the agent is the dict in
    ``payload``.
    """
    # urllib wraps the underlying socket error; socket.timeout is a builtin
    # TimeoutError on 3.10+, so we test for the bases explicitly.
    from .codex_provider import UnsupportedCapability
    from .codex_runtime import CodexAccountUnavailable
    if isinstance(exc, _CredentialPoolExhausted):
        wait = max(2.0, (exc.recovery_at or 0.0) - time.time())
        return {
            "status": 429, "error_type": "credential_pool_exhausted", "retryable": True,
            "retry_after_ms": int(min(86400.0, wait) * 1000), "upstream_status": 0,
            "hint": f"every account in credential pool {exc.pool_id!r} is rate-limited, out of quota, or unauthenticated; retry after the indicated delay or check `python -m lmo pool status`",
        }
    if isinstance(exc, CodexAccountUnavailable):
        return {
            "status": exc.status.status_code, "error_type": exc.status.reason,
            "retryable": True, "retry_after_ms": min(86400, exc.status.retry_after or 2) * 1000,
            "upstream_status": 0,
            "hint": "Codex accounts are busy; retry this model after the indicated delay" if exc.status.reason == "accounts_busy" else "No eligible Codex account is available; check account quota and authentication",
        }
    if isinstance(exc, UnsupportedCapability) and not exc.accepted:
        return {
            "status": 400, "error_type": "unsupported_capability", "retryable": False,
            "retry_after_ms": 0, "upstream_status": 0,
            "hint": "Codex supports text and image_url messages plus ordinary function tools with auto/none choice; invalid image payloads, strict/forced tools, and other content types are unsupported",
        }
    if isinstance(exc, TimeoutError) or getattr(exc, "name", "") == "timeout":
        return {
            "status": 504,
            "error_type": "upstream_timeout",
            "retryable": True,
            "retry_after_ms": 1500,
            "hint": "upstream_timeout; reduce max_tokens or fall back to a faster lane",
            "upstream_status": 0,
        }
    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
        # Azure content-filter 400 is NOT retriable; the prompt triggered
        # Azure OpenAI's content management policy. Forwarding it unchanged
        # used to make agents retry the same prompt 3 times and then fail.
        source = body_bytes
        if source is None:
            try:
                source = exc.read() or b""
            except Exception:
                source = b""
        body_lower = source.decode("utf-8", "ignore").lower()
        retry_after_ms = 2000
        retry_after = exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
        if retry_after:
            try:
                retry_after_ms = max(1000, int(float(retry_after) * 1000))
            except ValueError:
                retry_after_ms = 2000
        if code == 400 and ("content" in body_lower and ("filter" in body_lower or "policy" in body_lower or "respons" in body_lower)):
            return {
                "status": 400,
                "error_type": "content_filter",
                "retryable": False,
                "retry_after_ms": 0,
                "hint": "prompt triggered upstream content filter; rephrase or use a different model",
                "upstream_status": code,
            }
        if code == 404:
            return {
                "status": 404,
                "error_type": "model_not_found",
                "retryable": False,
                "retry_after_ms": 0,
                "hint": "upstream returned 404 for this model/path; check endpoint base_url and model id",
                "upstream_status": code,
            }
        if code == 408:
            return {
                "status": 504,
                "error_type": "upstream_request_timeout",
                "retryable": True,
                "retry_after_ms": 2000,
                "hint": "upstream timed out; reduce payload size or fall back",
                "upstream_status": code,
            }
        if code == 413:
            return {
                "status": 413,
                "error_type": "upstream_body_too_large",
                "retryable": False,
                "retry_after_ms": 0,
                "hint": "request body too large for upstream; segment or compress prompt",
                "upstream_status": code,
            }
        if code == 429:
            return {
                "status": 429,
                "error_type": "upstream_rate_limited",
                "retryable": True,
                "retry_after_ms": retry_after_ms,
                "hint": "upstream rate limit; back off and consider falling back",
                "upstream_status": code,
            }
        if code in (401, 403):
            return {
                "status": 503,
                "error_type": "upstream_auth_failed",
                "retryable": False,
                "retry_after_ms": 0,
                "hint": "upstream auth rejected credentials; check api_key_command",
                "upstream_status": code,
            }
        if 500 <= code < 600:
            return {
                "status": 502,
                "error_type": "upstream_5xx",
                "retryable": True,
                "retry_after_ms": 1500,
                "hint": "upstream 5xx; retry with backoff",
                "upstream_status": code,
            }
        # 4xx other: pass through but mark non-retriable so the agent
        # doesn't tight-loop on a bad request.
        return {
            "status": code,
            "error_type": "upstream_4xx",
            "retryable": False,
            "retry_after_ms": 0,
            "hint": f"upstream returned {code}; not retriable",
            "upstream_status": code,
        }
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError):
            return {
                "status": 504,
                "error_type": "upstream_timeout",
                "retryable": True,
                "retry_after_ms": 1500,
                "hint": f"upstream timed out after ~{int(default_timeout)}s; reduce max_tokens or fall back to a faster lane",
                "upstream_status": 0,
            }
        return {
            "status": 502,
            "error_type": "upstream_unreachable",
            "retryable": True,
            "retry_after_ms": 2000,
            "hint": f"upstream URL error: {getattr(exc, 'reason', exc)}",
            "upstream_status": 0,
        }
    if isinstance(exc, (ConnectionError, OSError)):
        return {
            "status": 502,
            "error_type": "upstream_connection_error",
            "retryable": True,
            "retry_after_ms": 2000,
            "hint": f"upstream connection error: {exc}",
            "upstream_status": 0,
        }
    return {
        "status": 502,
        "error_type": "upstream_failed",
        "retryable": True,
        "retry_after_ms": 1500,
        "hint": f"unexpected upstream error: {type(exc).__name__}: {exc}",
        "upstream_status": 0,
    }


def _write_classified_error(handler: "BaseHTTPRequestHandler", classification: dict[str, Any], *, model: str, trace_id: str, stage: str = "proxy", extra: dict[str, Any] | None = None, response_headers_override: Mapping[str, str] | None = None) -> None:
    """Emit a structured error response + diagnostic headers.

    The body shape is stable across every error class so agents can
    pattern-match on ``error.type``. The ``recommendation`` and
    ``retry_after_ms`` fields are also surfaced as response headers
    ``X-Citadel-Error-Type``, ``X-Citadel-Retry-After-Ms``,
    ``X-Citadel-Upstream-Status`` so an agent that does not parse JSON
    still gets the hint.
    """
    payload: dict[str, Any] = {
        "type": classification["error_type"],
        "message": classification.get("hint") or classification["error_type"],
        "model": model,
        "stage": stage,
        "retryable": bool(classification.get("retryable")),
        "retry_after_ms": int(classification.get("retry_after_ms") or 0),
        "recommendation": "retry" if classification.get("retryable") else "fallback",
    }
    if classification.get("upstream_status"):
        payload["upstream_status"] = int(classification["upstream_status"])
    if extra:
        payload.update(extra)
    body = {"error": payload}
    headers = {
        "X-Citadel-Trace-Id": trace_id,
        "X-Citadel-Error-Type": str(classification["error_type"]),
        "X-Citadel-Retry-After-Ms": str(int(classification.get("retry_after_ms") or 0)),
    }
    if classification.get("upstream_status"):
        headers["X-Citadel-Upstream-Status"] = str(int(classification["upstream_status"]))
    if classification.get("retryable") and classification.get("retry_after_ms"):
        headers["Retry-After"] = str(max(1, int((int(classification["retry_after_ms"]) + 999) // 1000)))
    if response_headers_override:
        for key, value in response_headers_override.items():
            if isinstance(key, str) and isinstance(value, str):
                headers[key] = value
    _json_response(handler, int(classification["status"]), body, headers=headers)


def _effective_max_concurrent(policy_max: int, alias: "ModelAlias | None", floor: int) -> int:
    """Resolve the effective per-alias concurrency cap.

    Order: alias override → policy → fleet floor.
    Fable 5 hardening (2026-06-17).
    """
    if alias is not None and alias.max_concurrent_requests is not None:
        return max(1, int(alias.max_concurrent_requests))
    return max(1, int(policy_max), int(floor))


def _first_header(headers: Any, names: list[str]) -> str | None:
    for name in names:
        value = headers.get(name)
        if value:
            return str(value)
    return None


def _request_attribution(headers: Any) -> dict[str, str | None]:
    agent = _first_header(headers, ["X-OpenClaw-Agent", "X-Agent-Name"])
    source = _first_header(headers, ["X-OpenClaw-Source", "X-OpenClaw-Surface", "X-Source"])
    session = _first_header(headers, ["X-OpenClaw-Session", "X-OpenClaw-Session-Id", "X-Session-Id"])
    profile = _first_header(headers, ["X-OpenClaw-Profile", "X-Profile"])
    request_id = _first_header(headers, ["X-OpenClaw-Request-Id", "X-Request-Id"])
    traffic_class = _first_header(headers, ["X-OpenClaw-Traffic-Class", "X-Citadel-Traffic-Class", "X-Traffic-Class"])
    caller = _first_header(headers, ["X-Citadel-Caller"])
    if not caller:
        parts = [part for part in (agent, source, profile) if part]
        caller = "/".join(parts) if parts else _first_header(headers, ["User-Agent"])
    return {
        "caller": caller,
        "agent": agent,
        "source": source,
        "session": session,
        "profile": profile,
        "traffic_class": traffic_class,
        "client_request_id": request_id,
        "user_agent": _first_header(headers, ["User-Agent"]),
    }


def _caller_group_from_trace(trace: dict[str, Any]) -> str:
    if trace.get("agent"):
        return str(trace["agent"])
    caller = str(trace.get("caller") or "unknown")
    return caller.split("/", 1)[0] if "/" in caller else caller


def _traffic_class_from_trace(trace: dict[str, Any]) -> str:
    explicit = trace.get("traffic_class")
    if explicit:
        return str(explicit)
    haystack = " ".join(
        str(trace.get(key) or "")
        for key in ("caller", "source", "profile", "user_agent")
    ).lower()
    background_markers = ("cron", "scheduler", "scheduled", "background", "lobster", "n8n")
    return "cron" if any(marker in haystack for marker in background_markers) else "interactive"


def _merge_fairness(defaults: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    for key, value in override.items():
        if key == "classes" and isinstance(value, dict) and isinstance(merged.get("classes"), dict):
            classes = {k: dict(v) for k, v in merged["classes"].items() if isinstance(v, dict)}
            for class_name, class_policy in value.items():
                base = classes.get(class_name, {})
                if isinstance(class_policy, dict):
                    classes[class_name] = {**base, **class_policy}
                else:
                    classes[class_name] = class_policy
            merged["classes"] = classes
        else:
            merged[key] = value
    return merged


def _fairness_for_model(config: LMOConfig, requested: str, record: dict[str, Any], alias: ModelAlias | None) -> dict[str, Any]:
    root = config.fairness if isinstance(config.fairness, dict) else {}
    if not root:
        return {}
    defaults = root.get("default") or root.get("defaults") or {}
    if not isinstance(defaults, dict):
        defaults = {}
    models = root.get("models") if isinstance(root.get("models"), dict) else {}
    candidates = [
        requested,
        alias.id if alias else None,
        alias.target if alias else None,
        record.get("id"),
        record.get("route_model"),
        "*",
    ]
    for candidate in candidates:
        if candidate and isinstance(models.get(str(candidate)), dict):
            return _merge_fairness(defaults, models[str(candidate)])
    if "classes" in root:
        return _merge_fairness(defaults, {k: v for k, v in root.items() if k != "models"})
    return defaults


def _class_queue_seconds(fairness: dict[str, Any], traffic_class: str, key: str, default: float) -> float:
    classes = fairness.get("classes") if isinstance(fairness.get("classes"), dict) else {}
    class_policy = classes.get(traffic_class) if isinstance(classes.get(traffic_class), dict) else {}
    value = class_policy.get(key, fairness.get(key, default))
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _responses_input_items(messages: list[Any]) -> list[dict[str, Any]]:
    """Translate chat-completions messages to Responses-API input items.

    Handles ``role: tool`` (function_call_output), assistant ``tool_calls``
    (function_call), and the regular text message roles. The Responses API
    rejects ``role: tool`` outright, so we must rewrite tool turns before
    sending the request upstream. ``messages`` is allowed to be ``None``.
    """
    items: list[dict[str, Any]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "user"
        if role == "tool":
            tool_call_id = message.get("tool_call_id")
            if isinstance(tool_call_id, str) and tool_call_id:
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": tool_call_id,
                        "output": _message_text(message.get("content")),
                    }
                )
            continue
        if role == "assistant":
            assistant_calls: list[dict[str, Any]] = []
            for idx, call in enumerate(message.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = fn.get("name") if isinstance(fn, dict) else None
                raw_args = fn.get("arguments") if isinstance(fn, dict) else None
                if not isinstance(raw_args, str):
                    raw_args = json.dumps(raw_args) if raw_args is not None else "{}"
                call_id = call.get("id") if isinstance(call.get("id"), str) and call.get("id") else f"call_{idx}"
                assistant_calls.append(
                    {
                        "type": "function_call",
                        "name": name or "",
                        "arguments": raw_args,
                        "call_id": call_id,
                    }
                )
            items.extend(assistant_calls)
            # If we emitted function_call items, the Responses API expects
            # the assistant text (if any) to be paired with those calls in
            # a single message entry. We only emit a separate message when
            # there is no tool_call on this assistant turn.
            if not assistant_calls:
                text = _message_text(message.get("content"))
                if text:
                    items.append(
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text}],
                        }
                    )
        elif role == "user":
            text = _message_text(message.get("content"))
            if text:
                items.append(
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    }
                )
        elif role in {"system", "developer"}:
            text = _message_text(message.get("content"))
            if text:
                items.append(
                    {
                        "type": "message",
                        "role": "system",
                        "content": [{"type": "input_text", "text": text}],
                    }
                )
    return items


class LMOHandler(BaseHTTPRequestHandler):
    server: "LMOHTTPServer"

    def handle_one_request(self) -> None:
        if not self.server.config.observability_wave1_enabled:
            return super().handle_one_request()
        self._boundary_identity = None
        self._identity_token = None
        self._pending_stream_observation = None
        self._stream_attempt_ordinal = 0
        self._stream_trace = {}
        self._ledger = None
        self._ledger_token = None
        self._client_disconnected = False
        self._raw_header_reader = _RawHeaderReader(self.rfile)
        try:
            super().handle_one_request()
        except BaseException as exc:
            pending = self._pending_stream_observation
            if pending:
                pending.delivery_error(exc)
            raise
        else:
            pending = self._pending_stream_observation
            if pending:
                pending.finish("client_closed" if getattr(self, "_client_disconnected", False) else "completed", "client_closed" if getattr(self, "_client_disconnected", False) else "final_send_completed")
        finally:
            original_writer = getattr(self, "_stream_writer_original", None)
            if original_writer is not None:
                self.wfile = original_writer
                self._stream_writer_original = None
            if self._ledger is not None:
                error = 'client_closed' if self._client_disconnected else ('server_interrupted' if sys.exc_info()[0] else None)
                try:
                    self._ledger.finish_pending(error=error)
                except Exception:
                    logging.getLogger(__name__).warning('attempt_ledger_observer_failed reason=finalization')
            if self._ledger_token is not None:
                current_ledger.reset(self._ledger_token)
            if self._identity_token is not None:
                request_identity.reset(self._identity_token)
            self._boundary_identity = None
            self._identity_token = None

    def _ensure_boundary_identity(self) -> None:
        if self._boundary_identity is not None:
            return
        public_id, reason = _select_trace_id(self._raw_header_reader.lines)
        self._boundary_identity = (public_id, str(uuid.uuid4()))
        self._identity_token = request_identity.set(self._boundary_identity)
        if reason is not None:
            logging.getLogger(__name__).info("correlation_id_replaced reason=%s", reason)

    def parse_request(self) -> bool:
        if not self.server.config.observability_wave1_enabled:
            return super().parse_request()
        reader = self.rfile
        self._raw_header_reader = _RawHeaderReader(reader)
        self.rfile = self._raw_header_reader
        try:
            parsed = super().parse_request()
            self._ensure_boundary_identity()
            return parsed
        finally:
            self.rfile = reader

    def send_response(self, code: int, message: str | None = None) -> None:
        if self.server.config.observability_wave1_enabled:
            self._ensure_boundary_identity()
        super().send_response(code, message)

    def send_response_only(self, code: int, message: str | None = None) -> None:
        if self.server.config.observability_wave1_enabled:
            self._ensure_boundary_identity()
        super().send_response_only(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        if (self.server.config.observability_wave1_enabled
                and keyword.lower() == "x-citadel-trace-id"):
            return
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        if self.server.config.observability_wave1_enabled:
            self._ensure_boundary_identity()
            super().send_header("X-Citadel-Trace-Id", self._boundary_identity[0])
        super().end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.server.config.observability_wave1_enabled:
            self._ensure_boundary_identity()
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _require_admin_auth(self) -> bool:
        configured, token = _auth_token(self.server.config.admin_api_key_env)
        if not configured or _authorized(self.headers.get("Authorization"), token):
            return True
        _auth_error(self, "admin")
        return False

    def _require_proxy_auth(self) -> bool:
        configured, token = _auth_token(self.server.config.proxy_api_key_env)
        # This private per-request marker is the only input consumed by the
        # production principal resolver. In particular, caller attribution
        # headers never establish identity or authorization.
        self._citadel_proxy_authenticated = False
        if getattr(self, "_citadel_decision_client", None) is not None:
            # Already confined to POST /v1/decisions by the decision-client
            # gate; it never becomes the global proxy principal.
            return True
        if not configured:
            return True
        if (
            _authorized(self.headers.get("Authorization"), token)
            or _authorized_x_api_key(self.headers.get("x-api-key"), token)
        ):
            self._citadel_proxy_authenticated = True
            return True
        _auth_error(self, "proxy")
        return False

    def _decision_client_denied(self, method: str, path: str) -> bool:
        """Confine a decision-client key to POST /v1/decisions before any other auth."""
        self._citadel_decision_client = None
        keys = getattr(self.server, "decision_client_keys", None)
        if keys is None:
            return False
        _, proxy_token = _auth_token(self.server.config.proxy_api_key_env)
        client = keys.match(self.headers.get("Authorization"), proxy_token=proxy_token)
        self._citadel_decision_client = client
        if client is None or (method == "POST" and path == D1_DECISIONS_PATH):
            return False
        _json_response(self, 403, {"error": {
            "type": "forbidden",
            "scope": "decision_client",
            "reason": "path_not_allowed",
            "allowed": f"POST {D1_DECISIONS_PATH}",
        }})
        return True

    def _read_body(self) -> dict[str, Any]:
        raw_header = self.headers.get("Content-Length", "0") or "0"
        try:
            n = int(raw_header)
        except ValueError as exc:
            raise BodyReadError(400, "invalid_content_length", "Content-Length must be an integer") from exc
        if n < 0:
            raise BodyReadError(400, "invalid_content_length", "Content-Length must be non-negative")
        if n > int(self.server.config.max_body_bytes):
            # Fable 5 hardening (2026-06-17): include the configured cap
            # and an actionable hint so the agent can compress/segment.
            max_bytes = int(self.server.config.max_body_bytes)
            raise BodyReadError(
                413,
                "body_too_large",
                f"request body exceeds {max_bytes} bytes; compress or segment the prompt and retry",
            ) from None
        if n <= 0:
            return {}
        try:
            raw = self.rfile.read(n).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BodyReadError(400, "invalid_encoding", "request body must be UTF-8") from exc
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BodyReadError(400, "invalid_json", "request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise BodyReadError(400, "invalid_json", "request body must be a JSON object")
        return payload

    def _find_record(self, model_id: str) -> dict[str, Any] | None:
        finder = getattr(self.server.store, "find_model", None)
        if callable(finder):
            return finder(model_id)
        # Keep small test/double stores and older injected stores compatible;
        # the production StateStore takes the indexed path above.
        return next(
            (
                record
                for record in self.server.store.load_catalog()
                if record.get("id") == model_id or record.get("route_model") == model_id
            ),
            None,
        )

    def _try_begin_request_guarded(
        self,
        record: dict[str, Any],
        max_concurrent: int,
        request: dict[str, Any],
        fairness: dict[str, Any],
        managed_residency: bool,
    ) -> dict[str, Any]:
        if not managed_residency:
            return self.server.store.try_begin_request(record["id"], max_concurrent, request=request, fairness=fairness)
        with self.server.load_lock:
            fresh_record = self._find_record(record["id"])
            if not fresh_record or not (
                fresh_record.get("healthy")
                and fresh_record.get("loaded")
                and fresh_record.get("state") in {"ready", "idle", "busy"}
            ):
                return {
                    "ok": False,
                    "reason": "residency_changed",
                    "model_id": record["id"],
                }
            return self.server.store.try_begin_request(record["id"], max_concurrent, request=request, fairness=fairness)

    def _resolve_model(self, model_id: str) -> tuple[dict[str, Any] | None, ModelAlias | None]:
        alias = self.server.config.model_aliases.get(model_id)
        if alias and alias.live_endpoints:
            record, resolved_alias = discover_live_alias(alias, self.server.config, self.server.auth_cache)
            if record is None:
                return None, resolved_alias
            return self.server.store.upsert_live_model(record), resolved_alias
        target = alias.target if alias else model_id
        record = self._find_record(target)
        if record:
            for live_alias in self.server.config.model_aliases.values():
                if record.get("provider") in live_alias.live_endpoints:
                    live_record, resolved_alias = self._resolve_model(live_alias.id)
                    if not live_record or live_record["id"] != record["id"]:
                        return None, resolved_alias
                    return live_record, resolved_alias
        return record, alias

    def _resolve_public_model(self, model_id: str) -> tuple[dict[str, Any] | None, ModelAlias | None]:
        """Resolve a caller model while keeping internal records private."""
        record, alias = self._resolve_model(model_id)
        if alias is None and record and (
            record.get("provider") == "openai-codex"
            or record.get("public_alias_only") is True
        ):
            return None, None
        return record, alias

    def _reject_decision_only_model(
        self,
        *,
        requested: str,
        path: str,
        trace: dict[str, Any],
        started: float,
    ) -> None:
        trace.update({
            "status": 400,
            "ok": False,
            "error_type": "decision_only_model",
            "latency_ms": int((time.time() - started) * 1000),
        })
        self._save_trace(trace)
        _json_response(
            self,
            400,
            {
                "error": {
                    "type": "decision_only_model",
                    "message": (
                        f"model '{requested}' is decision-only; use {D1_DECISIONS_PATH} "
                        "with its typed-decision schema"
                    ),
                    "model": requested,
                    "path": path,
                    "supported_endpoint": D1_DECISIONS_PATH,
                    "retryable": False,
                }
            },
            headers={
                "X-Citadel-Trace-Id": trace["trace_id"],
                "X-Citadel-Error-Type": "decision_only_model",
            },
        )

    def _trace_context(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        attribution = _request_attribution(self.headers)
        trace = {
            "trace_id": self._boundary_identity[0] if self.server.config.observability_wave1_enabled else str(uuid.uuid4()),
            "ts": time.time(),
            "path": path,
            **attribution,
            "model_requested": str(body.get("model") or ""),
            "payload_mode": "hash_only" if self.server.config.trace_payload_hashes else "metadata_only",
        }
        if self.server.config.observability_wave1_enabled:
            trace["request_instance_id"] = self._boundary_identity[1]
            self._stream_trace = trace
            try:
                self._ledger = RequestLedger(self.server.ledger_writer, trace)
                self._ledger_token = current_ledger.set(self._ledger)
            except Exception:
                logging.getLogger(__name__).warning('attempt_ledger_observer_failed reason=request_context')
        if self.server.config.trace_payload_hashes:
            trace["prompt_hash"] = _sha256_json(body.get("messages") if "messages" in body else body.get("prompt"))
        return trace

    def _save_trace(self, trace: dict[str, Any]) -> None:
        if not self.server.config.trace_enabled:
            return
        try:
            self.server.store.save_trace(trace, self.server.config.trace_retention_limit)
        except Exception as exc:
            try:
                self.server.store.record_event("trace_save_failed", {"trace_id": trace.get("trace_id"), "error": f"{type(exc).__name__}: {exc}"[:500]})
            except Exception:
                pass

    def _trace_response_hash(self, value: Any) -> dict[str, str]:
        if not self.server.config.trace_payload_hashes:
            return {}
        if isinstance(value, bytes):
            return {"response_hash": hashlib.sha256(value).hexdigest()}
        return {"response_hash": _sha256_json(value)}

    def _endpoint_for(self, record: dict[str, Any]) -> EndpointConfig | None:
        provider = record.get("provider")
        return next((e for e in self.server.config.endpoints if e.name == provider), None)

    def _endpoint_headers(self, endpoint: EndpointConfig | None, *, model: str | None = None) -> dict[str, str]:
        """Static endpoint headers with ``{model}`` templating applied.

        Some upstreams (xAI's Grok CLI proxy) route on a per-model header in
        addition to the body's ``model`` field; ``"x-grok-model-override":
        "{model}"`` in the endpoint config expands to the upstream route id.
        """
        if endpoint is None:
            return {}
        headers = dict(endpoint.headers)
        if model:
            headers = {
                key: value.replace("{model}", str(model)) if isinstance(value, str) else value
                for key, value in headers.items()
            }
        return headers

    def _write_buffered_upstream(self, upstream: Any, response: bytes) -> None:
        ledger = getattr(self, '_ledger', None)
        served = ledger is not None and 200 <= upstream.status < 300
        served_stream = served and 'event-stream' in str(upstream.headers.get('Content-Type', ''))
        if served_stream:
            ledger.mark_served()
        try:
            self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            if served_stream:
                ledger.downstream_finished('client_closed', 'disconnect')
            elif served and ledger is not None:
                ledger.mark_delivery_failed()
            raise
        except Exception:
            if served_stream:
                ledger.downstream_finished('failed', 'send_error')
            elif served and ledger is not None:
                ledger.mark_delivery_failed()
            raise
        if served_stream:
            ledger.downstream_finished('completed')
        elif served and ledger is not None:
            # Buffered JSON delivery still identifies the serving attempt; the
            # stream-outcome columns stay NULL because no stream applies.
            ledger.mark_served()

    def _observed_open(self, request: Any, *, opener: Any = None, timeout: float | None = None,
                       endpoint: EndpointConfig | None = None, trace: dict[str, Any] | None = None,
                       model: str | None = None, account_id: str | None = None,
                       record: dict[str, Any] | None = None) -> Any:
        open_request = opener or urllib.request.urlopen
        ledger = getattr(self, '_ledger', None)
        if ledger is None:
            return open_request(request, timeout=timeout)
        try:
            trace = trace or {}
            record = record or self._find_record(str(trace.get('model_resolved') or '')) or {}
            kind = (endpoint.kind if endpoint else 'openai').lower()
            protocol = 'openai-responses/v1' if '/responses' in request.full_url else kind + '/v1'
            local = bool(endpoint and endpoint.local_inference)
            attempt = ledger.begin(provider=str(record.get('provider') or (endpoint.name if endpoint else 'unknown')),
                route_id=str(record.get('id') or trace.get('model_resolved') or (endpoint.name if endpoint else 'unknown')),
                protocol_adapter=protocol, model_requested=trace.get('model_requested'),
                model_resolved=record.get('id') or trace.get('model_resolved'), upstream_model=model or record.get('route_model'),
                account_id_snapshot=account_id,
                principal_id_snapshot=('local:' + str(record.get('id') or endpoint.name)) if local else None, local=local)
        except Exception:
            logging.getLogger(__name__).warning('attempt_ledger_observer_failed reason=dispatch_snapshot')
            return open_request(request, timeout=timeout)
        try:
            response = open_request(request, timeout=timeout)
        except BaseException as exc:
            attempt.http_status = getattr(exc, 'code', None)
            if isinstance(exc, urllib.error.HTTPError):
                attempt.response_mode = 'nonstream'
                attempt.applicability = 'not_forwarded'
                original_read = exc.read
                def observed_error_read(*args: Any, **kwargs: Any) -> bytes:
                    data = original_read(*args, **kwargs)
                    try:
                        attempt.observe(json.loads(data))
                    except (ValueError, TypeError, UnicodeError):
                        pass
                    return data
                exc.read = observed_error_read
            else:
                attempt.finish(error='dispatch_failed', downstream_applicability='not_forwarded')
            raise
        try:
            attempt.http_status = getattr(response, 'status', getattr(response, 'code', None))
            content_type = str(response.headers.get('Content-Type', ''))
            attempt.response_mode = 'stream' if 'event-stream' in content_type else 'nonstream'
            return ObservedResponse(response, attempt)
        except Exception:
            logging.getLogger(__name__).warning('attempt_ledger_observer_failed reason=response_wrapper')
            return response

    def _open_upstream(
        self,
        endpoint: EndpointConfig | None,
        make_request: Any,
        *,
        model: str | None = None,
        timeout: float | None = None,
        trace: dict[str, Any] | None = None,
        opener: Any = None,
    ) -> Any:
        """Open one upstream request, rotating credential-pool accounts.

        ``make_request(headers)`` must build a fresh ``urllib.request.Request``
        from the supplied auth headers. For endpoints without a credential
        pool this is a single ``urlopen``. For pooled endpoints, each attempt
        leases an account; when the upstream answers with an account-scoped
        failure (402/429 quota or rate limit, 401/403 credential) the account
        is cooled down and the request is retried with the next eligible
        account. Nothing has been written to the client at this point, so the
        retry is always safe; any other failure propagates unchanged.
        """
        open_request = opener or urllib.request.urlopen
        if self.server.config.observability_wave1_enabled:
            original_open = open_request
            def observed_open(*args: Any, **kwargs: Any) -> Any:
                self._stream_attempt_ordinal = getattr(self, "_stream_attempt_ordinal", 0) + 1
                return original_open(*args, **kwargs)
            open_request = observed_open
        timeout = self.server.proxy_timeout if timeout is None else timeout
        registry = getattr(self.server, "credential_pools", None)
        pool = registry.for_endpoint(endpoint) if (registry is not None and endpoint is not None) else None
        if pool is None:
            headers: dict[str, str] = {}
            if endpoint is not None:
                headers.update(self.server.auth_cache.auth_headers(endpoint))
                # Re-apply static headers with `{model}` expanded; same keys,
                # so the resolved auth header survives.
                headers.update(self._endpoint_headers(endpoint, model=model))
            return self._observed_open(make_request(headers), opener=open_request, timeout=timeout, endpoint=endpoint, trace=trace, model=model)

        assert endpoint is not None
        tried: list[str] = []
        outcomes: list[str] = []
        last_error: Exception | None = None
        for _ in range(pool.attempt_limit):
            account = pool.select(exclude=tried)
            if account is None:
                break
            tried.append(account.account_id)
            try:
                token = pool.credential(account)
            except Exception as exc:
                pool.report(account, CredentialOutcome.UNAVAILABLE, error=f"credential:{type(exc).__name__}")
                outcomes.append("credential_unresolved")
                last_error = exc
                continue
            headers = self._endpoint_headers(endpoint, model=model)
            headers[endpoint.auth_header_name] = f"{endpoint.auth_header_prefix}{token}"
            try:
                response = self._observed_open(make_request(headers), opener=open_request, timeout=timeout, endpoint=endpoint, trace=trace, model=model, account_id=account.account_id)
            except urllib.error.HTTPError as exc:
                body = exc.read()
                outcome = classify_http_failure(int(exc.code), body)
                retry_after = None
                try:
                    raw_retry = exc.headers.get("retry-after") if exc.headers else None
                    retry_after = float(raw_retry) if raw_retry else None
                except (TypeError, ValueError):
                    retry_after = None
                pool.report(account, outcome, retry_after_seconds=retry_after, error=f"http_{exc.code}")
                outcomes.append(f"{account.account_id}:{outcome.value}")
                # Re-attach the consumed body so downstream handlers can still
                # read the upstream error envelope if this is the final attempt.
                exc.fp = io.BytesIO(body)
                exc.read = exc.fp.read  # type: ignore[method-assign]
                if not outcome.rotates:
                    self._trace_pool(trace, pool, tried, outcomes)
                    raise
                last_error = exc
                continue
            except Exception as exc:
                pool.report(account, CredentialOutcome.OTHER)
                self._trace_pool(trace, pool, tried, outcomes)
                raise
            pool.report(account, CredentialOutcome.SUCCESS)
            self._trace_pool(trace, pool, tried, outcomes, account_id=account.account_id)
            return response
        self._trace_pool(trace, pool, tried, outcomes)
        if last_error is not None:
            raise last_error
        raise _CredentialPoolExhausted(pool.pool_id, pool.earliest_recovery())

    def _credential_pool_snapshot(self) -> dict[str, Any]:
        registry = getattr(self.server, "credential_pools", None)
        if registry is None:
            return {}
        return registry.snapshot()

    @staticmethod
    def _trace_pool(trace: dict[str, Any] | None, pool: Any, tried: list[str], outcomes: list[str], *, account_id: str | None = None) -> None:
        if trace is None:
            return
        trace["credential_pool"] = pool.pool_id
        trace["credential_pool_attempts"] = len(tried)
        if outcomes:
            trace["credential_pool_rotations"] = list(outcomes)
        if account_id is not None:
            trace["credential_account"] = account_id

    def _prepare_upstream_body(self, body: dict[str, Any], record: dict[str, Any], endpoint: EndpointConfig | None) -> dict[str, Any]:
        upstream_body = dict(body)
        if endpoint and endpoint.params:
            upstream_body = {**endpoint.params, **upstream_body}
        upstream_body["model"] = record["route_model"]
        if endpoint and endpoint.forced_params:
            upstream_body.update(endpoint.forced_params)
        compat = _compat(endpoint)
        if not compat.supports_temperature:
            upstream_body.pop("temperature", None)
        for param in compat.drop_params:
            upstream_body.pop(param, None)
        if not compat.supports_developer_role:
            for message in upstream_body.get("messages") or []:
                if isinstance(message, dict) and message.get("role") == "developer":
                    message["role"] = "system"
        if compat.requires_string_content:
            for message in upstream_body.get("messages") or []:
                if isinstance(message, dict) and not isinstance(message.get("content"), str):
                    content = message.get("content")
                    if isinstance(content, list):
                        message["content"] = "\n".join(str(part.get("text") if isinstance(part, dict) and "text" in part else part) for part in content)
                    else:
                        message["content"] = "" if content is None else str(content)
        if compat.strict_message_keys:
            # tool_calls/tool_call_id are standard OpenAI chat keys; stripping
            # them breaks multi-turn tool conversations. Keep them only when
            # non-empty (an empty tool_calls list is rejected by some
            # providers).
            allowed = {"role", "content", "name"}
            tool_keys = {"tool_calls", "tool_call_id"}
            for idx, message in enumerate(upstream_body.get("messages") or []):
                if isinstance(message, dict):
                    upstream_body["messages"][idx] = {
                        k: v for k, v in message.items() if k in allowed or (k in tool_keys and v)
                    }
        return upstream_body

    def _policy_for(self, record: dict[str, Any]) -> Policy:
        return self.server.config.policies.get(record["id"]) or self.server.config.policies.get(record["provider"]) or self.server.config.policies["default"]

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if self._decision_client_denied("GET", path):
            return
        if path == "/":
            _html_response(self, 200, _dashboard_html())
            return
        if path == "/admin/status":
            if not self._require_admin_auth():
                return
            active = self.server.store.active_lease()
            memory = macos_memory_status()
            fleet = parse_fleet_sync_config(self.server.config.fleet_sync)
            catalog = self.server.store.load_catalog()
            models = []
            for record in catalog:
                policy = self._policy_for(record)
                effective_max = _effective_max_concurrent(
                    policy.max_concurrent_requests,
                    None,
                    self.server.config.concurrency_floor,
                )
                models.append({**record, "max_concurrent_requests": effective_max})
            _json_response(self, 200, {
                "ok": True,
                "host": "enterprise",
                "catalog_count": len(catalog),
                "active_lease": active,
                "memory": memory,
                "ram_gate": evaluate_ram_gate(memory, self.server.config.ram_gate),
                "models": models,
                "recent_events": self.server.store.recent_events(20),
                "recent_traces": self.server.store.recent_traces(20),
                "route_health": self.server.store.route_health(),
                "auth_cache_stats": self.server.auth_cache.stats(),
                "aliases": {name: {"target": alias.target, "description": alias.description, "expose": alias.expose} for name, alias in self.server.config.model_aliases.items()},
                "canaries": {"count": len(self.server.config.canaries), "interval_seconds": self.server.canary_interval},
                "idle_reaper": {"enabled": self.server.idle_reaper_interval > 0, "interval_seconds": self.server.idle_reaper_interval},
                "fleet_sync": {
                    "target_count": len(fleet.targets),
                    "latest_receipt_path": str(fleet.latest_receipt_path),
                    "latest": read_latest_fleet_receipt(fleet.latest_receipt_path),
                },
                "credential_pools": self._credential_pool_snapshot(),
            })
            return
        if path == "/admin/credential-pools":
            if not self._require_admin_auth():
                return
            _json_response(self, 200, {"ok": True, "pools": self._credential_pool_snapshot()})
            return
        if path == "/admin/fleet-sync":
            if not self._require_admin_auth():
                return
            fleet = parse_fleet_sync_config(self.server.config.fleet_sync)
            _json_response(self, 200, {
                "ok": True,
                "target_count": len(fleet.targets),
                "latest_receipt_path": str(fleet.latest_receipt_path),
                "latest": read_latest_fleet_receipt(fleet.latest_receipt_path),
            })
            return
        if path == "/admin/traces":
            if not self._require_admin_auth():
                return
            _json_response(self, 200, {"ok": True, "data": self.server.store.recent_traces(100)})
            return
        if path == "/admin/who":
            if not self._require_admin_auth():
                return
            _json_response(self, 200, self.server.store.usage_summary())
            return
        if path.startswith("/admin/traces/"):
            if not self._require_admin_auth():
                return
            trace_id = path[len("/admin/traces/"):].strip()
            if not trace_id:
                _json_response(self, 400, {"error": "missing_trace_id"})
                return
            payload = self.server.store.get_trace(trace_id)
            if payload is None:
                _json_response(self, 404, {"error": "trace_not_found", "trace_id": trace_id})
                return
            related = self.server.store.related_traces(
                payload.get("model_requested") or "",
                around_ts=float(payload.get("ts") or 0.0),
            )
            # Drop the requested trace itself from `related` to avoid a
            # duplicate of the main payload.
            related = [r for r in related if r.get("trace_id") != trace_id]
            _json_response(self, 200, {"ok": True, "data": payload, "related": related})
            return
        if path == "/admin/route-health":
            if not self._require_admin_auth():
                return
            _json_response(self, 200, {"ok": True, "data": self.server.store.route_health()})
            return
        if path == "/admin/catalog":
            if not self._require_admin_auth():
                return
            _json_response(self, 200, {"data": self.server.store.load_catalog()})
            return
        if path == "/v1/models":
            if not self._require_proxy_auth():
                return
            catalog = self.server.store.load_catalog()
            models = []
            for record in catalog:
                # Codex account-pool routes are internal implementation
                # records. Their explicitly exposed aliases are added below;
                # publishing the canonical IDs would leak the pool topology
                # and invite clients to bypass alias policy.
                if record.get("provider") == "openai-codex":
                    continue
                if record.get("public_alias_only") is True:
                    continue
                if not record.get("routeable"):
                    continue
                policy = self._policy_for(record)
                effective_max = _effective_max_concurrent(
                    policy.max_concurrent_requests,
                    None,
                    self.server.config.concurrency_floor,
                )
                models.append(_model_object(record, max_concurrent_requests=effective_max))
            for alias in self.server.config.model_aliases.values():
                if alias.expose:
                    if alias.live_endpoints:
                        target, alias = self._resolve_model(alias.id)
                    else:
                        target = next((r for r in catalog if r.get("id") == alias.target or r.get("route_model") == alias.target), None)
                    target_policy = self._policy_for(target) if target else self.server.config.policies["default"]
                    effective_max = _effective_max_concurrent(
                        target_policy.max_concurrent_requests,
                        alias,
                        self.server.config.concurrency_floor,
                    )
                    models.append(_alias_model_object(alias, target, max_concurrent_requests=effective_max))
            _json_response(self, 200, {"object": "list", "data": models})
            return
        _json_response(self, 404, {"error": "not_found", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if self._decision_client_denied("POST", path):
            return
        if path.startswith("/admin/") and not self._require_admin_auth():
            return
        if path.startswith("/v1/") and not self._require_proxy_auth():
            return
        try:
            if path == "/admin/catalog/refresh":
                records = discover_catalog(self.server.config.endpoints, self.server.config.policies, self.server.config.model_roots, self.server.auth_cache)
                _append_runtime_catalog_records(records, self.server.codex_runtime)
                self.server.config = _config_with_native_aliases(self.server.config, records)
                self.server.store.save_catalog(records)
                _json_response(self, 200, {"ok": True, "count": len(records), "data": [r.to_dict() for r in records]})
                return
            if path == "/admin/benchmark/lease":
                body = self._read_body()
                gate = evaluate_ram_gate(macos_memory_status(), self.server.config.ram_gate)
                if not gate.get("ok"):
                    _json_response(self, 503, {"ok": False, "reason": "ram_gate_blocked", "gate": gate})
                    return
                holder = body.get("holder") or body.get("owner") or "unknown"
                result = self.server.store.acquire_lease(holder, body.get("model_id") or body.get("model"), int(body.get("ttl_seconds", 3600)))
                _json_response(self, 201 if result.get("ok") else 409, result)
                return
            if path == "/admin/benchmark/release":
                body = self._read_body()
                result = self.server.store.release_lease(str(body.get("lease_id", "")))
                _json_response(self, 200 if result.get("ok") else 404, result)
                return
            if path == "/admin/canaries/run":
                results = self.server.run_canaries_once()
                _json_response(self, 200, {"ok": all(r.get("ok") for r in results), "data": results})
                return
            if path.startswith("/admin/models/"):
                self._admin_model_action(path)
                return
            if path == "/v1/chat/completions":
                self._proxy_completion("chat/completions")
                return
            if path == "/v1/completions":
                self._proxy_completion("completions")
                return
            if path == "/v1/messages":
                self._proxy_completion("messages", inbound="anthropic")
                return
            if path == "/v1/decisions":
                self._proxy_decisions()
                return
            if path == "/v1/responses":
                self._proxy_responses()
                return
            _json_response(self, 404, {"error": "not_found", "path": path})
        except BodyReadError as exc:
            # Fable 5 hardening (2026-06-17): record a trace + emit Citadel
            # diagnostic headers on body-read errors so 413/400 are
            # visible in /admin/traces and the agent can correlate.
            trace_id = self._boundary_identity[0] if self.server.config.observability_wave1_enabled else str(uuid.uuid4())
            try:
                self.server.store.record_event(
                    "body_read_error",
                    {
                        "trace_id": trace_id,
                        "path": path,
                        "status": exc.status,
                        "error_type": exc.error_type,
                        "model": self.headers.get("X-OpenClaw-Model") or "unknown",
                    },
                )
            except Exception:
                pass
            extra_headers = {
                "X-Citadel-Trace-Id": trace_id,
                "X-Citadel-Error-Type": exc.error_type,
                "X-Citadel-Max-Body-Bytes": str(int(self.server.config.max_body_bytes)),
            }
            if exc.status == 413:
                # Tell the agent it can retry by reducing body size.
                extra_headers["X-Citadel-Retry-After-Ms"] = "0"
            _json_response(
                self,
                exc.status,
                {
                    "error": {
                        "type": exc.error_type,
                        "message": exc.message,
                        "max_body_bytes": int(self.server.config.max_body_bytes),
                        "retryable": exc.status == 413,
                        "recommendation": "compress_or_segment" if exc.status == 413 else "fix_request",
                    }
                },
                headers=extra_headers,
            )

    def _admin_model_action(self, path: str) -> None:
        parts = path.split("/")
        if len(parts) < 5:
            _json_response(self, 404, {"error": "not_found", "path": path})
            return
        action = parts[-1]
        model_id = "/".join(parts[3:-1])
        record = self._find_record(model_id)
        if not record:
            _json_response(self, 404, {"error": "model_not_found", "model": model_id})
            return
        policy = self._policy_for(record)
        if action == "load":
            gate = evaluate_ram_gate(
                macos_memory_status(),
                _effective_ram_gate(self.server.config.ram_gate, policy),
            )
            if not gate.get("ok"):
                _json_response(self, 503, {"model_id": record["id"], "action": action, "result": {"ok": False, "stage": "ram_gate", "gate": gate}})
                return
            with self.server.load_lock:
                fresh_record = self._find_record(record["id"]) or record
                result = ensure_ready_in_scope(self.server.store, fresh_record, policy)
            if result.get("ok"):
                self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
        elif action == "unload":
            result = unload_record(record, policy, reason="manual")
            if result.get("ok"):
                scoped_records = records_in_unload_scope(self.server.store.load_catalog(), record, policy)
                for scoped_record in scoped_records:
                    self.server.store.update_model_payload(scoped_record["id"], healthy=False, loaded=False, state="cold", error=None, last_unload_reason="manual", last_unload_result=result, unload_failure_count=0, unload_retry_at=0.0)
        elif action == "warm":
            result = warm_model(
                record["endpoint"],
                record["route_model"],
                policy.warmup_prompt,
                timeout=policy.warmup_timeout_seconds,
                provider=record.get("provider"),
                keep_alive=policy.ollama_keep_alive,
                extra_params=policy.warmup_params,
            )
        elif action == "probe":
            result = health_check(record["endpoint"], record["route_model"], provider=record.get("provider"), timeout=policy.health_timeout_seconds)
            self.server.store.update_model_payload(record["id"], healthy=bool(result.get("ok")), loaded=bool(result.get("ok")), state="ready" if result.get("ok") else "cold", last_probe=result)
        elif action == "raw-load-command":
            result = load_model(policy)
        else:
            _json_response(self, 404, {"error": "unknown_model_action", "action": action})
            return
        self.server.store.record_event(f"model_{action}", {"model_id": record["id"], "result": result})
        _json_response(self, 200 if result.get("ok") else 409, {"model_id": record["id"], "action": action, "result": result})

    def _proxy_active_chat_failover(
        self,
        body: dict[str, Any],
        requested: str,
        alias: ModelAlias,
        primary_record: dict[str, Any],
        trace: dict[str, Any],
        started: float,
    ) -> None:
        """Run one buffered chat request through the shared failover router.

        This path deliberately starts before the legacy admission gate. The
        router owns the request-local attempt leases and calls this method's
        result-only dispatcher; only after it returns does this method write a
        single downstream response.
        """

        def reject(reason: str) -> None:
            is_local = bool(alias and alias.failover and alias.failover.local_only)
            trace.update({
                "status": 503,
                "ok": False,
                "error_type": "citadel_failover_not_wired",
                "failover_status": reason,
                "latency_ms": int((time.time() - started) * 1000),
            })
            self._save_trace(trace)
            _json_response(
                self,
                503,
                {
                    "error": {
                        "type": "citadel_failover_not_wired",
                        "code": reason,
                        "message": "Local AI routing failed its configuration boundary. No cloud fallback was used." if is_local else "Active HTTP failover metadata is incomplete or unsupported.",
                        "trace_id": trace["trace_id"],
                        "retryable": False,
                    }
                },
                headers={
                    "X-Citadel-Trace-Id": trace["trace_id"],
                    "X-Citadel-Error-Type": "citadel_failover_not_wired",
                },
            )

        if not isinstance(alias, ModelAlias) or alias.failover is None:
            reject("missing_policy")
            return

        local_only = alias.failover.local_only
        downstream_stream = body.get("stream") is True
        if local_only:
            # Buffer each attempt completely. No output or tool delta reaches
            # the caller until routing has made its one final commitment.
            body = dict(body, stream=False)
            body.pop("stream_options", None)

        # Resolve every configured target once. Missing/non-routeable targets
        # remain planner skips; the primary is stricter because it must supply
        # the source boundary for transition checks and dispatch.
        targets = [alias.target, *(candidate.target for candidate in alias.failover.candidates)]
        target_records: dict[str, dict[str, Any]] = {}
        for target in targets:
            record = self._find_record(target)
            if record is not None:
                target_records[target] = record
                target_records.setdefault(str(record.get("id") or ""), record)
                target_records.setdefault(str(record.get("route_model") or ""), record)
        primary = target_records.get(alias.target) or primary_record
        primary_endpoint = self._endpoint_for(primary)
        primary_kind = (primary_endpoint.kind if primary_endpoint else "").lower()
        configured_targets = {
            target: next((endpoint for endpoint in self.server.config.endpoints if target.startswith(endpoint.name + "/")), None)
            for target in targets
        }
        if local_only and any(
            not is_local_inference_endpoint(configured_targets[target])
            or (target in target_records and str(target_records[target].get("endpoint", "")).rstrip("/") != configured_targets[target].base_url.rstrip("/"))
            for target in targets
        ):
            reject("local_boundary_denied")
            return
        primary_domain = primary.get("failure_domain") or (
            primary_endpoint.failure_domain if primary_endpoint else None
        )
        primary_provider = str(primary.get("provider") or "")
        if not primary_provider or not isinstance(primary_domain, str) or not primary_domain:
            reject("primary_failure_domain_missing")
            return
        if primary_kind != "openai":
            # The buffered executor below is exact passthrough only. In
            # particular, it must not accidentally translate Responses,
            # Anthropic, Google, or Codex requests.
            reject("primary_capability_unsupported")
            return

        profiles: dict[str, str] = {}
        failure_domains: dict[str, str] = {}
        failure_domains[alias.target] = primary_domain
        cross_provider_denied: list[str] = []
        principal = None
        transition_policy = getattr(self.server, "failover_transition_policy", None)
        for candidate in alias.failover.candidates:
            record = target_records.get(candidate.target)
            endpoint = self._endpoint_for(record) if record else None
            provider = str(record.get("provider") or "") if record else ""
            domain = (record.get("failure_domain") if record else None) or (
                endpoint.failure_domain if endpoint else None
            )
            if not provider or not isinstance(domain, str) or not domain:
                continue
            failure_domains[candidate.target] = domain
            if provider != primary_provider and not local_only:
                if principal is None:
                    principal = resolve_trusted_principal(
                        self.server.principal_resolver,
                        self,
                        client_headers=self.headers,
                    )
                transition = evaluate_transition(
                    alias.id,
                    "standard",
                    primary_provider,
                    primary_domain,
                    provider,
                    domain,
                    principal=principal,
                    authorization_group=None,
                    policy=transition_policy,
                    client_headers=self.headers,
                )
                if not transition.allowed:
                    cross_provider_denied.append(candidate.target)
                    continue
            capability_profile = getattr(endpoint, "capability_profile", None) if endpoint else None
            # Only the explicit exact-passthrough contract is safe for this
            # first HTTP executor. GLM/Codex/translated adapters are skipped.
            if (
                (provider == primary_provider or local_only)
                and endpoint is not None
                and str(endpoint.kind).lower() == "openai"
                and capability_profile == "exact_passthrough"
            ):
                profiles[candidate.target] = capability_profile

        if cross_provider_denied:
            try:
                self.server.store.record_event(
                    "failover_transition_denied",
                    {
                        "trace_id": trace["trace_id"],
                        "model_id": primary["id"],
                        "count": len(cross_provider_denied),
                    },
                )
            except Exception:
                pass

        try:
            requirements = derive_capability_requirements("chat_completions", body)
            local_supported_fields = {
                "model", "messages", "tools", "tool_choice", "max_tokens",
                "max_completion_tokens", "temperature", "top_p", "stream",
                "chat_template_kwargs", "reasoning_effort",
            }
            if local_only and (
                requirements.multimodal or requirements.alternate_modalities
                or requirements.stateful_reference_fields
                or set(body) - local_supported_fields
                or ("tool_choice" in body and body["tool_choice"] not in (None, "auto", "none"))
                or ("tools" in body and (
                    not isinstance(body["tools"], list)
                    or any(not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict) or tool["function"].get("strict") not in (None, False) for tool in body["tools"])
                ))
                or ("chat_template_kwargs" in body and (
                    not isinstance(body["chat_template_kwargs"], dict)
                    or set(body["chat_template_kwargs"]) - {"enable_thinking", "reasoning_effort"}
                ))
            ):
                # The installed DFlash engine supports only this proven
                # text/tool subset. Schema acceptance is not enforcement of
                # stop, logit bias, grammar, or other generation constraints.
                profiles.clear()
            plan = RoutePlanner.plan(
                requested,
                self.server.config.model_aliases,
                "chat_completions",
                trace["trace_id"],
                time.monotonic(),
                requirements,
                profiles,
                failure_domains,
            )
        except Exception:
            reject("planner_input_invalid")
            return

        def record_for(target: str) -> dict[str, Any] | None:
            return target_records.get(target) or self._find_record(target)

        def readiness(context: Any) -> GateDecision:
            record = record_for(context.target)
            endpoint = self._endpoint_for(record) if record else None
            if not record or not record.get("routeable"):
                return GateDecision(False, "not_ready")
            if not endpoint or not endpoint.enabled or str(endpoint.kind).lower() != "openai":
                return GateDecision(False, "not_ready")
            if local_only and context.target != alias.target:
                # oMLX /models lists available weights, even when unloaded.
                # Its status API is the authoritative prewarm/residency gate.
                remaining = plan.deadline_at_monotonic - time.monotonic()
                if remaining <= 0:
                    return GateDecision(False, "not_ready")
                try:
                    req = urllib.request.Request(endpoint.base_url.rstrip("/") + "/models/status", headers=self.server.auth_cache.auth_headers(endpoint))
                    probe_deadline = min(plan.deadline_at_monotonic, time.monotonic() + 5.0)
                    with _local_http_opener().open(req, timeout=min(5.0, remaining)) as response:
                        status = json.loads(_read_local_response(response, probe_deadline, limit=65536))
                    if not any(model.get("id") == record["route_model"] and model.get("loaded") is True and model.get("is_loading") is not True for model in status.get("models", []) if isinstance(model, dict)):
                        self.server.store.update_model_payload(record["id"], healthy=False, loaded=False, state="cold")
                        return GateDecision(False, "not_ready")
                    self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None)
                except Exception:
                    return GateDecision(False, "not_ready")
            # Local primary readiness is determined by the completion attempt;
            # cached discovery health cannot make a recovered lane unreachable.
            if not local_only and not bool(record.get("healthy", True)):
                return GateDecision(False, "not_ready")
            if not endpoint or str(endpoint.kind).lower() != "openai":
                return GateDecision(False, "capability_unsupported")
            if context.target != alias.target and profiles.get(context.target) != "exact_passthrough":
                return GateDecision(False, "capability_unsupported")
            return GateDecision.allow()

        def throttle(context: Any) -> GateDecision:
            record = record_for(context.target)
            if not record:
                return GateDecision(False, "not_ready")
            gate = self.server.store.evaluate_throttle_gate(
                record["id"],
                self.server.config.storm_429_threshold,
                self.server.config.storm_cooldown_seconds,
                window_seconds=self.server.config.storm_429_window_seconds,
            )
            if gate.get("throttled"):
                return GateDecision(
                    False,
                    "route_throttled",
                    retry_after_ms=max(0, int(float(gate.get("retry_after_seconds") or 0.0) * 1000)),
                )
            return GateDecision.allow()

        def fairness(_context: Any) -> GateDecision:
            # Global client auth/quota checks already ran before this method;
            # per-attempt fairness is intentionally bounded to one router
            # lease and never re-enters the legacy gate.
            return GateDecision.allow()

        def retry_after_ms(headers: Any) -> int | None:
            try:
                value = headers.get("retry-after")
                if value is None:
                    return None
                return max(0, int(float(str(value).strip()) * 1000))
            except (TypeError, ValueError):
                return None

        class _StoreAttemptLease:
            """Per-attempt StateStore lease; release is idempotent."""

            def __init__(self, model_id: str, request_id: str, server_store: Any) -> None:
                self.model_id = model_id
                self.request_id = request_id
                self.server_store = server_store
                self.closed = False

            def finish(self, *, ok: bool, error: str | None = None) -> None:
                if self.closed:
                    return
                self.closed = True
                try:
                    self.server_store.end_request(
                        self.model_id,
                        ok=ok,
                        error=error,
                        request_id=self.request_id,
                    )
                except Exception:
                    pass

            def release(self) -> None:
                self.finish(ok=False, error="attempt_aborted")

        attempt_leases: dict[str, _StoreAttemptLease] = {}

        def acquire_attempt(context: Any) -> Any:
            record = record_for(context.target)
            if not record:
                return {"allowed": False, "reason": "account_unavailable"}
            max_concurrent = _effective_max_concurrent(
                self._policy_for(record).max_concurrent_requests,
                alias,
                self.server.config.concurrency_floor,
            )
            if local_only and context.target != alias.target:
                # The primary alias's capacity must not widen the destination
                # lane (Qwen has one request slot, even though DeepSeek has six).
                max_concurrent = max(1, min(max_concurrent, self._policy_for(record).max_concurrent_requests))
            request_id = f"{trace.get('request_instance_id', context.trace_id)}:{context.ordinal}"
            fairness_payload = {
                "request_id": request_id,
                "traffic_class": trace.get("traffic_class", "interactive"),
                "caller_group": trace.get("caller_group", "default"),
            }
            admission = self.server.store.try_begin_request(
                record["id"],
                max_concurrent,
                request=fairness_payload,
                fairness={},
            )
            if not admission.get("ok"):
                return {
                    "allowed": False,
                    "reason": str(admission.get("reason") or "account_capacity_exhausted"),
                }
            lease = _StoreAttemptLease(record["id"], request_id, self.server.store)
            attempt_leases[request_id] = lease
            return lease

        def dispatch(context: Any) -> AttemptResult:
            record = record_for(context.target)
            endpoint = self._endpoint_for(record) if record else None
            if not record or not endpoint or str(endpoint.kind).lower() != "openai":
                return AttemptResult(
                    failure=FailureClass(
                        reason=FailureReason.CAPABILITY_UNSUPPORTED,
                        scope=FailureScope.MODEL,
                        status_code=400,
                    ),
                    status_code=400,
                )
            request_id = f"{trace.get('request_instance_id', context.trace_id)}:{context.ordinal}"
            lease = attempt_leases.get(request_id)
            if lease is None:
                return AttemptResult(
                    failure=FailureClass(
                        reason=FailureReason.UNKNOWN,
                        scope=FailureScope.NONE,
                        status_code=503,
                    ),
                    status_code=503,
                )
            attempt_ok = False
            attempt_error: str | None = None
            attempt_body = dict(body)
            if "max_completion_tokens" not in attempt_body:
                attempt_body, _warnings = _apply_policy_token_defaults(attempt_body, record, self._policy_for(record))
            upstream_body = self._prepare_upstream_body(attempt_body, record, endpoint)
            headers = {"Content-Type": "application/json"}
            headers.update(self.server.auth_cache.auth_headers(endpoint))
            headers["X-Citadel-Trace-Id"] = context.trace_id
            headers["X-Citadel-Attempt-Id"] = f"{context.trace_id}:{context.ordinal}"
            url = (endpoint.base_url if local_only else record["endpoint"]).rstrip("/") + "/chat/completions"
            req = urllib.request.Request(
                url,
                data=json.dumps(upstream_body).encode(),
                headers=headers,
                method="POST",
            )
            try:
                # Local lanes cannot redirect a request (or use an ambient
                # HTTP proxy) to a cloud endpoint after admission.
                open_request = _local_http_opener().open if local_only else urllib.request.urlopen
                with self._observed_open(
                    req, opener=open_request, endpoint=endpoint, trace=trace, record=record, model=record.get("route_model"),
                    # Timeout replay is prohibited: reserving half for a
                    # fallback that cannot run would only truncate healthy work.
                    timeout=context.timeout_seconds or self.server.proxy_timeout,
                ) as response:
                    if local_only:
                        raw = _read_local_response(response, plan.deadline_at_monotonic)
                    else:
                        raw = response.read()
                    payload = json.loads(raw.decode("utf-8", "ignore") or "{}")
                    observed_attempt = getattr(response, 'attempt', None)
                    if observed_attempt is not None:
                        observed_attempt.observe(payload)
                if not isinstance(payload, dict) or (local_only and not (
                    isinstance(payload.get("choices"), list) and payload["choices"]
                    and all(isinstance(c, dict) and isinstance(c.get("message"), dict) for c in payload["choices"])
                )):
                    attempt_error = "malformed_response"
                    return AttemptResult(
                        failure=FailureClass(
                            reason=FailureReason.UNKNOWN,
                            scope=FailureScope.NONE,
                            status_code=502,
                        ),
                        status_code=502,
                    )
                attempt_ok = True
                if local_only:
                    self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, error=None)
                return AttemptResult(response=payload, status_code=200)
            except urllib.error.HTTPError as exc:
                try:
                    exc.read()
                finally:
                    exc.close()
                if exc.code in {401, 403}:
                    self.server.auth_cache.invalidate(endpoint)
                failure = classify_status_failure(
                    int(exc.code),
                    before_commit=True,
                    retry_after_ms=retry_after_ms(exc.headers),
                )
                attempt_error = failure.reason.value
                return AttemptResult(failure=failure, status_code=int(exc.code))
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", None)
                if isinstance(reason, (TimeoutError, OSError)) and isinstance(reason, TimeoutError):
                    failure = FailureClass(
                        reason=FailureReason.AMBIGUOUS,
                        scope=FailureScope.NONE,
                        ambiguous=True,
                        status_code=504,
                    )
                else:
                    failure = FailureClass(
                        reason=FailureReason.CONNECTION_ERROR,
                        scope=FailureScope.FAILURE_DOMAIN,
                        retryable=True,
                        status_code=502,
                    )
                attempt_error = failure.reason.value
                return AttemptResult(failure=failure, status_code=failure.status_code)
            except TimeoutError:
                failure = FailureClass(
                    reason=FailureReason.AMBIGUOUS,
                    scope=FailureScope.NONE,
                    ambiguous=True,
                    status_code=504,
                )
                attempt_error = failure.reason.value
                return AttemptResult(failure=failure, status_code=504)
            except (OSError, ConnectionError):
                failure = FailureClass(
                    reason=FailureReason.CONNECTION_ERROR,
                    scope=FailureScope.FAILURE_DOMAIN,
                    retryable=True,
                    status_code=502,
                )
                attempt_error = failure.reason.value
                return AttemptResult(failure=failure, status_code=502)
            except Exception:
                failure = FailureClass(
                    reason=FailureReason.UNKNOWN,
                    scope=FailureScope.NONE,
                    status_code=502,
                )
                attempt_error = failure.reason.value
                return AttemptResult(failure=failure, status_code=502)
            finally:
                attempt_leases.pop(request_id, None)
                lease.finish(ok=attempt_ok, error=attempt_error)

        router = FailoverRouter(
            hooks=RouterHooks(
                readiness=readiness,
                throttle=throttle,
                fairness=fairness,
                acquire_attempt=acquire_attempt,
            ),
            circuit_registry=self.server.circuit_registry,
        )
        result = router.execute(plan, body, dispatch)
        result_headers = dict(result.headers)
        result_headers.setdefault("X-Citadel-Trace-Id", trace["trace_id"])
        trace.update({
            "model_resolved": primary["id"],
            "upstream_model": primary.get("route_model"),
            "final_model": result.final_model,
            "failover_count": result.failover_count,
            "routing": dict(result.trace),
            "status": result.status_code or (200 if result.success else 502),
            "ok": result.success,
            "error_type": None if result.success else (result.final_reason or "upstream_error"),
            "latency_ms": int((time.time() - started) * 1000),
        })
        if result.success and isinstance(result.response, dict):
            trace["usage"] = result.response.get("usage") or {}
        self._save_trace(trace)
        if local_only:
            result_headers["X-Citadel-Cloud-Fallback"] = "disabled"
            if not result.success:
                failure_status = result.status_code if result.status_code and result.status_code >= 400 else 503
                _json_response(self, failure_status, {"error": {
                    "type": "citadel_local_routing_failed",
                    "code": "local_models_unavailable",
                    "message": "Local AI request failed: DeepSeek could not complete this request, and the Enterprise Qwen fallback did not produce a response. Fallback may be skipped when unavailable, incompatible, or unsafe to retry. No cloud fallback was used.",
                    "trace_id": trace["trace_id"], "retryable": bool(result.failure and result.failure.safe_to_retry),
                    "cloud_fallback_used": False,
                    "reason": result.final_reason,
                    "routing": dict(result.trace),
                }}, headers=result_headers)
                return
            if isinstance(result.response, dict):
                result.response["citadel"] = {
                    "fallback_used": result.final_model != alias.target,
                    "requested_model": requested, "final_model": result.final_model,
                    "cloud_fallback_used": False, "trace_id": trace["trace_id"],
                    "message": "Fallback used: DeepSeek was unavailable; Enterprise Qwen 3.8 27B answered." if result.final_model != alias.target else "",
                }
                if downstream_stream:
                    payload = result.response
                    common = {"id": payload.get("id", trace["trace_id"]), "object": "chat.completion.chunk", "created": payload.get("created", int(time.time())), "model": payload.get("model"), "citadel": payload["citadel"]}
                    choices = payload.get("choices", [])
                    deltas = []
                    for choice in choices:
                        delta = dict(choice.get("message") or {})
                        if delta.get("tool_calls"):
                            delta["tool_calls"] = [dict(call, index=index) for index, call in enumerate(delta["tool_calls"])]
                        chunk_choice = {"index": choice.get("index", 0), "delta": delta, "finish_reason": None}
                        if "logprobs" in choice:
                            chunk_choice["logprobs"] = choice["logprobs"]
                        deltas.append(chunk_choice)
                    _sse_response(self, [dict(common, choices=deltas), dict(common, choices=[{"index": c.get("index", 0), "delta": {}, "finish_reason": c.get("finish_reason", "stop")} for c in choices], usage=payload.get("usage", {}))], headers=result_headers)
                    return
        if result.success and isinstance(result.response, dict):
            _json_response(self, result.status_code or 200, result.response, headers=result_headers)
            return
        if result.outcome == "exhausted" and isinstance(result.response, dict):
            _json_response(self, result.status_code or 503, result.response, headers=result_headers)
            return
        failure = result.failure or FailureClass(status_code=result.status_code or 502)
        _write_classified_error(
            self,
            {
                "status": result.status_code or failure.status_code or 502,
                "error_type": failure.reason.value,
                "retryable": False,
                "retry_after_ms": failure.retry_after_ms,
                "upstream_status": failure.status_code,
                "hint": "upstream request failed before client commitment",
            },
            model=requested,
            trace_id=trace["trace_id"],
            stage="failover",
            extra={
                "final_model": result.final_model,
                "failover_count": result.failover_count,
            },
            response_headers_override=result_headers,
        )

    def _proxy_completion(self, upstream_path: str, inbound: str = "chat") -> None:
        body = self._read_body()
        requested = str(body.get("model") or "")
        trace = self._trace_context(f"/v1/{upstream_path}", body)
        if inbound != "chat":
            trace["inbound_dialect"] = inbound
        started = time.time()
        record, alias = self._resolve_public_model(requested)
        trace["alias_target"] = alias.target if alias else None
        if not record or not record.get("routeable"):
            trace.update({"status": 404, "ok": False, "error_type": "model_not_routeable", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(self, 404, {"error": {"type": "model_not_routeable", "model": requested, "stage": "route"}}, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
            return
        if alias is not None and is_typed_decision_record(record):
            self._reject_decision_only_model(
                requested=requested,
                path=f"/v1/{upstream_path}",
                trace=trace,
                started=started,
            )
            return
        # The legacy proxy below owns admission, accounting, translation, and
        # the final downstream write.  An active policy must not be allowed to
        # fall through to that one-target path and silently claim failover.
        # Observe remains primary-only (no additional upstream request) until
        # static candidate evaluation and its side-effect-free attempt
        # executor are wired here.
        failover_decision = self.server.http_failover.evaluate(
            alias,
            api_kind=(
                "chat_completions"
                if inbound == "chat" and upstream_path == "chat/completions"
                else "completions"
                if inbound == "chat"
                else "messages"
            ),
            streaming=body.get("stream") is True,
        )
        trace.update(failover_decision.trace_fields())
        if failover_decision.blocked:
            trace.update({
                "status": failover_decision.status or 503,
                "ok": False,
                "error_type": failover_decision.error_type or "citadel_failover_not_wired",
                "latency_ms": int((time.time() - started) * 1000),
            })
            self._save_trace(trace)
            _json_response(
                self,
                failover_decision.status or 503,
                failover_decision.error_payload(trace["trace_id"]),
                headers={
                    "X-Citadel-Trace-Id": trace["trace_id"],
                    "X-Citadel-Error-Type": failover_decision.error_type or "citadel_failover_not_wired",
                },
            )
            return
        if failover_decision.action == "observe":
            try:
                self.server.store.record_event(
                    "failover_observe_primary_only",
                    {
                        "trace_id": trace["trace_id"],
                        "model_id": record["id"],
                        "reason": failover_decision.reason,
                    },
                )
            except Exception:
                pass
        if inbound == "anthropic":
            inbound_endpoint = self._endpoint_for(record)
            inbound_kind = (inbound_endpoint.kind if inbound_endpoint else "openai").lower()
            if inbound_kind != "anthropic-messages":
                # v1 scope: /v1/messages is passthrough-only. Cross-dialect
                # translation (Anthropic inbound -> OpenAI/Google upstream)
                # is not implemented yet; those models remain reachable via
                # /v1/chat/completions.
                trace.update({"status": 400, "ok": False, "error_type": "unsupported_inbound_translation", "latency_ms": int((time.time() - started) * 1000)})
                self._save_trace(trace)
                _json_response(
                    self,
                    400,
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": (
                                f"model '{requested}' is served by a '{inbound_kind}' upstream; "
                                "/v1/messages only routes to anthropic-messages upstreams. "
                                "Use /v1/chat/completions for this model."
                            ),
                        },
                    },
                    headers={"X-Citadel-Trace-Id": trace["trace_id"]},
                )
                return
        if failover_decision.action == "active":
            self._proxy_active_chat_failover(
                body,
                requested,
                alias,
                record,
                trace,
                started,
            )
            return
        trace.update({"model_resolved": record["id"], "upstream_model": record.get("route_model")})
        policy = self._policy_for(record)
        body, token_warnings = _apply_policy_token_defaults(body, record, policy)
        if token_warnings:
            trace["token_budget_warnings"] = token_warnings
            trace["max_tokens_effective"] = body.get("max_tokens")
            try:
                self.server.store.record_event(
                    "token_budget_warning",
                    {
                        "trace_id": trace["trace_id"],
                        "model": requested,
                        "warnings": token_warnings,
                        "max_tokens_effective": body.get("max_tokens"),
                    },
                )
            except Exception:
                pass
        effective_max_concurrent = _effective_max_concurrent(
            policy.max_concurrent_requests,
            alias,
            self.server.config.concurrency_floor,
        )
        trace["max_concurrent_requests"] = effective_max_concurrent
        fairness = _fairness_for_model(self.server.config, requested, record, alias)
        trace["traffic_class"] = _traffic_class_from_trace(trace)
        trace["caller_group"] = _caller_group_from_trace(trace)
        queue_timeout_seconds = max(
            0.0,
            _class_queue_seconds(fairness, str(trace["traffic_class"]), "queue_timeout_seconds", 0.0),
        )
        queue_poll_seconds = max(
            0.05,
            _class_queue_seconds(fairness, str(trace["traffic_class"]), "queue_poll_seconds", 0.25),
        )
        managed_cold_load = bool(policy.load_command) or is_ollama_record(record)
        if managed_cold_load and not (record.get("healthy") and record.get("loaded") and record.get("state") in {"ready", "idle", "busy"}):
            gate = evaluate_ram_gate(
                macos_memory_status(),
                _effective_ram_gate(self.server.config.ram_gate, policy),
            )
            if not gate.get("ok"):
                trace.update({"status": 503, "ok": False, "error_type": "ram_gate_blocked", "latency_ms": int((time.time() - started) * 1000)})
                self._save_trace(trace)
                _json_response(self, 503, {"error": {"type": "ram_gate_blocked", "model": requested, "stage": "ram_gate", "detail": gate, "retryable": True}}, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
                return
            with self.server.load_lock:
                fresh_record = self._find_record(record["id"]) or record
                result = ensure_ready_in_scope(self.server.store, fresh_record, policy)
                self.server.store.record_event("proxy_ensure_ready", {"model_id": record["id"], "result": result})
                if not result.get("ok"):
                    self.server.store.update_model_payload(record["id"], healthy=False, loaded=False, state="failed", error=json.dumps(result, sort_keys=True)[:1000], last_error_at=time.time())
                    trace.update({"status": 503, "ok": False, "error_type": "local_model_unavailable", "latency_ms": int((time.time() - started) * 1000)})
                    self._save_trace(trace)
                    _json_response(self, 503, {"error": {"type": "local_model_unavailable", "model": requested, "stage": result.get("stage"), "detail": result, "retryable": True}}, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
                    return
                self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
                record = self._find_record(record["id"]) or record
        throttle_gate = self.server.store.evaluate_throttle_gate(
            record["id"],
            self.server.config.storm_429_threshold,
            self.server.config.storm_cooldown_seconds,
            window_seconds=self.server.config.storm_429_window_seconds,
        )
        if throttle_gate.get("throttled"):
            retry_after_ms = int(float(throttle_gate.get("retry_after_seconds") or 0.0) * 1000)
            trace.update({"status": 503, "ok": False, "error_type": "model_throttled", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _write_classified_error(
                self,
                {
                    "status": 503,
                    "error_type": "model_throttled",
                    "retryable": True,
                    "retry_after_ms": retry_after_ms,
                    "hint": "recent 429 storm detected; backing off this model briefly to let the upstream drain",
                    "upstream_status": 429,
                },
                model=requested,
                trace_id=trace["trace_id"],
                stage="throttle_gate",
                extra={
                    "recent_429_count": int(throttle_gate.get("recent_429_count") or 0),
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": max(0, effective_max_concurrent - int(record.get("active_requests", 0) or 0)),
                },
            )
            return
        queue_started = time.time()
        queue_attempts = 0
        queue_deadline = queue_started + queue_timeout_seconds
        begin_result: dict[str, Any] = {}
        while True:
            queue_attempts += 1
            begin_result = self._try_begin_request_guarded(
                record,
                effective_max_concurrent,
                trace,
                fairness,
                managed_cold_load,
            )
            if begin_result.get("ok"):
                break
            if queue_timeout_seconds <= 0 or time.time() >= queue_deadline:
                break
            time.sleep(min(queue_poll_seconds, max(0.0, queue_deadline - time.time())))
        queue_wait_ms = int((time.time() - queue_started) * 1000)
        if queue_attempts > 1 or queue_wait_ms > 0:
            trace["queue_attempts"] = queue_attempts
            trace["queue_wait_ms"] = queue_wait_ms
        if begin_result.get("reason") == "residency_changed":
            trace.update({"status": 503, "ok": False, "error_type": "residency_changed", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(
                self,
                503,
                {"error": {"type": "residency_changed", "model": requested, "stage": "exclusive_scope", "detail": begin_result, "retryable": True}},
                headers={"X-Citadel-Trace-Id": trace["trace_id"]},
            )
            return
        if not begin_result.get("ok"):
            fairness_reason = begin_result.get("reason") or ""
            is_fairness_reject = (
                fairness_reason in {"reserved_capacity", "caller_busy"}
                or (fairness_reason.endswith("_busy") and fairness_reason != "model_busy")
            )
            storm: dict[str, Any] = {}
            if not is_fairness_reject:
                storm = self.server.store.record_429(
                    record["id"],
                    window_seconds=self.server.config.storm_429_window_seconds,
                    threshold=self.server.config.storm_429_threshold,
                    cooldown_seconds=self.server.config.storm_cooldown_seconds,
                )
            storm_triggered = bool(storm) and int(storm.get("recent_429_count") or 0) >= int(self.server.config.storm_429_threshold)
            retry_after_ms = max(1000, int(float(storm.get("retry_after_seconds") or 0.0) * 1000))
            error_status = 503 if storm_triggered else 429
            if storm_triggered:
                error_type = "model_throttled"
            elif is_fairness_reject:
                error_type = fairness_reason
            else:
                error_type = "model_busy"
            if is_fairness_reject:
                hint = (
                    f"fairness policy rejected this request ({fairness_reason}); "
                    f"reduce per-{trace.get('traffic_class') or 'interactive'} burst or wait for a slot"
                )
            elif storm_triggered:
                hint = "recent 429 storm detected; backing off this model briefly to let the upstream drain"
            else:
                hint = "Citadel concurrency gate is full for this model; back off briefly"
            recent_429_count = int(storm.get("recent_429_count") or 0)
            trace.update({"status": error_status, "ok": False, "error_type": error_type, "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _write_classified_error(
                self,
                {
                    "status": error_status,
                    "error_type": error_type,
                    "retryable": True,
                    "retry_after_ms": retry_after_ms,
                    "hint": hint,
                    "upstream_status": 429,
                },
                model=requested,
                trace_id=trace["trace_id"],
                stage="concurrency_gate",
                extra={
                    "active_requests": int(begin_result.get("active_requests", 0) or 0),
                    "active_callers": begin_result.get("active_callers") or {},
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": 0,
                    "recent_429_count": recent_429_count,
                    "fairness_reason": fairness_reason,
                    "traffic_class": trace.get("traffic_class"),
                    "caller_group": trace.get("caller_group"),
                    "queue_attempts": queue_attempts,
                    "queue_wait_ms": queue_wait_ms,
                    "reserved_gap": begin_result.get("reserved_gap"),
                    "active_caller_group": begin_result.get("active_caller_group"),
                    "active_class": begin_result.get("active_class"),
                },
            )
            return
        ok = False
        error: str | None = None
        endpoint: EndpointConfig | None = None
        try:
            endpoint = self._endpoint_for(record)
            kind = (endpoint.kind if endpoint else "openai").lower()
            if record.get("id") in self.server.codex_adapters:
                kind = "codex_app_server"
            compat = _compat(endpoint)
            # Auth headers are resolved per upstream attempt inside
            # `_open_upstream` (credential pools may rotate accounts); the
            # dispatch branches below only add request-specific headers.
            headers = {"Content-Type": "application/json"}
            route_model = str(record.get("route_model") or "")

            def _request_for(url: str, payload: dict[str, Any], extra: dict[str, str] | None = None) -> Any:
                # Precedence (lowest → highest): Content-Type, endpoint static
                # + auth headers, request-specific extras — identical to the
                # pre-pool ordering.
                data = json.dumps(payload).encode()

                def make(auth_headers: dict[str, str]) -> urllib.request.Request:
                    merged = dict(headers)
                    merged.update(auth_headers)
                    if extra:
                        merged.update(extra)
                    return urllib.request.Request(url, data=data, headers=merged, method="POST")

                return make

            if kind == "codex_app_server" and inbound == "chat":
                authorization_group = self.server.codex_route_groups.get(record["id"])
                if not isinstance(authorization_group, str) or not authorization_group.strip():
                    # A directly injected Codex adapter is untrusted until its
                    # route has explicit authorization metadata.  Missing
                    # metadata must not silently turn authorization off.
                    error = "codex_authorization_metadata_missing"
                    trace.update({"status": 403, "ok": False, "error_type": error})
                    _json_response(
                        self,
                        403,
                        {"error": {"type": error, "message": "Codex route authorization metadata is required"}},
                        headers={"X-Citadel-Trace-Id": trace["trace_id"]},
                    )
                    return
                from .failover_policy import authorize_group, resolve_trusted_principal
                principal = resolve_trusted_principal(
                    self.server.principal_resolver,
                    self,
                    client_headers=self.headers,
                )
                decision = authorize_group(principal, authorization_group)
                if not decision.allowed:
                    error = "codex_authorization_denied"
                    trace.update({"status": 403, "ok": False, "error_type": error})
                    _json_response(
                        self,
                        403,
                        {"error": {"type": error, "message": "Codex route access denied"}},
                        headers={"X-Citadel-Trace-Id": trace["trace_id"]},
                    )
                    return
                adapter = self.server.codex_adapters.get(record["id"])
                if adapter is None:
                    adapter = self.server.codex_adapters.get(
                        f"{record.get('provider')}/{record.get('route_model')}"
                    )
                if adapter is None:
                    raise RuntimeError("codex_adapter_unavailable")
                # The public alias is for callers only; app-server receives
                # the canonical model id selected by Citadel.
                codex_body = dict(body)
                codex_body["model"] = record["route_model"]
                codex_body["_citadel_trace_id"] = trace["trace_id"]
                if body.get("stream") is True:
                    stream = adapter.chat_completions(codex_body, stream=True)
                    try:
                        response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                        trace.update({"status": 200, "stream": True})
                        trace.update(
                            _sse_stream_response(
                                self,
                                stream,
                                headers=response_headers,
                                trace_payload_hashes=self.server.config.trace_payload_hashes,
                            )
                        )
                        ok = True
                    finally:
                        closer = getattr(stream, "close", None)
                        if callable(closer):
                            closer()
                else:
                    response_obj = adapter.chat_completions(codex_body, stream=False)
                    if not isinstance(response_obj, dict):
                        raise RuntimeError("codex_response_malformed")
                    ok = True
                    trace.update({
                        "status": 200,
                        "usage": response_obj.get("usage") or {},
                        **self._trace_response_hash(response_obj),
                    })
                    _json_response(
                        self,
                        200,
                        response_obj,
                        headers={"X-Citadel-Trace-Id": trace["trace_id"]},
                        served=True,
                    )
            elif inbound == "anthropic":
                # Passthrough: client and upstream both speak Anthropic
                # Messages. Forward the body verbatim (model rewritten to the
                # upstream route id) so tool_use/tool_result blocks, thinking
                # blocks, cache_control, stop_reason, and usage survive
                # untouched. Cross-dialect targets were rejected before the
                # concurrency gate.
                upstream_body = dict(body)
                upstream_body["model"] = record["route_model"]
                client_beta = self.headers.get("anthropic-beta")
                extra_headers = {"anthropic-beta": client_beta} if client_beta else None
                url_base = record["endpoint"].rstrip("/")
                url = url_base + ("/messages" if url_base.endswith("/v1") else "/v1/messages")
                response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                if token_warnings:
                    response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                try:
                    with self._open_upstream(endpoint, _request_for(url, upstream_body, extra_headers), model=route_model, trace=trace) as r:
                        if body.get("stream") is True:
                            trace.update({"status": r.status, "stream": True})
                            _relay_stream_response(self, r, headers=response_headers)
                            ok = 200 <= r.status < 300
                        else:
                            response = r.read()
                            ok = 200 <= r.status < 300
                            trace.update({"status": r.status, **self._trace_response_hash(response)})
                            try:
                                trace["usage"] = _usage_from_response(json.loads(response.decode("utf-8", "ignore") or "{}"))
                            except Exception:
                                trace["usage"] = {}
                            self.send_response(r.status)
                            self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
                            for key, value in response_headers.items():
                                self.send_header(key, value)
                            self.send_header("Content-Length", str(len(response)))
                            self.end_headers()
                            self._write_buffered_upstream(r, response)
                except urllib.error.HTTPError as exc:
                    # Passthrough fidelity: forward the Anthropic error
                    # envelope and status verbatim instead of reshaping it
                    # into Citadel's classified error form.
                    response = exc.read()
                    if endpoint and exc.code in {401, 403}:
                        self.server.auth_cache.invalidate(endpoint)
                    if int(exc.code) == 429:
                        self.server.store.record_429(
                            record["id"],
                            window_seconds=self.server.config.storm_429_window_seconds,
                            threshold=self.server.config.storm_429_threshold,
                            cooldown_seconds=self.server.config.storm_cooldown_seconds,
                        )
                    error = f"upstream_error:{exc.code}"
                    trace.update({"status": int(exc.code), "error_type": "upstream_error", **self._trace_response_hash(response)})
                    self.send_response(exc.code)
                    self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json")
                    for key, value in response_headers.items():
                        self.send_header(key, value)
                    retry_after = exc.headers.get("retry-after") if exc.headers else None
                    if retry_after:
                        self.send_header("retry-after", retry_after)
                    self.send_header("Content-Length", str(len(response)))
                    self.end_headers()
                    self.wfile.write(response)
            elif kind in {"openai-responses", "azure-openai-responses"}:
                input_items = _responses_input_items(body.get("messages") or [])
                instructions: str | None = None
                if compat.system_as_instructions:
                    # Upstreams like xAI's Grok CLI proxy reject system items
                    # in `input`; lift them into top-level `instructions`.
                    system_texts = [
                        part.get("text", "")
                        for item in input_items
                        if item.get("type") == "message" and item.get("role") == "system"
                        for part in item.get("content") or []
                        if isinstance(part, dict) and part.get("text")
                    ]
                    input_items = [
                        item for item in input_items
                        if not (item.get("type") == "message" and item.get("role") == "system")
                    ]
                    if system_texts:
                        instructions = "\n\n".join(system_texts)
                if not input_items:
                    input_items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": _chat_text(body)}]}]
                upstream_body: dict[str, Any] = {"model": record["route_model"], "input": input_items}
                if instructions:
                    upstream_body["instructions"] = instructions
                if body.get("max_tokens") is not None:
                    upstream_body["max_output_tokens"] = body.get("max_tokens")
                if body.get("temperature") is not None and compat.supports_temperature:
                    upstream_body["temperature"] = body.get("temperature")
                reasoning = _reasoning_payload_from_chat_body(body)
                if reasoning is not None:
                    upstream_body["reasoning"] = reasoning
                    upstream_body.setdefault("include", ["reasoning.encrypted_content"])
                chat_tools = body.get("tools")
                if isinstance(chat_tools, list) and chat_tools:
                    translated = [t for t in (_translate_tool(t) for t in chat_tools) if t is not None]
                    if translated:
                        upstream_body["tools"] = translated
                chat_tool_choice = _translate_tool_choice(body.get("tool_choice"))
                if chat_tool_choice is not None:
                    upstream_body["tool_choice"] = chat_tool_choice
                if body.get("parallel_tool_calls") is not None:
                    upstream_body["parallel_tool_calls"] = body.get("parallel_tool_calls")
                if endpoint and endpoint.params:
                    upstream_body = {**endpoint.params, **upstream_body}
                url = record["endpoint"].rstrip("/") + "/responses"
                with self._open_upstream(endpoint, _request_for(url, upstream_body), model=route_model, trace=trace) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                content, tool_calls = _extract_responses_result(payload)
                usage = _normalize_responses_usage(payload.get("usage") or {})
                response_obj = _openai_chat_response(record, content, usage)
                if tool_calls:
                    response_obj["choices"][0]["message"]["tool_calls"] = tool_calls
                    response_obj["choices"][0]["finish_reason"] = "tool_calls"
                ok = True
                trace.update({"status": 200, "usage": response_obj.get("usage") or {}, **self._trace_response_hash(response_obj)})
                if body.get("stream"):
                    completion_id = "citadel-" + str(int(time.time() * 1000))
                    base_delta: dict[str, Any] = {"role": "assistant"}
                    if content:
                        base_delta["content"] = content
                    if tool_calls:
                        base_delta["tool_calls"] = [
                            {
                                "index": idx,
                                "id": tc["id"],
                                "type": "function",
                                "function": {"name": tc["function"]["name"], "arguments": ""},
                            }
                            for idx, tc in enumerate(tool_calls)
                        ]
                    # R4 (Fable 10x): compute `created` once per request so all
                    # SSE chunks in this stream share the same timestamp.
                    stream_created = int(time.time())
                    base_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": stream_created,
                        "model": record["route_model"],
                        "choices": [{"index": 0, "delta": base_delta}],
                    }
                    intermediate_chunks: list[dict[str, Any]] = []
                    for idx, tc in enumerate(tool_calls):
                        intermediate_chunks.append(
                            {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": stream_created,
                                "model": record["route_model"],
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"tool_calls": [{"index": idx, "function": {"arguments": tc["function"]["arguments"]}}]},
                                    }
                                ],
                            }
                        )
                    final_reason = "tool_calls" if tool_calls else "stop"
                    stop_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": stream_created,
                        "model": record["route_model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": final_reason}],
                    }
                    if usage:
                        stop_chunk["usage"] = usage
                    response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                    if token_warnings:
                        response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                    _sse_response(self, [base_chunk, *intermediate_chunks, stop_chunk], headers=response_headers)
                else:
                    response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                    if token_warnings:
                        response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                    _json_response(self, 200, response_obj, headers=response_headers, served=True)
            elif kind == "google-generative-ai":
                key = self.server.auth_cache.resolve_api_key(endpoint) if endpoint else None
                if not key:
                    raise RuntimeError("missing_google_api_key")
                contents = []
                system_parts = []
                for message in body.get("messages") or []:
                    if not isinstance(message, dict):
                        continue
                    role = message.get("role", "user")
                    text = _message_text(message.get("content"))
                    if role in {"system", "developer"}:
                        system_parts.append({"text": text})
                    elif text:
                        contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]})
                upstream_body: dict[str, Any] = {"contents": contents or [{"role": "user", "parts": [{"text": _chat_text(body)}]}]}
                if system_parts:
                    upstream_body["systemInstruction"] = {"parts": system_parts}
                generation_config: dict[str, Any] = {}
                is_lyria = str(record["route_model"]).startswith("lyria-")
                if is_lyria:
                    # Lyria music generation returns MP3/WAV inlineData alongside
                    # timed-lyrics text; request both modalities explicitly.
                    generation_config["responseModalities"] = ["AUDIO", "TEXT"]
                if body.get("max_tokens") is not None and not is_lyria:
                    # Token caps are meaningless for fixed-length music generation
                    # and upstream returns HTTP 500 when maxOutputTokens is set.
                    generation_config["maxOutputTokens"] = body.get("max_tokens")
                if body.get("temperature") is not None:
                    generation_config["temperature"] = body.get("temperature")
                thinking_config = _gemini_thinking_config_from_chat_body(body, route_model=record["route_model"])
                if thinking_config:
                    # Starve-proof: never let a thinking budget eat the entire
                    # output cap (empty-content responses). If the caller-capped
                    # maxOutputTokens leaves no room for content after thinking,
                    # disable budgeted thinking for this request.
                    capped_max = generation_config.get("maxOutputTokens")
                    if isinstance(capped_max, int) and capped_max > 0:
                        budget = thinking_config.get("thinkingBudget")
                        if isinstance(budget, int) and capped_max <= budget + 32:
                            thinking_config = {"thinkingBudget": 0, "includeThoughts": False}
                    generation_config["thinkingConfig"] = thinking_config
                if generation_config:
                    upstream_body["generationConfig"] = generation_config
                url = record["endpoint"].rstrip("/") + f"/models/{record['route_model']}:generateContent?" + urlencode({"key": key})
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers={"Content-Type": "application/json"}, method="POST")
                with self._observed_open(req, timeout=self.server.proxy_timeout, endpoint=endpoint, trace=trace, record=record, model=record.get("route_model")) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                ok = True
                response_obj = _openai_chat_response(record, _extract_google_text(payload), payload.get("usageMetadata") or {})
                if is_lyria:
                    audio_part = _extract_google_audio(payload)
                    if audio_part:
                        response_obj["choices"][0]["message"]["audio"] = audio_part
                trace.update({"status": 200, "usage": response_obj.get("usage") or {}, **self._trace_response_hash(response_obj)})
                response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                if token_warnings:
                    response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                if body.get("stream"):
                    # Google generateContent is driven non-streaming upstream, but
                    # stream=true clients (Hermes) require a real SSE stream: a
                    # buffered JSON body parses as zero events -> EmptyStreamError
                    # -> caller-side model fallback. Shim via _sse_response, same
                    # pattern as the openai-responses branch.
                    stream_created = int(time.time())
                    stream_id = response_obj.get("id") or "chatcmpl-%d" % stream_created
                    chunks = [
                        {
                            "id": stream_id,
                            "object": "chat.completion.chunk",
                            "created": stream_created,
                            "model": record["route_model"],
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": response_obj["choices"][0]["message"].get("content") or ""}}],
                        },
                        {
                            "id": stream_id,
                            "object": "chat.completion.chunk",
                            "created": stream_created,
                            "model": record["route_model"],
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                    ]
                    if response_obj.get("usage"):
                        chunks[-1]["usage"] = response_obj["usage"]
                    _sse_response(self, chunks, headers=response_headers)
                else:
                    _json_response(self, 200, response_obj, headers=response_headers, served=True)
            elif kind == "google-interactions":
                # Gemini Interactions API (e.g. gemini-omni-1.1-flash), which
                # rejects generateContent ("This model only supports
                # Interactions API"). Map OpenAI chat -> {"model", "input"} and
                # extract text from steps[].content[].text (type=model_output).
                key = self.server.auth_cache.resolve_api_key(endpoint) if endpoint else None
                if not key:
                    raise RuntimeError("missing_google_api_key")
                chat_texts: list[str] = []
                system_text: list[str] = []
                for message in body.get("messages") or []:
                    if not isinstance(message, dict):
                        continue
                    role = message.get("role", "user")
                    text = _message_text(message.get("content"))
                    if role in {"system", "developer"}:
                        system_text.append(text)
                    elif text:
                        chat_texts.append(text)
                prompt = "\n".join(chat_texts) or _chat_text(body)
                upstream_body: dict[str, Any] = {"model": record["route_model"], "input": prompt}
                # Interactions API (v1beta) accepts only model/input/
                # system_instruction/tools/response_format at the top level;
                # max_tokens/temperature are NOT supported parameters.
                system_instruction = "\n".join([t for t in system_text if t])
                if system_instruction:
                    upstream_body["system_instruction"] = system_instruction
                url = record["endpoint"].rstrip("/") + "/interactions"
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
                with self._observed_open(req, timeout=self.server.proxy_timeout, endpoint=endpoint, trace=trace, record=record, model=record.get("route_model")) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                texts: list[str] = []
                for step in payload.get("steps") or []:
                    if isinstance(step, dict) and step.get("type") == "model_output":
                        for part in step.get("content") or []:
                            if isinstance(part, dict) and part.get("type") == "text" and part.get("text") is not None:
                                texts.append(str(part["text"]))
                usage_meta = payload.get("usage") or {}
                usage_map = {
                    "promptTokenCount": usage_meta.get("total_input_tokens"),
                    "candidatesTokenCount": usage_meta.get("total_output_tokens"),
                    "totalTokenCount": usage_meta.get("total_tokens"),
                }
                response_obj = _openai_chat_response(record, "".join(texts), usage_map)
                trace.update({"status": 200, "usage": response_obj.get("usage") or {}, **self._trace_response_hash(response_obj)})
                response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                if token_warnings:
                    response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                _json_response(self, 200, response_obj, headers=response_headers, served=True)
            elif kind == "google-veo-predict":
                # Veo 3.1 video generation via predictLongRunning. Text-prompt
                # chat requests start an operation; the operation name is
                # returned in the assistant message (clients poll upstream).
                key = self.server.auth_cache.resolve_api_key(endpoint) if endpoint else None
                if not key:
                    raise RuntimeError("missing_google_api_key")
                prompt = _chat_text(body)
                upstream_body = {
                    "instances": [{"prompt": prompt}],
                    "parameters": {"aspectRatio": str(body.get("aspect_ratio") or "16:9")},
                }
                url = record["endpoint"].rstrip("/") + f"/models/{record['route_model']}:predictLongRunning"
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
                with self._observed_open(req, timeout=self.server.proxy_timeout, endpoint=endpoint, trace=trace, record=record, model=record.get("route_model")) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                op_name = str(payload.get("name") or "")
                response_obj = _openai_chat_response(record, json.dumps({"operation": op_name, "status": "started", "poll": f"{record['endpoint'].rstrip('/')}/{op_name}"}) if op_name else json.dumps(payload))
                trace.update({"status": 200, "usage": response_obj.get("usage") or {}, **self._trace_response_hash(response_obj)})
                response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                if token_warnings:
                    response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                _json_response(self, 200, response_obj, headers=response_headers, served=True)
            elif kind == "anthropic-messages":
                messages = []
                system_text = []
                for message in body.get("messages") or []:
                    if not isinstance(message, dict):
                        continue
                    role = message.get("role", "user")
                    if role in {"system", "developer"}:
                        text = _message_text(message.get("content"))
                        if text:
                            system_text.append(text)
                        continue
                    if role == "tool":
                        tool_call_id = message.get("tool_call_id")
                        if isinstance(tool_call_id, str) and tool_call_id:
                            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_call_id, "content": _message_text(message.get("content"))}]})
                        continue
                    if role == "assistant" and message.get("tool_calls"):
                        content_parts: list[dict[str, Any]] = []
                        text = _message_text(message.get("content"))
                        if text:
                            content_parts.append({"type": "text", "text": text})
                        for idx, call in enumerate(message.get("tool_calls") or []):
                            if not isinstance(call, dict):
                                continue
                            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                            raw_args = fn.get("arguments") if isinstance(fn, dict) else "{}"
                            if isinstance(raw_args, str):
                                try:
                                    parsed_args = json.loads(raw_args or "{}")
                                except Exception:
                                    parsed_args = {}
                            elif isinstance(raw_args, dict):
                                parsed_args = raw_args
                            else:
                                parsed_args = {}
                            content_parts.append({"type": "tool_use", "id": call.get("id") or f"call_{idx}", "name": fn.get("name") or "", "input": parsed_args})
                        messages.append({"role": "assistant", "content": content_parts})
                        continue
                    content = _anthropic_content_from_chat_content(message.get("content"))
                    if content:
                        messages.append({"role": "assistant" if role == "assistant" else "user", "content": content})
                upstream_body = {"model": record["route_model"], "messages": messages or [{"role": "user", "content": _chat_text(body)}], "max_tokens": int(body.get("max_tokens") or 1024)}
                if system_text:
                    upstream_body["system"] = "\n".join(system_text)
                if body.get("temperature") is not None and compat.supports_temperature:
                    upstream_body["temperature"] = body.get("temperature")
                anthropic_tools = _anthropic_tools_from_chat_body(body)
                if anthropic_tools:
                    upstream_body["tools"] = anthropic_tools
                anthropic_tool_choice = _anthropic_tool_choice_from_chat_body(body)
                if anthropic_tool_choice is not None:
                    upstream_body["tool_choice"] = anthropic_tool_choice
                upstream_body.update(_anthropic_reasoning_fields_from_chat_body(body))
                url_base = record["endpoint"].rstrip("/")
                url = url_base + ("/messages" if url_base.endswith("/v1") else "/v1/messages")
                with self._open_upstream(endpoint, _request_for(url, upstream_body), model=route_model, trace=trace) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                ok = True
                content, tool_calls, finish_reason = _extract_anthropic_result(payload)
                response_obj = _openai_chat_response(record, content, payload.get("usage") or {})
                choice = response_obj["choices"][0]
                choice["finish_reason"] = finish_reason
                if tool_calls:
                    choice["message"]["tool_calls"] = tool_calls
                trace.update({"status": 200, "usage": response_obj.get("usage") or {}, **self._trace_response_hash(response_obj)})
                response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
                if token_warnings:
                    response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
                if body.get("stream"):
                    # Chat-completions clients requested OpenAI-style SSE, but
                    # anthropic-messages upstreams are driven non-streaming in
                    # this translation path. Convert the message response into
                    # chat.completion.chunk events, including tool calls.
                    stream_created = int(response_obj.get("created") or time.time())
                    completion_id = str(response_obj.get("id") or f"citadel-{int(time.time() * 1000)}")
                    base_delta: dict[str, Any] = {"role": "assistant"}
                    if content:
                        base_delta["content"] = content
                    if tool_calls:
                        base_delta["tool_calls"] = [
                            {
                                "index": idx,
                                "id": tc["id"],
                                "type": "function",
                                "function": {"name": tc["function"]["name"], "arguments": ""},
                            }
                            for idx, tc in enumerate(tool_calls)
                        ]
                    base_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": stream_created,
                        "model": record["route_model"],
                        "choices": [{"index": 0, "delta": base_delta}],
                    }
                    intermediate_chunks: list[dict[str, Any]] = []
                    for idx, tc in enumerate(tool_calls):
                        intermediate_chunks.append({"id": completion_id, "object": "chat.completion.chunk", "created": stream_created, "model": record["route_model"], "choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "function": {"arguments": tc["function"]["arguments"]}}]}}]})
                    stop_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": stream_created,
                        "model": record["route_model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                    }
                    if response_obj.get("usage"):
                        stop_chunk["usage"] = response_obj["usage"]
                    _sse_response(self, [base_chunk, *intermediate_chunks, stop_chunk], headers=response_headers)
                else:
                    _json_response(self, 200, response_obj, headers=response_headers, served=True)
            else:
                upstream_body = self._prepare_upstream_body(body, record, endpoint)
                url = record["endpoint"].rstrip("/") + "/" + upstream_path
                with self._open_upstream(endpoint, _request_for(url, upstream_body), model=route_model, trace=trace) as r:
                    observation = _stream_lifecycle(self, "openai-chat-v1") if body.get("stream") is True and 200 <= r.status < 300 else None
                    try:
                        response = r.read()
                    except BaseException as exc:
                        if observation:
                            # Reader failed before downstream commitment; no
                            # request stream summary applies (G4 owns attempts).
                            # HTTPResponse exposes bytes already consumed on a
                            # short body; retain their terminal evidence without
                            # another read or altering the legacy error response.
                            if isinstance(exc, IncompleteRead) and isinstance(exc.partial, bytes):
                                observation.feed(exc.partial)
                            observation.end_upstream("upstream_error" if isinstance(exc, Exception) else "cancelled")
                        raise
                    ok = 200 <= r.status < 300
                    trace.update({"status": r.status, **self._trace_response_hash(response)})
                    try:
                        trace["usage"] = _usage_from_response(json.loads(response.decode("utf-8", "ignore") or "{}"))
                    except Exception:
                        trace["usage"] = {}
                    self.send_response(r.status)
                    self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
                    self.send_header("X-Citadel-Trace-Id", trace["trace_id"])
                    if token_warnings:
                        self.send_header("X-Citadel-Token-Warning", "; ".join(token_warnings))
                    self.send_header("Content-Length", str(len(response)))
                    if observation:
                        self._pending_stream_observation = observation
                        self._stream_writer_original = self.wfile
                        self.wfile = _StreamFinalFlushWriter(self.wfile, observation)
                    try:
                        try:
                            self.end_headers()
                            self._write_buffered_upstream(r, response)
                        finally:
                            # Reader EOF is already known; classify only after
                            # the existing send so observation cannot gate it.
                            if observation:
                                observation.feed(response)
                                observation.end_upstream()
                    except BaseException as exc:
                        if observation:
                            observation.delivery_error(exc)
                        raise
        except urllib.error.HTTPError as exc:
            response = exc.read()
            if endpoint and exc.code in {401, 403}:
                self.server.auth_cache.invalidate(endpoint)
            classification = _classify_upstream_exception(
                exc,
                default_timeout=self.server.proxy_timeout,
                body_bytes=response,
            )
            extra = {
                "max_concurrent_requests": effective_max_concurrent,
                "available_concurrency": max(0, effective_max_concurrent - int((self.server.store.get_model(record["id"]) or {}).get("active_requests", 0) or 0)),
            }
            if int(exc.code) == 429:
                storm = self.server.store.record_429(
                    record["id"],
                    window_seconds=self.server.config.storm_429_window_seconds,
                    threshold=self.server.config.storm_429_threshold,
                    cooldown_seconds=self.server.config.storm_cooldown_seconds,
                )
                extra["recent_429_count"] = int(storm.get("recent_429_count") or 0)
            error = f"{classification['error_type']}:{classification.get('upstream_status') or exc.code}"
            trace.update({"status": int(classification["status"]), "error_type": classification["error_type"], **self._trace_response_hash(response)})
            _write_classified_error(self, classification, model=requested, trace_id=trace["trace_id"], extra=extra)
        except Exception as exc:
            classification = _classify_upstream_exception(exc, default_timeout=self.server.proxy_timeout)
            error = f"{classification['error_type']}:{type(exc).__name__}: {exc}"[:1000]
            trace.update({"status": int(classification["status"]), "error_type": classification["error_type"]})
            _write_classified_error(
                self,
                classification,
                model=requested,
                trace_id=trace["trace_id"],
                extra={
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": max(0, effective_max_concurrent - int((self.server.store.get_model(record["id"]) or {}).get("active_requests", 0) or 0)),
                },
            )
        finally:
            self.server.store.end_request(record["id"], ok=ok, error=error, request_id=trace.get("request_instance_id", trace["trace_id"]))
            trace.update({
                "status": trace.get("status") or (200 if ok else 502),
                "ok": ok,
                "error_type": error.split(":", 1)[0] if error else None,
                "latency_ms": int((time.time() - started) * 1000),
            })
            self._save_trace(trace)


    def _proxy_decisions(self) -> None:
        """Route the native LiquidAI System One contract to the local service."""
        body = self._read_body()
        requested_value = body.get("model")
        requested = requested_value if isinstance(requested_value, str) else str(requested_value or "")
        trace = self._trace_context(D1_DECISIONS_PATH, body)
        # Decision state, criteria, images and answers may describe a
        # household; traces keep only metadata, sizes and timings.
        trace.pop("prompt_hash", None)
        trace["payload_mode"] = "metadata_only"
        trace["inbound_dialect"] = "typed_decisions"
        trace["request_bytes"] = int(self.headers.get("Content-Length", "0") or "0")
        client = getattr(self, "_citadel_decision_client", None)
        trace["decision_client"] = client.name if client is not None else None
        started = time.time()

        if client is not None and requested not in client.allowed_aliases:
            trace.update({"status": 403, "ok": False, "error_type": "forbidden", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(
                self,
                403,
                {"error": {"type": "forbidden", "scope": "decision_client", "reason": "model_not_allowed", "model": requested}},
                headers={"X-Citadel-Trace-Id": trace["trace_id"]},
            )
            return

        if not isinstance(requested_value, str) or not requested:
            trace.update({"status": 400, "ok": False, "error_type": "invalid_model", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(
                self,
                400,
                {"error": {"type": "invalid_model", "message": "model must be a non-empty string", "field": "model", "retryable": False}},
                headers={"X-Citadel-Trace-Id": trace["trace_id"]},
            )
            return

        record, alias = self._resolve_public_model(requested)
        trace["alias_target"] = alias.target if alias else None
        typed_metadata = typed_decision_metadata(record)
        profile = decision_profile_for_alias(alias.id if alias else None)
        endpoint = self._endpoint_for(record) if record else None
        if (
            not record
            or not record.get("routeable")
            or profile is None
            or not is_typed_decision_record(record)
            or not isinstance(typed_metadata, dict)
            or typed_metadata.get("revision") != profile.revision
            or typed_metadata.get("model") != profile.source_model
            or (profile.local_only and not _is_local_only_decision_route(alias, endpoint, record))
        ):
            trace.update({"status": 404, "ok": False, "error_type": "model_not_routeable", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(
                self,
                404,
                {"error": {"type": "model_not_routeable", "model": requested, "stage": "typed_decision_route"}},
                headers={"X-Citadel-Trace-Id": trace["trace_id"]},
            )
            return

        try:
            validate_decision_request(body)
        except DecisionRequestError as exc:
            trace.update({"status": 400, "ok": False, "error_type": exc.code, "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            payload: dict[str, Any] = {"type": exc.code, "message": exc.message, "retryable": False}
            if exc.field:
                payload["field"] = exc.field
            _json_response(
                self,
                400,
                {"error": payload},
                headers={
                    "X-Citadel-Trace-Id": trace["trace_id"],
                    "X-Citadel-Error-Type": exc.code,
                },
            )
            return

        trace.update({"model_resolved": record["id"], "upstream_model": record.get("route_model"), **decision_trace_metadata(body)})
        policy = self._policy_for(record)
        effective_max_concurrent = _effective_max_concurrent(
            policy.max_concurrent_requests,
            alias,
            self.server.config.concurrency_floor,
        )
        trace["max_concurrent_requests"] = effective_max_concurrent
        fairness = _fairness_for_model(self.server.config, requested, record, alias)
        trace["traffic_class"] = _traffic_class_from_trace(trace)
        trace["caller_group"] = _caller_group_from_trace(trace)
        managed_residency = bool(policy.load_command) or is_ollama_record(record)

        throttle_gate = self.server.store.evaluate_throttle_gate(
            record["id"],
            self.server.config.storm_429_threshold,
            self.server.config.storm_cooldown_seconds,
            window_seconds=self.server.config.storm_429_window_seconds,
        )
        if throttle_gate.get("throttled"):
            retry_after_ms = int(float(throttle_gate.get("retry_after_seconds") or 0.0) * 1000)
            trace.update({"status": 503, "ok": False, "error_type": "model_throttled", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _write_classified_error(
                self,
                {
                    "status": 503,
                    "error_type": "model_throttled",
                    "retryable": True,
                    "retry_after_ms": retry_after_ms,
                    "hint": "recent 429 storm detected; backing off this model briefly to let the upstream drain",
                    "upstream_status": 429,
                },
                model=requested,
                trace_id=trace["trace_id"],
                stage="throttle_gate",
            )
            return

        begin_result = self._try_begin_request_guarded(
            record,
            effective_max_concurrent,
            trace,
            fairness,
            managed_residency,
        )
        if not begin_result.get("ok"):
            trace.update({"status": 429, "ok": False, "error_type": "model_busy", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _write_classified_error(
                self,
                {
                    "status": 429,
                    "error_type": "model_busy",
                    "retryable": True,
                    "retry_after_ms": 1000,
                    "hint": "Citadel concurrency gate is full for this model; back off briefly",
                    "upstream_status": 429,
                },
                model=requested,
                trace_id=trace["trace_id"],
                stage="concurrency_gate",
                extra={
                    "active_requests": int(begin_result.get("active_requests", 0) or 0),
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": 0,
                },
            )
            return

        ok = False
        error: str | None = None
        endpoint: EndpointConfig | None = None
        try:
            endpoint = self._endpoint_for(record)
            if endpoint is None:
                raise RuntimeError("typed_decision_endpoint_missing")
            # Each pinned profile names its native upstream path; Citadel owns
            # the public /v1/decisions envelope and removes its routing-only
            # model field.
            upstream_body = {key: value for key, value in body.items() if key != "model"}
            if endpoint.params:
                upstream_body = {**endpoint.params, **upstream_body}
            url = record["endpoint"].rstrip("/") + profile.upstream_path
            upstream_data = json.dumps(upstream_body, ensure_ascii=False, allow_nan=False).encode()

            def _make_request(auth_headers: dict[str, str]) -> urllib.request.Request:
                headers = {"Content-Type": "application/json"}
                headers.update(auth_headers)
                return urllib.request.Request(url, data=upstream_data, headers=headers, method="POST")

            # Decision upstreams are loopback lanes: never follow a redirect
            # or an ambient HTTP proxy away from them.
            deadline = time.monotonic() + float(profile.upstream_timeout_seconds or self.server.proxy_timeout)
            try:
                upstream = self._open_upstream(
                    endpoint,
                    _make_request,
                    model=str(record.get("route_model") or ""),
                    trace=trace,
                    timeout=profile.upstream_timeout_seconds,
                    opener=_decision_http_opener(deadline).open,
                )
            except urllib.error.HTTPError as exc:
                with exc:
                    error_body = exc.read(DECISION_ERROR_BODY_MAX_BYTES)
                raise urllib.error.HTTPError(
                    url, exc.code, "typed decision upstream returned an error", exc.headers, io.BytesIO(error_body)
                ) from None
            with upstream as response:
                if not 200 <= int(response.status) < 300:
                    raw = response.read(DECISION_ERROR_BODY_MAX_BYTES)
                    raise urllib.error.HTTPError(
                        url,
                        int(response.status),
                        "typed decision upstream returned an error",
                        response.headers,
                        io.BytesIO(raw),
                    )
                raw = _read_decision_body(response, DECISION_RESPONSE_MAX_BYTES)
            if raw is None:
                raise _DecisionUpstreamError("typed_decision_response_too_large")
            trace["response_bytes"] = len(raw)
            try:
                payload = json.loads(raw.decode("utf-8", "ignore") or "{}")
            except ValueError:
                payload = None
            if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict) or not isinstance(payload.get("usage"), dict):
                raise _DecisionUpstreamError("typed_decision_response_malformed")
            response_revision = payload.get("revision")
            if response_revision is not None and response_revision != profile.revision:
                raise _DecisionUpstreamError("typed_decision_revision_mismatch")
            # Only the public envelope leaves Citadel; upstream model paths and
            # runtime identifiers are dropped.
            payload = {
                "model": requested,
                "revision": profile.revision,
                "answers": payload["answers"],
                "usage": payload["usage"],
            }
            ok = True
            trace.update({"status": 200, "usage": payload["usage"]})
            _json_response(self, 200, payload, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
        except urllib.error.HTTPError as exc:
            with exc:
                response = exc.read()
            trace["response_bytes"] = len(response)
            if endpoint and exc.code in {401, 403}:
                self.server.auth_cache.invalidate(endpoint)
            if 300 <= exc.code < 400:
                classification = {
                    "status": 502,
                    "error_type": "upstream_redirect_refused",
                    "retryable": False,
                    "retry_after_ms": 0,
                    "hint": "local decision upstream attempted a redirect; refused",
                    "upstream_status": exc.code,
                }
            else:
                classification = _classify_upstream_exception(
                    exc,
                    default_timeout=self.server.proxy_timeout,
                    body_bytes=response,
                )
            error = f"{classification['error_type']}:{classification.get('upstream_status') or exc.code}"
            trace.update({"status": int(classification["status"]), "error_type": classification["error_type"]})
            _write_classified_error(
                self,
                classification,
                model=requested,
                trace_id=trace["trace_id"],
                extra={"max_concurrent_requests": effective_max_concurrent},
            )
        except _DecisionUpstreamError as exc:
            classification = {
                "status": 502,
                "error_type": exc.error_type,
                "retryable": False,
                "retry_after_ms": 0,
                "hint": "local decision upstream returned an unexpected response",
            }
            error = exc.error_type
            trace.update({"status": 502, "error_type": exc.error_type})
            _write_classified_error(
                self,
                classification,
                model=requested,
                trace_id=trace["trace_id"],
                extra={"max_concurrent_requests": effective_max_concurrent},
            )
        except Exception as exc:
            classification = _classify_upstream_exception(exc, default_timeout=profile.upstream_timeout_seconds or self.server.proxy_timeout)
            error = f"{classification['error_type']}:{type(exc).__name__}"
            trace.update({"status": int(classification["status"]), "error_type": classification["error_type"]})
            _write_classified_error(
                self,
                classification,
                model=requested,
                trace_id=trace["trace_id"],
                extra={"max_concurrent_requests": effective_max_concurrent},
            )
        finally:
            self.server.store.end_request(record["id"], ok=ok, error=error, request_id=trace.get("request_instance_id", trace["trace_id"]))
            trace.update({
                "status": trace.get("status") or (200 if ok else 502),
                "ok": ok,
                "error_type": error.split(":", 1)[0] if error else None,
                "latency_ms": int((time.time() - started) * 1000),
            })
            self._save_trace(trace)

    def _proxy_responses(self) -> None:
        """Inbound /v1/responses passthrough (OpenAI Responses API).

        Codex CLI 0.145+ requires wire_api="responses" for custom providers,
        sending POST {base_url}/responses. This route accepts Responses-format
        requests, verifies the resolved model's endpoint kind is
        openai-responses or azure-openai-responses, then forwards the body
        verbatim (model rewritten to route_model) to {endpoint}/responses and
        relays the upstream response — including SSE streams — untouched.

        Mirrors the proven /v1/messages Anthropic passthrough (commit 84f6355).
        """
        body = self._read_body()
        requested = str(body.get("model") or "")
        trace = self._trace_context("/v1/responses", body)
        trace["inbound_dialect"] = "responses"
        started = time.time()
        record, alias = self._resolve_public_model(requested)
        trace["alias_target"] = alias.target if alias else None
        if not record or not record.get("routeable"):
            trace.update({"status": 404, "ok": False, "error_type": "model_not_routeable", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(self, 404, {"error": {"type": "model_not_routeable", "model": requested, "stage": "route"}}, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
            return
        if alias is not None and is_typed_decision_record(record):
            self._reject_decision_only_model(
                requested=requested,
                path="/v1/responses",
                trace=trace,
                started=started,
            )
            return
        # Keep Responses on the same fail-closed boundary as chat/messages.
        # Until its buffered attempt executor is wired, an explicit active
        # policy must not silently fall through to the primary-only path.
        failover_decision = self.server.http_failover.evaluate(
            alias,
            api_kind="responses",
            streaming=body.get("stream") is True,
        )
        trace.update(failover_decision.trace_fields())
        if failover_decision.blocked:
            trace.update({
                "status": failover_decision.status or 503,
                "ok": False,
                "error_type": failover_decision.error_type or "citadel_failover_not_wired",
                "latency_ms": int((time.time() - started) * 1000),
            })
            self._save_trace(trace)
            _json_response(
                self,
                failover_decision.status or 503,
                failover_decision.error_payload(trace["trace_id"]),
                headers={
                    "X-Citadel-Trace-Id": trace["trace_id"],
                    "X-Citadel-Error-Type": failover_decision.error_type or "citadel_failover_not_wired",
                },
            )
            return
        if failover_decision.action == "observe":
            try:
                self.server.store.record_event(
                    "failover_observe_primary_only",
                    {
                        "trace_id": trace["trace_id"],
                        "model_id": record["id"],
                        "reason": failover_decision.reason,
                    },
                )
            except Exception:
                pass
        # Kind gate: only openai-responses / azure-openai-responses upstreams
        # speak the Responses dialect. Other kinds were rejected.
        responses_endpoint = self._endpoint_for(record)
        responses_kind = (responses_endpoint.kind if responses_endpoint else "openai").lower()
        if responses_kind not in {"openai-responses", "azure-openai-responses"}:
            trace.update({"status": 400, "ok": False, "error_type": "unsupported_inbound_translation", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(
                self,
                400,
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": (
                            f"model '{requested}' is served by a '{responses_kind}' upstream; "
                            "/v1/responses only routes to openai-responses or azure-openai-responses upstreams. "
                            "Use /v1/chat/completions for this model."
                        ),
                    }
                },
                headers={"X-Citadel-Trace-Id": trace["trace_id"]},
            )
            return
        trace.update({"model_resolved": record["id"], "upstream_model": record.get("route_model")})
        policy = self._policy_for(record)
        body, token_warnings = _apply_policy_token_defaults(body, record, policy)
        if token_warnings:
            trace["token_budget_warnings"] = token_warnings
            trace["max_tokens_effective"] = body.get("max_tokens")
            try:
                self.server.store.record_event(
                    "token_budget_warning",
                    {
                        "trace_id": trace["trace_id"],
                        "model": requested,
                        "warnings": token_warnings,
                        "max_tokens_effective": body.get("max_tokens"),
                    },
                )
            except Exception:
                pass
        effective_max_concurrent = _effective_max_concurrent(
            policy.max_concurrent_requests,
            alias,
            self.server.config.concurrency_floor,
        )
        trace["max_concurrent_requests"] = effective_max_concurrent
        fairness = _fairness_for_model(self.server.config, requested, record, alias)
        trace["traffic_class"] = _traffic_class_from_trace(trace)
        trace["caller_group"] = _caller_group_from_trace(trace)
        queue_timeout_seconds = max(
            0.0,
            _class_queue_seconds(fairness, str(trace["traffic_class"]), "queue_timeout_seconds", 0.0),
        )
        queue_poll_seconds = max(
            0.05,
            _class_queue_seconds(fairness, str(trace["traffic_class"]), "queue_poll_seconds", 0.25),
        )
        managed_cold_load = bool(policy.load_command) or is_ollama_record(record)
        if not (record.get("healthy") and record.get("loaded") and record.get("state") in {"ready", "idle", "busy"}):
            gate = evaluate_ram_gate(
                macos_memory_status(),
                _effective_ram_gate(self.server.config.ram_gate, policy),
            )
            if not gate.get("ok"):
                trace.update({"status": 503, "ok": False, "error_type": "ram_gate_blocked", "latency_ms": int((time.time() - started) * 1000)})
                self._save_trace(trace)
                _json_response(self, 503, {"error": {"type": "ram_gate_blocked", "model": requested, "stage": "ram_gate", "detail": gate, "retryable": True}}, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
                return
            with self.server.load_lock:
                fresh_record = self._find_record(record["id"]) or record
                result = ensure_ready_in_scope(self.server.store, fresh_record, policy)
                self.server.store.record_event("proxy_ensure_ready", {"model_id": record["id"], "result": result})
                if not result.get("ok"):
                    self.server.store.update_model_payload(record["id"], healthy=False, loaded=False, state="failed", error=json.dumps(result, sort_keys=True)[:1000], last_error_at=time.time())
                    trace.update({"status": 503, "ok": False, "error_type": "local_model_unavailable", "latency_ms": int((time.time() - started) * 1000)})
                    self._save_trace(trace)
                    _json_response(self, 503, {"error": {"type": "local_model_unavailable", "model": requested, "stage": result.get("stage"), "detail": result, "retryable": True}}, headers={"X-Citadel-Trace-Id": trace["trace_id"]})
                    return
                self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
                record = self._find_record(record["id"]) or record
        throttle_gate = self.server.store.evaluate_throttle_gate(
            record["id"],
            self.server.config.storm_429_threshold,
            self.server.config.storm_cooldown_seconds,
            window_seconds=self.server.config.storm_429_window_seconds,
        )
        if throttle_gate.get("throttled"):
            retry_after_ms = int(float(throttle_gate.get("retry_after_seconds") or 0.0) * 1000)
            trace.update({"status": 503, "ok": False, "error_type": "model_throttled", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _write_classified_error(
                self,
                {
                    "status": 503,
                    "error_type": "model_throttled",
                    "retryable": True,
                    "retry_after_ms": retry_after_ms,
                    "hint": "recent 429 storm detected; backing off this model briefly to let the upstream drain",
                    "upstream_status": 429,
                },
                model=requested,
                trace_id=trace["trace_id"],
                stage="throttle_gate",
                extra={
                    "recent_429_count": int(throttle_gate.get("recent_429_count") or 0),
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": max(0, effective_max_concurrent - int(record.get("active_requests", 0) or 0)),
                },
            )
            return
        queue_started = time.time()
        queue_attempts = 0
        queue_deadline = queue_started + queue_timeout_seconds
        begin_result: dict[str, Any] = {}
        while True:
            queue_attempts += 1
            begin_result = self._try_begin_request_guarded(
                record,
                effective_max_concurrent,
                trace,
                fairness,
                managed_cold_load,
            )
            if begin_result.get("ok"):
                break
            if queue_timeout_seconds <= 0 or time.time() >= queue_deadline:
                break
            time.sleep(min(queue_poll_seconds, max(0.0, queue_deadline - time.time())))
        queue_wait_ms = int((time.time() - queue_started) * 1000)
        if queue_attempts > 1 or queue_wait_ms > 0:
            trace["queue_attempts"] = queue_attempts
            trace["queue_wait_ms"] = queue_wait_ms
        if begin_result.get("reason") == "residency_changed":
            trace.update({"status": 503, "ok": False, "error_type": "residency_changed", "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _json_response(
                self,
                503,
                {"error": {"type": "residency_changed", "model": requested, "stage": "exclusive_scope", "detail": begin_result, "retryable": True}},
                headers={"X-Citadel-Trace-Id": trace["trace_id"]},
            )
            return
        if not begin_result.get("ok"):
            fairness_reason = begin_result.get("reason") or ""
            is_fairness_reject = (
                fairness_reason in {"reserved_capacity", "caller_busy"}
                or (fairness_reason.endswith("_busy") and fairness_reason != "model_busy")
            )
            storm: dict[str, Any] = {}
            if not is_fairness_reject:
                storm = self.server.store.record_429(
                    record["id"],
                    window_seconds=self.server.config.storm_429_window_seconds,
                    threshold=self.server.config.storm_429_threshold,
                    cooldown_seconds=self.server.config.storm_cooldown_seconds,
                )
            storm_triggered = bool(storm) and int(storm.get("recent_429_count") or 0) >= int(self.server.config.storm_429_threshold)
            retry_after_ms = max(1000, int(float(storm.get("retry_after_seconds") or 0.0) * 1000))
            error_status = 503 if storm_triggered else 429
            if storm_triggered:
                error_type = "model_throttled"
            elif is_fairness_reject:
                error_type = fairness_reason
            else:
                error_type = "model_busy"
            if is_fairness_reject:
                hint = (
                    f"fairness policy rejected this request ({fairness_reason}); "
                    f"reduce per-{trace.get('traffic_class') or 'interactive'} burst or wait for a slot"
                )
            elif storm_triggered:
                hint = "recent 429 storm detected; backing off this model briefly to let the upstream drain"
            else:
                hint = "Citadel concurrency gate is full for this model; back off briefly"
            recent_429_count = int(storm.get("recent_429_count") or 0)
            trace.update({"status": error_status, "ok": False, "error_type": error_type, "latency_ms": int((time.time() - started) * 1000)})
            self._save_trace(trace)
            _write_classified_error(
                self,
                {
                    "status": error_status,
                    "error_type": error_type,
                    "retryable": True,
                    "retry_after_ms": retry_after_ms,
                    "hint": hint,
                    "upstream_status": 429,
                },
                model=requested,
                trace_id=trace["trace_id"],
                stage="concurrency_gate",
                extra={
                    "active_requests": int(begin_result.get("active_requests", 0) or 0),
                    "active_callers": begin_result.get("active_callers") or {},
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": 0,
                    "recent_429_count": recent_429_count,
                    "fairness_reason": fairness_reason,
                    "traffic_class": trace.get("traffic_class"),
                    "caller_group": trace.get("caller_group"),
                    "queue_attempts": queue_attempts,
                    "queue_wait_ms": queue_wait_ms,
                    "reserved_gap": begin_result.get("reserved_gap"),
                    "active_caller_group": begin_result.get("active_caller_group"),
                    "active_class": begin_result.get("active_class"),
                },
            )
            return
        ok = False
        error: str | None = None
        endpoint: EndpointConfig | None = None
        try:
            endpoint = self._endpoint_for(record)
            # Auth/static endpoint headers are attached per attempt by
            # `_open_upstream` so credential pools can rotate accounts.
            # Passthrough: client and upstream both speak the OpenAI
            # Responses dialect. Forward the body verbatim (model rewritten
            # to the upstream route id) so input items, tools, tool_choice,
            # reasoning, include, metadata, and usage survive untouched.
            # Responses API uses max_output_tokens, not max_tokens.
            # Codex CLI sends max_tokens (Chat Completions dialect);
            # _apply_policy_token_defaults may also set max_tokens.
            # Translate before forwarding so the upstream Responses
            # endpoint doesn't reject with unknown_parameter.
            if "max_tokens" in body and "max_output_tokens" not in body:
                body["max_output_tokens"] = body.pop("max_tokens")
                trace["param_translated"] = "max_tokens→max_output_tokens"
            upstream_body = dict(body)
            upstream_body["model"] = record["route_model"]
            if endpoint and endpoint.params:
                upstream_body = {**endpoint.params, **upstream_body}
            url = record["endpoint"].rstrip("/") + "/responses"
            upstream_data = json.dumps(upstream_body).encode()

            def _make_request(auth_headers: dict[str, str]) -> urllib.request.Request:
                merged = {"Content-Type": "application/json"}
                merged.update(auth_headers)
                return urllib.request.Request(url, data=upstream_data, headers=merged, method="POST")

            response_headers = {"X-Citadel-Trace-Id": trace["trace_id"]}
            if token_warnings:
                response_headers["X-Citadel-Token-Warning"] = "; ".join(token_warnings)
            try:
                with self._open_upstream(endpoint, _make_request, model=str(record.get("route_model") or ""), trace=trace) as r:
                    if body.get("stream") is True:
                        trace.update({"status": r.status, "stream": True})
                        _relay_stream_response(self, r, headers=response_headers)
                        ok = 200 <= r.status < 300
                    else:
                        response = r.read()
                        ok = 200 <= r.status < 300
                        trace.update({"status": r.status, **self._trace_response_hash(response)})
                        try:
                            trace["usage"] = _usage_from_response(json.loads(response.decode("utf-8", "ignore") or "{}"))
                        except Exception:
                            trace["usage"] = {}
                        self.send_response(r.status)
                        self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
                        for key, value in response_headers.items():
                            self.send_header(key, value)
                        self.send_header("Content-Length", str(len(response)))
                        self.end_headers()
                        self._write_buffered_upstream(r, response)
            except urllib.error.HTTPError as exc:
                # Passthrough fidelity: forward the upstream error envelope
                # and status verbatim instead of reshaping it.
                response = exc.read()
                if endpoint and exc.code in {401, 403}:
                    self.server.auth_cache.invalidate(endpoint)
                if int(exc.code) == 429:
                    self.server.store.record_429(
                        record["id"],
                        window_seconds=self.server.config.storm_429_window_seconds,
                        threshold=self.server.config.storm_429_threshold,
                        cooldown_seconds=self.server.config.storm_cooldown_seconds,
                    )
                error = f"upstream_error:{exc.code}"
                trace.update({"status": int(exc.code), "error_type": "upstream_error", **self._trace_response_hash(response)})
                self.send_response(exc.code)
                self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json")
                for key, value in response_headers.items():
                    self.send_header(key, value)
                retry_after = exc.headers.get("retry-after") if exc.headers else None
                if retry_after:
                    self.send_header("retry-after", retry_after)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
        except Exception as exc:
            classification = _classify_upstream_exception(exc, default_timeout=self.server.proxy_timeout)
            ok = False
            error = f"{classification['error_type']}:{type(exc).__name__}: {exc}"[:1000]
            trace.update({"status": int(classification["status"]), "error_type": classification["error_type"]})
            _write_classified_error(
                self,
                classification,
                model=requested,
                trace_id=trace["trace_id"],
                extra={
                    "max_concurrent_requests": effective_max_concurrent,
                    "available_concurrency": max(0, effective_max_concurrent - int((self.server.store.get_model(record["id"]) or {}).get("active_requests", 0) or 0)),
                },
            )
        finally:
            self.server.store.end_request(record["id"], ok=ok, error=error, request_id=trace.get("request_instance_id", trace["trace_id"]))
            trace.update({
                "status": trace.get("status") or (200 if ok else 502),
                "ok": ok,
                "error_type": error.split(":", 1)[0] if error else None,
                "latency_ms": int((time.time() - started) * 1000),
            })
            self._save_trace(trace)


class LMOHTTPServer(ThreadingHTTPServer):
    def __init__(self, addr: tuple[str, int], config: LMOConfig, store: StateStore, *, verbose: bool = False, proxy_timeout: float = 300, auth_cache: AuthCache | None = None, codex_adapters: Any = None, codex_runtime: Any = None, codex_route_groups: Any = None, principal_resolver: Any = None, http_failover: Any = None):
        super().__init__(addr, LMOHandler)
        self.config = config
        self.store = store
        if config.observability_wave1_enabled:
            try:
                # V07 isolation: wave-1 observability rows go to a dedicated
                # sibling SQLite file so background observability commits
                # never contend with handler-thread writes on the state
                # database. State file keeps the additive (empty) tables for
                # migration/rollback compatibility.
                store.enable_isolated_observability(
                    config.state_path.with_name("observability.sqlite"))
                store.start_stream_outcome_writer()
            except Exception:
                logging.getLogger(__name__).warning("stream_outcome_writer_start_failed")
        self.ledger_writer = LedgerWriter(store) if config.observability_wave1_enabled else None
        self.verbose = verbose
        self.proxy_timeout = proxy_timeout
        self.auth_cache = auth_cache or AuthCache()
        # Provider-agnostic HTTP credential pools. The registry is shared by
        # the auth cache (catalog discovery, non-rotating peeks) and by the
        # request path, which rotates accounts via LMOHandler._open_upstream.
        if getattr(self.auth_cache, "pools", None) is None:
            self.auth_cache.pools = CredentialPoolRegistry(getattr(config, "credential_pools", {}) or {})
        self.credential_pools = self.auth_cache.pools
        # Adapters are injected by the process supervisor so this HTTP layer
        # never discovers auth homes or constructs OAuth credentials.
        self.codex_adapters = dict(codex_adapters or {})
        self.codex_runtime = codex_runtime
        self.codex_route_groups = dict(codex_route_groups or {})
        self.principal_resolver = (
            principal_resolver
            if principal_resolver is not None
            else ProxyAuthenticatedPrincipalResolver(
                getattr(config, "codex_authorization_groups", ())
            )
        )
        self.decision_client_keys = DecisionClientKeys(tuple(getattr(config, "decision_clients", ()) or ()))
        self.http_failover = (
            http_failover
            if http_failover is not None
            else HttpFailoverBoundary(
                active_enabled=bool(
                    getattr(config, "http_failover_active_enabled", False)
                )
            )
        )
        if not isinstance(self.http_failover, HttpFailoverBoundary):
            raise TypeError("http_failover must be an HttpFailoverBoundary")
        # Circuit health is process-local server state. Active failover creates
        # a request-local router, but all routers must consult and update the
        # same registry so repeated upstream failures stop producing traffic.
        self.circuit_registry = CircuitRegistry()
        self._codex_runtime_closed = False
        self.load_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.idle_reaper_interval = float(config.idle_reaper_interval_seconds)
        self.canary_interval = float(config.canary_interval_seconds)
        self.reaper_thread: threading.Thread | None = None
        self.canary_thread: threading.Thread | None = None
        if self.idle_reaper_interval > 0:
            self.reaper_thread = threading.Thread(target=self._idle_reaper_loop, daemon=True)
            self.reaper_thread.start()
        if self.canary_interval > 0 and self.config.canaries:
            self.canary_thread = threading.Thread(target=self._canary_loop, daemon=True)
            self.canary_thread.start()
        # Fable 5 L2: retention prune on a background thread. Default
        # 60s, 10k traces. The prune is cheap; we don't expose the
        # interval as config yet.
        self._retention_interval = 60.0
        self._retention_limit = int(
            getattr(config, "trace_retention_limit", 10_000) or 10_000
        )
        self.retention_thread = threading.Thread(
            target=self._retention_loop, daemon=True
        )
        self.retention_thread.start()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Silence tracebacks for benign client-side disconnects.

        socketserver's default handle_error() dumps a full traceback to
        stderr for ANY exception raised while servicing a connection -
        including ConnectionResetError/BrokenPipeError/TimeoutError, which
        happen routinely when a client (tailnet keep-alive churn, a mobile
        client backgrounding, a health probe) closes or resets the socket
        before/while Citadel reads the request line. These aren't Citadel
        errors and were flooding ~/.citadel/logs/launchd.err.log. Log one
        terse line instead; let anything else through to the default
        (noisy, but actionable) handler.
        """
        exc_type = sys.exc_info()[0]
        if exc_type is not None and issubclass(exc_type, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            if self.verbose:
                print(f"benign disconnect from {client_address}: {exc_type.__name__}", file=sys.stderr)
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        self.stop_event.set()
        if self.reaper_thread and self.reaper_thread.is_alive():
            self.reaper_thread.join(timeout=2)
        if self.canary_thread and self.canary_thread.is_alive():
            self.canary_thread.join(timeout=2)
        if hasattr(self, "retention_thread") and self.retention_thread.is_alive():
            self.retention_thread.join(timeout=2)
        if not self._codex_runtime_closed:
            self._codex_runtime_closed = True
            closer = getattr(self.codex_runtime, "close", None)
            if callable(closer):
                closer()
        if self.ledger_writer is not None:
            self.ledger_writer.close()
        super().server_close()

    def _idle_reaper_loop(self) -> None:
        while not self.stop_event.wait(self.idle_reaper_interval):
            self.run_idle_reaper_once()

    def _canary_loop(self) -> None:
        while not self.stop_event.wait(self.canary_interval):
            self.run_canaries_once()

    def _retention_loop(self) -> None:
        """Fable 5 L2 (2026-06-12): prune `traces` table on a background
        thread every 60s. The request hot path no longer pays the
        10k-row subquery cost on every insert.
        """
        # Sleep on the same stop_event so server_close() wakes us.
        while not self.stop_event.wait(self._retention_interval):
            try:
                self.store.prune_traces(self._retention_limit)
            except Exception:  # noqa: BLE001
                # Retention is best-effort; never crash the daemon.
                pass

    def _local_base_url(self) -> str:
        host, port = self.server_address[:2]
        host = "127.0.0.1" if host in {"", "0.0.0.0", "::"} else str(host)
        return f"http://{host}:{port}"

    def _run_canary(self, canary: CanaryConfig) -> dict[str, Any]:
        started = time.time()
        payload = {"model": canary.model, "messages": [{"role": "user", "content": canary.prompt}], "max_tokens": canary.max_tokens, "temperature": 0}
        headers = {"Content-Type": "application/json", "X-Citadel-Caller": "citadel-canary"}
        configured, token = _auth_token(self.config.proxy_api_key_env)
        if configured and token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            req = urllib.request.Request(self._local_base_url() + "/v1/chat/completions", data=json.dumps(payload).encode(), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=canary.timeout_seconds) as r:
                body = json.loads(r.read().decode("utf-8", "ignore") or "{}")
            content = (((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            ok = r.status == 200 and canary.expect_contains in content
            result = {"id": canary.id, "model": canary.model, "ok": ok, "status": r.status, "latency_ms": int((time.time() - started) * 1000), "expect_contains": canary.expect_contains, "content_hash": hashlib.sha256(str(content).encode()).hexdigest(), "trace_id": r.headers.get("X-Citadel-Trace-Id"), "ts": time.time()}
        except Exception as exc:
            result = {"id": canary.id, "model": canary.model, "ok": False, "status": 0, "latency_ms": int((time.time() - started) * 1000), "error": f"{type(exc).__name__}: {exc}", "ts": time.time()}
        self.store.save_route_health(canary.id, result)
        self.store.record_event("canary_ran", {"id": canary.id, "model": canary.model, "ok": result.get("ok"), "latency_ms": result.get("latency_ms")})
        return result

    def run_canaries_once(self) -> list[dict[str, Any]]:
        return [self._run_canary(canary) for canary in self.config.canaries]

    def run_idle_reaper_once(self) -> list[dict[str, Any]]:
        results = []
        handled_scopes: set[tuple[str, str]] = set()
        for record, policy, idle_for in self.store.idle_unload_candidates(self.config.policies):
            scope_key = unload_scope_key(record, policy)
            if scope_key in handled_scopes:
                continue
            handled_scopes.add(scope_key)
            scoped_records = records_in_unload_scope(self.store.load_catalog(), record, policy)
            scoped_model_ids = [str(scoped_record.get("id")) for scoped_record in scoped_records]
            scope_retry_at = max(
                (float(scoped_record.get("unload_retry_at", 0) or 0) for scoped_record in scoped_records),
                default=0.0,
            )
            if scope_retry_at > time.time():
                continue
            active_scoped = [
                str(scoped_record.get("id"))
                for scoped_record in scoped_records
                if int(scoped_record.get("active_requests", 0) or 0) > 0
            ]
            if active_scoped:
                self.store.record_event("idle_unload_skipped_active_scope", {"model_id": record["id"], "scope": list(scope_key), "scope_model_ids": scoped_model_ids, "active_model_ids": active_scoped})
                continue
            self.store.record_event("idle_unload_scheduled", {"model_id": record["id"], "scope": list(scope_key), "scope_model_ids": scoped_model_ids, "idle_for_seconds": idle_for, "ttl_seconds": policy.idle_ttl_seconds})
            for scoped_record in scoped_records:
                self.store.update_model_payload(scoped_record["id"], state="unloading")
            result = unload_record(record, policy, reason="idle_ttl_expired")
            if result.get("ok"):
                for scoped_record in scoped_records:
                    self.store.update_model_payload(scoped_record["id"], healthy=False, loaded=False, state="cold", error=None, last_unload_reason="idle_ttl_expired", last_unload_result=result, unload_failure_count=0, unload_retry_at=0.0)
                self.store.record_event("unload_succeeded", {"model_id": record["id"], "scope": list(scope_key), "scope_model_ids": scoped_model_ids, "reason": "idle_ttl_expired", "result": result})
            else:
                failure_count = 1 + max(
                    (int(scoped_record.get("unload_failure_count", 0) or 0) for scoped_record in scoped_records),
                    default=0,
                )
                initial_retry = max(0.0, float(policy.unload_retry_initial_seconds))
                max_retry = max(initial_retry, float(policy.unload_retry_max_seconds))
                retry_delay = min(max_retry, initial_retry * (2 ** min(failure_count - 1, 30)))
                retry_at = time.time() + retry_delay
                self.store.update_models_payload(
                    scoped_model_ids,
                    state="failed",
                    error=json.dumps(result, sort_keys=True)[:1000],
                    last_unload_result=result,
                    last_error_at=time.time(),
                    unload_failure_count=failure_count,
                    unload_retry_at=retry_at,
                )
                self.store.record_event("unload_failed", {"model_id": record["id"], "scope": list(scope_key), "scope_model_ids": scoped_model_ids, "reason": "idle_ttl_expired", "result": result, "failure_count": failure_count, "retry_delay_seconds": retry_delay, "retry_at": retry_at})
            results.append({"model_id": record["id"], "scope": list(scope_key), "scope_model_ids": scoped_model_ids, "result": result})
        return results


def _append_runtime_catalog_records(records: list[ModelRecord], runtime: Any) -> None:
    """Merge the live Codex runtime catalog into a discovered catalog once."""
    existing_ids = {record.id for record in records}
    runtime_records = getattr(runtime, "catalog_records", ()) if runtime is not None else ()
    for raw_record in runtime_records:
        record = raw_record if isinstance(raw_record, ModelRecord) else ModelRecord(**raw_record)
        if record.id in existing_ids:
            continue
        records.append(record)
        existing_ids.add(record.id)


class _DecisionUpstreamError(Exception):
    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_local_only_decision_route(alias: ModelAlias | None, endpoint: EndpointConfig | None, record: dict[str, Any]) -> bool:
    """A local-only decision alias must stay on one loopback local-inference lane."""
    if alias is None or endpoint is None:
        return False
    if not alias.fail_closed or alias.failover is not None or alias.live_endpoints:
        return False
    if endpoint.local_inference is not True or endpoint.credential_pool is not None:
        return False
    hosts = {urlparse(str(url or "")).hostname for url in (endpoint.base_url, record.get("endpoint"))}
    return hosts <= _LOOPBACK_HOSTS


def _config_with_native_aliases(config: LMOConfig, records: list[ModelRecord]) -> LMOConfig:
    """Expose each pinned decision alias only when its typed record was discovered."""
    aliases = dict(config.model_aliases)
    for profile in DECISION_PROFILES:
        if profile.alias in aliases:
            continue
        target = None
        for record in records:
            raw = record.to_dict()
            typed = typed_decision_metadata(raw)
            if (
                record.routeable
                and is_typed_decision_record(raw)
                and isinstance(typed, dict)
                and typed.get("revision") == profile.revision
                and typed.get("model") == profile.source_model
            ):
                target = record.id
                break
        if target is None:
            continue
        aliases[profile.alias] = ModelAlias(
            id=profile.alias,
            target=target,
            description=profile.description,
            expose=True,
            fail_closed=True,
        )
    if aliases == config.model_aliases:
        return config
    return replace(config, model_aliases=aliases)


def create_server(host: str, port: int, config: LMOConfig, store: StateStore, *, verbose: bool = False, codex_adapters: Any = None, codex_runtime: Any = None, codex_runtime_factory: Any = None, codex_route_groups: Any = None, principal_resolver: Any = None, http_failover: Any = None) -> LMOHTTPServer:
    auth_cache = AuthCache(pools=CredentialPoolRegistry(getattr(config, "credential_pools", {}) or {}))
    if http_failover is None:
        # The CLI reaches this factory. Keep the default fail-closed, while
        # allowing an operator to deliberately activate through the strict
        # config attestation rather than an alias's mode alone.
        http_failover = HttpFailoverBoundary(
            active_enabled=bool(
                getattr(config, "http_failover_active_enabled", False)
            )
        )
    runtime = codex_runtime
    adapters = codex_adapters
    if codex_route_groups is not None and not isinstance(codex_route_groups, Mapping):
        raise TypeError("codex_route_groups must be a mapping")
    route_groups: Mapping[str, str] = dict(codex_route_groups or {})
    if adapters is None:
        if runtime is None:
            if codex_runtime_factory is None:
                from .codex_runtime import create_codex_runtime
                codex_runtime_factory = create_codex_runtime
            runtime = codex_runtime_factory(config)
        route_adapters = getattr(runtime, "route_adapters", {})
        if not isinstance(route_adapters, Mapping):
            closer = getattr(runtime, "close", None)
            if callable(closer):
                closer()
            raise TypeError("Codex runtime route_adapters must be a mapping")
        adapters = route_adapters
        candidate_groups = getattr(runtime, "route_authorization_groups", {})
        if not isinstance(candidate_groups, Mapping):
            closer = getattr(runtime, "close", None)
            if callable(closer):
                closer()
            raise TypeError("Codex runtime route_authorization_groups must be a mapping")
        route_groups = candidate_groups
    try:
        store.reconcile_active_requests(max_age_seconds=0, clear_all=True)
        records = discover_catalog(config.endpoints, config.policies, config.model_roots, auth_cache)
        _append_runtime_catalog_records(records, runtime)
        config = _config_with_native_aliases(config, records)
        store.save_catalog(records)
        return LMOHTTPServer((host, port), config, store, verbose=verbose, proxy_timeout=float(config.upstream_timeout_seconds), auth_cache=auth_cache, codex_adapters=adapters, codex_runtime=runtime, codex_route_groups=route_groups, principal_resolver=principal_resolver, http_failover=http_failover)
    except Exception:
        closer = getattr(runtime, "close", None)
        if callable(closer):
            closer()
        raise
