"""Bounded request-local execution for explicit failover policies.

The router owns only the policy loop.  The caller still owns the existing
single-upstream-attempt primitive and supplies it as ``dispatch``.  Legacy
plans deliberately bypass every router-owned gate so aliases without an
active policy retain their one-target behavior.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
import hashlib
import inspect
import math
import random
import re
import threading
import time
from types import MappingProxyType
from typing import Any


_REPLAY_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}\Z")
_MAX_REPLAY_TARGETS = 256
_MAX_REPLAY_ENTRIES = 100_000
_MAX_REPLAY_WINDOW_SECONDS = 86_400.0


def _valid_replay_identifier(value: Any) -> bool:
    return isinstance(value, str) and _REPLAY_IDENTIFIER_PATTERN.fullmatch(value) is not None

from .failover import (
    CandidatePlan,
    FailureClass,
    FailureReason,
    FailureScope,
    SkipReason,
    classify_status_failure,
    update_failed_domains,
)
from .failover_circuit import CircuitKey, CircuitRegistry, hash_circuit_identifier
from .failover_observability import (
    RoutingTrace,
    build_exhaustion_response,
    publish_observability,
    response_headers,
)


class CommitState(str, Enum):
    """The client-side commitment boundary used by the P3 executor."""

    UNCOMMITTED = "uncommitted"
    CLIENT_HEADERS = "client_headers"
    CLIENT_BODY = "client_body"


@dataclass(frozen=True, slots=True)
class AttemptContext:
    """Private request context passed to gates and the single-attempt primitive."""

    trace_id: str
    requested_model: str
    target: str
    request: Any
    ordinal: int
    failover_count: int
    deadline_at_monotonic: float | None
    timeout_seconds: float | None
    primary: bool = False
    account_id: str | None = None
    failure_domain: str | None = None
    provider_kind: str | None = None


@dataclass(frozen=True, slots=True)
class GateDecision:
    """A route gate result and, optionally, a lease to release."""

    allowed: bool
    reason: str | None = None
    retry_after_ms: int | None = None
    lease: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise TypeError("gate decision allowed must be a boolean")
        if self.reason is not None and not isinstance(self.reason, str):
            raise TypeError("gate decision reason must be a string or None")
        if self.retry_after_ms is not None and (
            isinstance(self.retry_after_ms, bool)
            or not isinstance(self.retry_after_ms, int)
            or self.retry_after_ms < 0
        ):
            raise ValueError("gate decision retry_after_ms must be a non-negative integer")
        if self.allowed and self.reason is not None:
            raise ValueError("allowed gate decisions cannot have a reason")
        if not self.allowed and not self.reason:
            raise ValueError("denied gate decisions require a reason")

    @classmethod
    def allow(cls, *, lease: Any = None) -> "GateDecision":
        return cls(True, lease=lease)


@dataclass(frozen=True, slots=True)
class AttemptResult:
    """Normalized result from one upstream dispatch.

    A result with a failure is terminal unless its :class:`FailureClass` is
    explicitly safe to retry and the commitment fields remain clear.
    """

    response: Any = None
    failure: FailureClass | None = None
    status_code: int | None = None
    commitment_state: CommitState = CommitState.UNCOMMITTED
    upstream_output_seen: bool = False
    tool_output_seen: bool = False
    tool_execution_started: bool = False
    irreversible_action: bool = False
    accepted_response: bool = False
    client_disconnected: bool = False
    committed: bool = False

    def __post_init__(self) -> None:
        failure = self.failure
        if failure is not None and not isinstance(failure, FailureClass):
            raise TypeError("attempt failure must be a FailureClass or None")

        state = self.commitment_state
        if not isinstance(state, CommitState):
            try:
                state = CommitState(state)
            except (TypeError, ValueError) as error:
                raise ValueError("commitment_state is not supported") from error
            object.__setattr__(self, "commitment_state", state)
        if not isinstance(self.committed, bool):
            raise TypeError("committed must be a boolean")
        if not isinstance(self.upstream_output_seen, bool):
            raise TypeError("upstream_output_seen must be a boolean")
        if not isinstance(self.tool_output_seen, bool):
            raise TypeError("tool_output_seen must be a boolean")
        if not isinstance(self.tool_execution_started, bool):
            raise TypeError("tool_execution_started must be a boolean")
        if not isinstance(self.irreversible_action, bool):
            raise TypeError("irreversible_action must be a boolean")
        if not isinstance(self.accepted_response, bool):
            raise TypeError("accepted_response must be a boolean")
        if not isinstance(self.client_disconnected, bool):
            raise TypeError("client_disconnected must be a boolean")
        if failure is not None and failure.accepted_response:
            object.__setattr__(self, "accepted_response", True)
        if failure is not None and failure.client_disconnect:
            object.__setattr__(self, "client_disconnected", True)
        if self.committed and state is CommitState.UNCOMMITTED:
            state = CommitState.CLIENT_HEADERS
            object.__setattr__(self, "commitment_state", state)

        if self.status_code is not None and (
            isinstance(self.status_code, bool)
            or not isinstance(self.status_code, int)
            or not 100 <= self.status_code <= 599
        ):
            raise ValueError("attempt status_code must be between 100 and 599")
        if failure is None and self.status_code is not None and self.status_code >= 400:
            failure = classify_status_failure(
                self.status_code,
                before_commit=(
                    state is CommitState.UNCOMMITTED
                    and not self.upstream_output_seen
                    and not self.tool_output_seen
                    and not self.tool_execution_started
                ),
            )
            object.__setattr__(self, "failure", failure)
        if failure is not None and self.status_code is None and failure.status_code is not None:
            object.__setattr__(self, "status_code", failure.status_code)

    @property
    def success(self) -> bool:
        return self.failure is None

    @property
    def committed_or_output_seen(self) -> bool:
        return (
            self.commitment_state is not CommitState.UNCOMMITTED
            or self.upstream_output_seen
            or self.tool_output_seen
            or self.tool_execution_started
            or self.irreversible_action
        )


class CommitGuard:
    """Monotonic, request-local downstream commitment and replay guard."""

    _STATE_ORDER = {
        CommitState.UNCOMMITTED: 0,
        CommitState.CLIENT_HEADERS: 1,
        CommitState.CLIENT_BODY: 2,
    }

    def __init__(self, commitment_state: CommitState = CommitState.UNCOMMITTED) -> None:
        try:
            state = commitment_state if isinstance(commitment_state, CommitState) else CommitState(commitment_state)
        except (TypeError, ValueError) as error:
            raise ValueError("commitment_state is not supported") from error
        self._lock = threading.RLock()
        self._commitment_state = state
        self._upstream_output_seen = False
        self._tool_output_seen = False
        self._tool_execution_started = False
        self._irreversible_action = False
        self._accepted_response = False
        self._client_disconnected = False

    @property
    def commitment_state(self) -> CommitState:
        with self._lock:
            return self._commitment_state

    @property
    def state(self) -> CommitState:
        return self.commitment_state

    @property
    def committed(self) -> bool:
        return self.commitment_state is not CommitState.UNCOMMITTED

    @property
    def downstream_committed(self) -> bool:
        return self.committed

    @property
    def upstream_output_seen(self) -> bool:
        with self._lock:
            return self._upstream_output_seen

    @property
    def tool_output_seen(self) -> bool:
        with self._lock:
            return self._tool_output_seen

    @property
    def tool_execution_started(self) -> bool:
        with self._lock:
            return self._tool_execution_started

    @property
    def irreversible_action(self) -> bool:
        with self._lock:
            return self._irreversible_action

    @property
    def accepted_response(self) -> bool:
        with self._lock:
            return self._accepted_response

    @property
    def client_disconnected(self) -> bool:
        with self._lock:
            return self._client_disconnected

    @property
    def can_failover(self) -> bool:
        with self._lock:
            return not (
                self._commitment_state is not CommitState.UNCOMMITTED
                or self._upstream_output_seen
                or self._tool_output_seen
                or self._tool_execution_started
                or self._irreversible_action
                or self._client_disconnected
            )

    @property
    def can_replay(self) -> bool:
        return self.can_failover

    def _commit(self, state: CommitState) -> None:
        with self._lock:
            if self._STATE_ORDER[state] > self._STATE_ORDER[self._commitment_state]:
                self._commitment_state = state

    def commit(self, state: CommitState = CommitState.CLIENT_HEADERS) -> None:
        if not isinstance(state, CommitState):
            try:
                state = CommitState(state)
            except (TypeError, ValueError) as error:
                raise ValueError("commitment_state is not supported") from error
        self._commit(state)

    def mark_headers_sent(self) -> None:
        self._commit(CommitState.CLIENT_HEADERS)

    def mark_client_headers(self) -> None:
        self.mark_headers_sent()

    def mark_body_sent(self) -> None:
        self._commit(CommitState.CLIENT_BODY)

    def mark_client_body(self) -> None:
        self.mark_body_sent()

    def mark_response_accepted(self) -> None:
        with self._lock:
            self._accepted_response = True

    def observe_upstream_output(self, *, tool_output: bool = False) -> None:
        with self._lock:
            self._upstream_output_seen = True
            if tool_output:
                self._tool_output_seen = True

    def mark_output_seen(self, *, tool_output: bool = False) -> None:
        self.observe_upstream_output(tool_output=tool_output)

    def mark_tool_output(self) -> None:
        self.observe_upstream_output(tool_output=True)

    def mark_tool_execution_started(self) -> None:
        with self._lock:
            self._tool_execution_started = True

    def mark_irreversible_action(self) -> None:
        with self._lock:
            self._irreversible_action = True

    def mark_client_disconnect(self) -> None:
        with self._lock:
            self._client_disconnected = True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "commitment_state": self._commitment_state,
                "committed": self._commitment_state is not CommitState.UNCOMMITTED,
                "upstream_output_seen": self._upstream_output_seen,
                "tool_output_seen": self._tool_output_seen,
                "tool_execution_started": self._tool_execution_started,
                "irreversible_action": self._irreversible_action,
                "accepted_response": self._accepted_response,
                "client_disconnected": self._client_disconnected,
            }


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """A bounded relay unit; incomplete units remain private until completed."""

    data: Any
    complete: bool = True
    tool_output: bool = False
    tool_execution_started: bool = False
    irreversible_action: bool = False

    def __post_init__(self) -> None:
        for name in (
            "complete",
            "tool_output",
            "tool_execution_started",
            "irreversible_action",
        ):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"stream chunk {name} must be a boolean")


@dataclass(frozen=True, slots=True)
class StreamingAttempt:
    """The adapter-owned accepted response and its relayable event stream."""

    events: Iterable[Any] = ()
    status_code: int = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    accepted: bool = True
    response: Any = None
    failure: FailureClass | None = None

    def __post_init__(self) -> None:
        if isinstance(self.status_code, bool) or not isinstance(self.status_code, int):
            raise TypeError("streaming attempt status_code must be an integer")
        if not 100 <= self.status_code <= 599:
            raise ValueError("streaming attempt status_code must be between 100 and 599")
        if not isinstance(self.accepted, bool):
            raise TypeError("streaming attempt accepted must be a boolean")
        if self.failure is not None and not isinstance(self.failure, FailureClass):
            raise TypeError("streaming attempt failure must be a FailureClass or None")
        if not isinstance(self.headers, Mapping):
            raise TypeError("streaming attempt headers must be a mapping")
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


@dataclass(frozen=True, slots=True)
class ReplayContract:
    """Caller proof required before an ambiguous request may be replayed."""

    idempotency_key: str | None = None
    body_hash: str | None = None
    principal_hash: str | None = None
    adapter_idempotent: bool = False
    replay_domain: str | None = None
    target_replay_domains: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.replay_domain is not None and not _valid_replay_identifier(self.replay_domain):
            raise ValueError("replay_domain must be a bounded identifier or None")
        for name, value in (
            ("idempotency_key", self.idempotency_key),
            ("body_hash", self.body_hash),
            ("principal_hash", self.principal_hash),
        ):
            if value is not None and not _valid_replay_identifier(value):
                raise ValueError(f"{name} must be a bounded identifier or None")
        if not isinstance(self.adapter_idempotent, bool):
            raise TypeError("adapter_idempotent must be a boolean")
        domains = self.target_replay_domains
        if domains is None:
            domains = {}
        if not isinstance(domains, Mapping):
            raise TypeError("target_replay_domains must be a mapping")
        normalized: dict[str, str] = {}
        for target, domain in domains.items():
            if len(normalized) >= _MAX_REPLAY_TARGETS:
                raise ValueError("target_replay_domains exceeds the bounded target limit")
            if not _valid_replay_identifier(target) or not _valid_replay_identifier(domain):
                raise ValueError("target_replay_domains must contain bounded identifiers")
            normalized[target] = domain
        object.__setattr__(self, "target_replay_domains", MappingProxyType(normalized))

    @property
    def key(self) -> str | None:
        return self.idempotency_key

    @property
    def valid(self) -> bool:
        return (
            isinstance(self.idempotency_key, str)
            and bool(self.idempotency_key)
            and isinstance(self.body_hash, str)
            and bool(self.body_hash)
            and isinstance(self.principal_hash, str)
            and bool(self.principal_hash)
            and isinstance(self.adapter_idempotent, bool)
            and self.adapter_idempotent
            and _valid_replay_identifier(self.replay_domain)
            and bool(self.target_replay_domains)
            and all(
                domain == self.replay_domain
                for domain in self.target_replay_domains.values()
            )
        )


class IdempotencyRegistry:
    """Bounded process-local binding of principal/key pairs to body hashes."""

    def __init__(
        self,
        max_entries: int = 4096,
        *,
        replay_window_seconds: float = 300.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(max_entries, bool)
            or not isinstance(max_entries, int)
            or not 1 <= max_entries <= _MAX_REPLAY_ENTRIES
        ):
            raise ValueError(
                f"max_entries must be an integer between 1 and {_MAX_REPLAY_ENTRIES}"
            )
        if (
            isinstance(replay_window_seconds, bool)
            or not isinstance(replay_window_seconds, (int, float))
            or not math.isfinite(float(replay_window_seconds))
            or not 0 < replay_window_seconds <= _MAX_REPLAY_WINDOW_SECONDS
        ):
            raise ValueError(
                "replay_window_seconds must be a positive finite number "
                f"no greater than {_MAX_REPLAY_WINDOW_SECONDS:g}"
            )
        if not callable(monotonic):
            raise TypeError("monotonic must be callable")
        self._max_entries = max_entries
        self._replay_window_seconds = float(replay_window_seconds)
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._bindings: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._tombstones: OrderedDict[str, float] = OrderedDict()
        self._last_now: float | None = None
        self.eviction_count = 0

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def replay_window_seconds(self) -> float:
        return self._replay_window_seconds

    @property
    def tombstone_count(self) -> int:
        with self._lock:
            now = self._clock_now()
            if now is not None:
                self._prune(now)
            return len(self._tombstones)

    @property
    def binding_count(self) -> int:
        with self._lock:
            now = self._clock_now()
            if now is not None:
                self._prune(now)
            return len(self._bindings)

    def _clock_now(self) -> float | None:
        """Read a monotonic clock without allowing rollback or invalid input."""

        try:
            now = float(self._monotonic())
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(now):
            return None
        if self._last_now is not None:
            now = max(now, self._last_now)
        self._last_now = now
        return now

    def _prune(self, now: float) -> None:
        expired_bindings = [
            identity
            for identity, (_body_hash, expires_at) in self._bindings.items()
            if expires_at <= now
        ]
        for identity in expired_bindings:
            self._bindings.pop(identity, None)
        expired_tombstones = [
            identity
            for identity, expires_at in self._tombstones.items()
            if expires_at <= now
        ]
        for identity in expired_tombstones:
            self._tombstones.pop(identity, None)

    def bind(self, contract: ReplayContract | None) -> bool:
        if contract is None or not contract.valid:
            return False
        identity = hashlib.sha256(
            f"{contract.principal_hash}\x00{contract.idempotency_key}".encode("utf-8")
        ).hexdigest()
        with self._lock:
            now = self._clock_now()
            if now is None:
                return False
            self._prune(now)
            existing = self._bindings.get(identity)
            if existing is not None:
                existing_body, _expires_at = existing
                if existing_body != contract.body_hash:
                    return False
                self._bindings.move_to_end(identity)
                return True
            if identity in self._tombstones:
                return False
            if len(self._bindings) >= self._max_entries:
                # A live tombstone is a safety record: dropping it under
                # pressure would permit the same key to be replayed before
                # its replay window expires. Reject new identities until a
                # tombstone naturally expires instead.
                if len(self._tombstones) >= self._max_entries:
                    return False
                evicted_identity, (_body_hash, _expires_at) = self._bindings.popitem(last=False)
                self._tombstones[evicted_identity] = now + self._replay_window_seconds
                self.eviction_count += 1
            self._bindings[identity] = (
                str(contract.body_hash),
                now + self._replay_window_seconds,
            )
            return True


class StreamingRelay:
    """Relay complete upstream chunks while keeping commitment request-local."""

    def __init__(
        self,
        downstream: Any,
        *,
        guard: CommitGuard | None = None,
        max_buffer_bytes: int = 1_048_576,
    ) -> None:
        if isinstance(max_buffer_bytes, bool) or not isinstance(max_buffer_bytes, int) or max_buffer_bytes < 1:
            raise ValueError("max_buffer_bytes must be a positive integer")
        self.downstream = downstream
        self.guard = guard or CommitGuard()
        self.max_buffer_bytes = max_buffer_bytes

    def relay(self, attempt: StreamingAttempt) -> AttemptResult:
        if not isinstance(attempt, StreamingAttempt):
            return self._result(FailureClass())
        if attempt.accepted:
            self.guard.mark_response_accepted()
        if attempt.failure is not None:
            return self._result(
                attempt.failure,
                response=attempt.response,
                status_code=(
                    attempt.failure.status_code
                    if attempt.failure.status_code is not None
                    else (attempt.status_code if attempt.status_code >= 400 else None)
                ),
            )
        # A transport that reports no accepted upstream response remains
        # eligible for the ordinary pre-acceptance connection failover path,
        # regardless of the placeholder status code carried by the attempt.
        if not attempt.accepted:
            return self._result(
                FailureClass(
                    reason=FailureReason.CONNECTION_ERROR,
                    scope=FailureScope.FAILURE_DOMAIN,
                    retryable=True,
                ),
                response=attempt.response,
                status_code=attempt.status_code,
            )
        if not 200 <= attempt.status_code < 300:
            failure = classify_status_failure(
                attempt.status_code,
                before_commit=self.guard.can_failover,
            )
            return self._result(
                failure,
                response=attempt.response,
                status_code=attempt.status_code,
            )
        # 204 and 205 are successful responses whose HTTP semantics forbid a
        # message body. Commit only the headers and do not even consume the
        # adapter event source, so an accidental body cannot leak downstream.
        if attempt.status_code in {204, 205}:
            if not self.guard.committed:
                self.guard.mark_headers_sent()
                try:
                    self._send_headers(attempt.status_code, attempt.headers)
                except (BrokenPipeError, ConnectionResetError):
                    self.guard.mark_client_disconnect()
                    return self._result(self._client_disconnect(), response=attempt.response)
                except Exception:
                    return self._result(FailureClass(), response=attempt.response)
            return self._result(None, response=attempt.response, status_code=attempt.status_code)

        held: list[Any] = []
        held_bytes = 0
        relayed = False
        exhausted = False
        iterator: Any = None
        closed = False

        def close_once() -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            # Most adapters return a closable iterator. If iterator creation
            # itself fails, close the original event source when it exposes
            # the same lifecycle hook.
            self._close_iterator(iterator, attempt.events)

        try:
            try:
                iterator = iter(attempt.events)
            except Exception as error:
                return self._result(self._upstream_exception(error), response=attempt.response)

            while True:
                try:
                    raw_chunk = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                except Exception as error:
                    return self._result(
                        self._upstream_exception(error),
                        response=attempt.response,
                        status_code=attempt.status_code,
                    )

                try:
                    chunk = self._normalize_chunk(raw_chunk)
                    if chunk.tool_output:
                        self.guard.mark_tool_output()
                    if chunk.tool_execution_started:
                        self.guard.mark_tool_execution_started()
                    if chunk.irreversible_action:
                        self.guard.mark_irreversible_action()

                    # Ordinary buffered text has not crossed the downstream
                    # seam yet, so it remains replay-safe until send_body.
                    if chunk.data is not None:
                        held.append(chunk.data)
                        held_bytes += self._data_size(chunk.data)
                        if held_bytes > self.max_buffer_bytes:
                            return self._result(FailureClass(), response=attempt.response)
                    if not chunk.complete:
                        continue

                    data = self._join(held)
                    held.clear()
                    held_bytes = 0
                    if data is None or data == b"" or data == "":
                        continue
                    if not self.guard.committed:
                        self.guard.mark_headers_sent()
                        try:
                            self._send_headers(attempt.status_code, attempt.headers)
                        except (BrokenPipeError, ConnectionResetError):
                            self.guard.mark_client_disconnect()
                            return self._result(self._client_disconnect(), response=attempt.response)
                    self.guard.observe_upstream_output()
                    self.guard.mark_body_sent()
                    try:
                        self._send_body(data)
                    except (BrokenPipeError, ConnectionResetError):
                        self.guard.mark_client_disconnect()
                        return self._result(self._client_disconnect(), response=attempt.response)
                    relayed = True
                except Exception:
                    return self._result(FailureClass(), response=attempt.response)
        finally:
            if not exhausted:
                close_once()

        if not relayed:
            return self._result(self._ambiguous_failure(), response=attempt.response)
        return self._result(None, response=attempt.response, status_code=attempt.status_code)

    @staticmethod
    def _close_iterator(iterator: Any, fallback: Any = None) -> None:
        seen: set[int] = set()
        for candidate in (iterator, fallback):
            if candidate is None or id(candidate) in seen:
                continue
            seen.add(id(candidate))
            close = getattr(candidate, "close", None)
            if not callable(close):
                continue
            try:
                close()
            except Exception:
                # Cleanup must never mask the upstream/send failure.
                pass
            # Attempt one lifecycle close only. In particular, do not call a
            # fallback object's close hook after this hook raised: adapters
            # may expose both handles for the same underlying stream.
            return

    @staticmethod
    def _normalize_chunk(raw: Any) -> StreamChunk:
        if isinstance(raw, StreamChunk):
            return raw
        if isinstance(raw, Mapping) and any(
            key in raw
            for key in (
                "data",
                "complete",
                "tool_output",
                "tool_execution_started",
                "irreversible_action",
            )
        ):
            return StreamChunk(
                data=raw.get("data"),
                complete=raw.get("complete", True),
                tool_output=raw.get("tool_output", False),
                tool_execution_started=raw.get("tool_execution_started", False),
                irreversible_action=raw.get("irreversible_action", False),
            )
        return StreamChunk(raw)

    @staticmethod
    def _data_size(data: Any) -> int:
        if isinstance(data, bytes):
            return len(data)
        if isinstance(data, str):
            return len(data.encode("utf-8"))
        return len(repr(data).encode("utf-8"))

    @staticmethod
    def _join(chunks: list[Any]) -> Any:
        if not chunks:
            return None
        if len(chunks) == 1:
            return chunks[0]
        if all(isinstance(item, bytes) for item in chunks):
            return b"".join(chunks)
        if all(isinstance(item, str) for item in chunks):
            return "".join(chunks)
        return tuple(chunks)

    def _send_headers(self, status_code: int, headers: Mapping[str, str]) -> None:
        send_headers = getattr(self.downstream, "send_headers", None)
        if callable(send_headers):
            send_headers(status_code, dict(headers))
            return
        send_response = getattr(self.downstream, "send_response", None)
        if not callable(send_response):
            raise TypeError("downstream must provide send_headers or send_response")
        send_response(status_code)
        send_header = getattr(self.downstream, "send_header", None)
        if not callable(send_header):
            raise TypeError("downstream with send_response must provide send_header")
        for name, value in headers.items():
            send_header(name, value)
        end_headers = getattr(self.downstream, "end_headers", None)
        if not callable(end_headers):
            raise TypeError("downstream with send_response must provide end_headers")
        end_headers()

    def _send_body(self, data: Any) -> None:
        write = getattr(self.downstream, "write", None)
        if not callable(write):
            write = getattr(self.downstream, "send_body", None)
        if not callable(write):
            raise TypeError("downstream must provide write or send_body")
        write(data)

    def _result(
        self,
        failure: FailureClass | None,
        *,
        response: Any = None,
        status_code: int | None = None,
    ) -> AttemptResult:
        if failure is not None and failure.status_code is not None:
            status_code = failure.status_code
        elif failure is not None and status_code == 200:
            status_code = None
        fields = self.guard.snapshot()
        return AttemptResult(
            response=response,
            failure=failure,
            status_code=status_code,
            **fields,
        )

    @staticmethod
    def _client_disconnect() -> FailureClass:
        return FailureClass(
            reason=FailureReason.CLIENT_DISCONNECT,
            scope=FailureScope.NONE,
            client_disconnect=True,
        )

    def _upstream_exception(self, error: Exception) -> FailureClass:
        if isinstance(error, TimeoutError):
            return self._ambiguous_failure()
        if isinstance(error, ConnectionError) and not self.guard.accepted_response:
            return FailureClass(
                reason=FailureReason.CONNECTION_ERROR,
                scope=FailureScope.FAILURE_DOMAIN,
                retryable=True,
            )
        if isinstance(error, ConnectionError):
            return self._ambiguous_failure()
        return FailureClass()

    def _ambiguous_failure(self) -> FailureClass:
        return FailureClass(
            reason=FailureReason.AMBIGUOUS,
            scope=FailureScope.NONE,
            ambiguous=True,
            accepted_response=self.guard.accepted_response,
            status_code=504,
        )


@dataclass(frozen=True, slots=True)
class AttemptLease:
    """An active-attempt counter lease."""

    lease_id: int
    target: str
    account_id: str | None = None


class AttemptAccounting:
    """Small process-local active-attempt ledger with exception-safe release."""

    def __init__(self, max_concurrent: int | Mapping[str, int] | None = None) -> None:
        self._max_concurrent = max_concurrent
        self._lock = threading.RLock()
        self._next_id = 0
        self._leases: dict[int, AttemptLease] = {}
        self.release_count = 0

    def _limit(self, target: str) -> int | None:
        if self._max_concurrent is None:
            return None
        if isinstance(self._max_concurrent, Mapping):
            value = self._max_concurrent.get(target)
            return None if value is None else int(value)
        return int(self._max_concurrent)

    def acquire(self, context: AttemptContext) -> AttemptLease | None:
        with self._lock:
            limit = self._limit(context.target)
            active = sum(1 for lease in self._leases.values() if lease.target == context.target)
            if limit is not None and active >= limit:
                return None
            self._next_id += 1
            lease = AttemptLease(self._next_id, context.target, context.account_id)
            self._leases[lease.lease_id] = lease
            return lease

    def release(self, lease: AttemptLease) -> None:
        with self._lock:
            if self._leases.pop(lease.lease_id, None) is not None:
                self.release_count += 1

    @property
    def active_total(self) -> int:
        with self._lock:
            return len(self._leases)

    def active_for(self, target: str) -> int:
        with self._lock:
            return sum(1 for lease in self._leases.values() if lease.target == target)


@dataclass
class RouterHooks:
    """Injected runtime gates and clock used by :class:`FailoverRouter`.

    Gate callbacks receive an :class:`AttemptContext` and return a
    :class:`GateDecision`, a boolean, or a mapping containing ``allowed`` and
    ``reason``.  Missing secondary gates deny access, which keeps an explicit
    policy fail-closed.  Missing primary gates leave admission to the
    existing single-attempt primitive.
    """

    readiness: Callable[[AttemptContext], Any] | None = None
    throttle: Callable[[AttemptContext], Any] | None = None
    fairness: Callable[[AttemptContext], Any] | None = None
    accounting: AttemptAccounting | None = None
    circuit_registry: CircuitRegistry | None = None
    acquire_attempt: Callable[[AttemptContext], Any] | None = None
    release_attempt: Callable[..., Any] | None = None
    release_lease: Callable[..., Any] | None = None
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Any] = time.sleep
    random_uniform: Callable[[float, float], float] = random.uniform
    observability: Any = None
    account_pool: Any = None


@dataclass(frozen=True, slots=True)
class RoutingResult:
    """The bounded result of one request-local route execution."""

    trace_id: str
    requested_model: str
    response: Any = None
    failure: FailureClass | None = None
    status_code: int | None = None
    final_model: str | None = None
    failover_count: int = 0
    attempts: tuple[dict[str, Any], ...] = ()
    skipped_candidates: tuple[dict[str, Any], ...] = ()
    observed_candidates: tuple[dict[str, Any], ...] = ()
    outcome: str = "success"
    headers: Mapping[str, str] = field(default_factory=dict)
    trace: Mapping[str, Any] = field(default_factory=dict)

    @property
    def success(self) -> bool:
        return self.failure is None

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def final_reason(self) -> str | None:
        if self.failure is None:
            return "success"
        return self.failure.reason.value

    @property
    def final_status(self) -> int | None:
        return self.status_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "requested_model": self.requested_model,
            "final_model": self.final_model,
            "final_reason": self.final_reason,
            "final_status": self.final_status,
            "failover_count": self.failover_count,
            "attempts": [dict(attempt) for attempt in self.attempts],
            "skipped_candidates": [dict(candidate) for candidate in self.skipped_candidates],
            "observed_candidates": [dict(candidate) for candidate in self.observed_candidates],
            "outcome": self.outcome,
            "headers": dict(self.headers),
            "trace": dict(self.trace),
        }


@dataclass(slots=True)
class _CircuitRuntimeLease:
    """Router-owned gate lease that defers health update until dispatch ends."""

    registry: CircuitRegistry
    lease: Any
    completed: bool = False

    def record(self, result: AttemptResult) -> None:
        if self.completed:
            return
        self.completed = True
        self.registry.release(self.lease, result)

    def release(self) -> None:
        self.registry.release(self.lease, cancelled=not self.completed)


class FailoverRouter:
    """Execute a :class:`CandidatePlan` without replacing upstream adapters."""

    _GATE_DEFAULT_REASONS = {
        "readiness": SkipReason.NOT_READY.value,
        "throttle": SkipReason.ROUTE_THROTTLED.value,
        "fairness": SkipReason.ROUTE_FAIRNESS_DENIED.value,
    }
    _CIRCUIT_SKIP_REASONS = frozenset({
        "model_circuit_open",
        "endpoint_circuit_open",
        "account_circuit_open",
        "circuit_capacity_exhausted",
        "circuit_clock_unavailable",
    })

    def __init__(
        self,
        hooks: RouterHooks | None = None,
        *,
        single_attempt: Callable[..., Any] | None = None,
        idempotency_registry: IdempotencyRegistry | None = None,
        circuit_registry: CircuitRegistry | None = None,
        observability: Any = None,
        account_pool: Any = None,
    ) -> None:
        self.hooks = hooks or RouterHooks()
        self.accounting = self.hooks.accounting or AttemptAccounting()
        self.single_attempt = single_attempt
        self.idempotency_registry = idempotency_registry or IdempotencyRegistry()
        # Circuit admission is opt-in so aliases and callers that predate P5
        # retain their exact legacy gate/lease behavior. Production wiring can
        # inject one process-local registry through this argument or hooks.
        self.circuit_registry = circuit_registry or self.hooks.circuit_registry
        self.observability = observability if observability is not None else self.hooks.observability
        self.account_pool = account_pool if account_pool is not None else self.hooks.account_pool

    def execute(
        self,
        plan: CandidatePlan,
        request: Any,
        dispatch: Callable[..., Any] | None = None,
        *,
        legacy_dispatch: Callable[..., Any] | None = None,
        replay_contract: ReplayContract | Mapping[str, Any] | None = None,
    ) -> RoutingResult:
        """Run one plan.

        ``dispatch`` is intentionally injected.  It is the existing
        single-attempt primitive and is called once per actual upstream
        dispatch.  The optional ``legacy_dispatch`` can preserve a separate
        legacy call signature; it is used only by legacy/observe plans.
        """

        if not isinstance(plan, CandidatePlan):
            raise TypeError("plan must be a CandidatePlan")
        dispatch = dispatch or self.single_attempt
        if not callable(dispatch):
            raise TypeError("dispatch must be callable")
        replay_contract = self._normalize_replay_contract(replay_contract)
        if replay_contract is not None:
            self.idempotency_registry.bind(replay_contract)

        if plan.mode in {"legacy", "observe"}:
            result = self._execute_legacy(plan, request, legacy_dispatch or dispatch)
            if plan.mode == "observe":
                observed = tuple(self._observed_candidates(plan))
                skipped = tuple(item for item in observed if not item["eligible"])
                result = RoutingResult(
                    trace_id=result.trace_id,
                    requested_model=result.requested_model,
                    response=result.response,
                    failure=result.failure,
                    status_code=result.status_code,
                    final_model=result.final_model,
                    failover_count=0,
                    attempts=result.attempts,
                    skipped_candidates=skipped,
                    observed_candidates=observed,
                    outcome=result.outcome,
                )
            return self._publish_result(plan, result)

        return self._publish_result(
            plan,
            self._execute_active(plan, request, dispatch, replay_contract=replay_contract),
        )

    def _publish_result(self, plan: CandidatePlan, result: RoutingResult) -> RoutingResult:
        """Attach bounded public metadata and publish telemetry best-effort.

        This runs only after routing has completed.  A malformed trace value or
        failing telemetry sink therefore cannot alter dispatch, admission, or
        the selected response.
        """

        response = result.response
        if result.outcome == "exhausted":
            try:
                response = build_exhaustion_response(
                    trace_id=result.trace_id,
                    failure=result.failure,
                    failover_count=result.failover_count,
                    attempts=result.attempts,
                    skipped_candidates=result.skipped_candidates,
                    status_code=result.status_code,
                    retry_after_ms=(
                        result.failure.retry_after_ms if result.failure is not None else None
                    ),
                )
            except Exception:
                # Keep a deterministic, minimal response even if an injected
                # failure object is malformed.
                response = {
                    "error": {
                        "type": "citadel_routing_exhausted",
                        "code": "all_candidates_exhausted",
                        "message": "No eligible upstream route completed before client commitment.",
                        "trace_id": str(result.trace_id)[:128],
                    }
                }

        trace_payload: dict[str, Any] = {}
        try:
            trace = RoutingTrace.from_result(plan, result)
            trace_payload = trace.finalize(
                final_model=result.final_model,
                final_reason=result.final_reason,
                final_status=result.status_code,
                failover_count=result.failover_count,
                outcome=result.outcome,
            )
        except Exception:
            # Trace construction is strictly non-critical.  Preserve the
            # stable trace identifier for callers without leaking raw data.
            trace_payload = {
                "trace_id": str(result.trace_id)[:128],
                "requested_alias_or_model": str(result.requested_model)[:128],
                "attempts": [],
                "skipped_candidates": [],
                "failover_count": max(0, min(int(result.failover_count), 64)),
                "outcome": result.outcome if result.outcome in {"success", "terminal", "exhausted"} else "unknown",
            }

        headers = response_headers(
            trace_id=result.trace_id,
            final_model=result.final_model,
            failover_count=result.failover_count,
            enabled=plan.mode in {"active", "observe"},
        )
        published = replace(
            result,
            response=response,
            headers=MappingProxyType(headers),
            trace=MappingProxyType(trace_payload),
        )
        publish_observability(self.observability, trace_payload)
        return published

    def execute_streaming(
        self,
        plan: CandidatePlan,
        request: Any,
        dispatch: Callable[..., Any],
        downstream: Any,
        *,
        guard: CommitGuard | None = None,
        replay_contract: ReplayContract | Mapping[str, Any] | None = None,
        max_buffer_bytes: int = 1_048_576,
    ) -> RoutingResult:
        """Execute a streaming plan through the P3 loop and safe relay boundary."""

        if not callable(dispatch):
            raise TypeError("dispatch must be callable")
        guard = guard or CommitGuard()
        relay = StreamingRelay(
            downstream,
            guard=guard,
            max_buffer_bytes=max_buffer_bytes,
        )

        def stream_dispatch(context: AttemptContext) -> AttemptResult:
            try:
                raw = self._invoke_dispatch(dispatch, context)
            except (BrokenPipeError, ConnectionResetError):
                guard.mark_client_disconnect()
                return relay._result(relay._client_disconnect())
            except Exception as error:
                return relay._result(relay._upstream_exception(error))

            if isinstance(raw, AttemptResult):
                return self._apply_guard(raw, guard)
            if isinstance(raw, FailureClass):
                return relay._result(raw)
            if isinstance(raw, StreamingAttempt):
                return relay.relay(raw)
            if isinstance(raw, Mapping):
                return relay.relay(self._streaming_attempt_from_mapping(raw))
            return relay.relay(StreamingAttempt(events=raw))

        result = self.execute(
            plan,
            request,
            stream_dispatch,
            replay_contract=replay_contract,
        )
        if result.failure is not None and not guard.committed and not guard.client_disconnected:
            guard.mark_headers_sent()
            try:
                relay._send_headers(result.status_code or 503, {})
            except (BrokenPipeError, ConnectionResetError):
                guard.mark_client_disconnect()
        return result

    route = execute

    def _execute_legacy(
        self,
        plan: CandidatePlan,
        request: Any,
        dispatch: Callable[..., Any],
    ) -> RoutingResult:
        context = AttemptContext(
            trace_id=plan.trace_id,
            requested_model=plan.requested_model,
            target=plan.primary_target,
            request=request,
            ordinal=1,
            failover_count=0,
            deadline_at_monotonic=None,
            timeout_seconds=None,
            primary=True,
        )
        started = self._now()
        result = self._dispatch(dispatch, context)
        attempt = self._attempt_record(context, started, result, dispatched=True)
        return RoutingResult(
            trace_id=plan.trace_id,
            requested_model=plan.requested_model,
            response=result.response,
            failure=result.failure,
            status_code=result.status_code,
            final_model=plan.primary_target,
            attempts=(attempt,),
            outcome="success" if result.success else "terminal",
        )

    def _execute_active(
        self,
        plan: CandidatePlan,
        request: Any,
        dispatch: Callable[..., Any],
        *,
        replay_contract: ReplayContract | None = None,
    ) -> RoutingResult:
        attempts: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        failed_domains = set(plan.failed_domains)
        attempted_pairs: set[tuple[str, str | None]] = set()
        failover_count = 0
        last_failure: FailureClass | None = None
        last_dispatched_target = plan.primary_target
        all_retryable_rate_limits = True
        saw_non_rate_limit_failure = False
        minimum_retry_after_ms: int | None = None
        replay_authorized_domain: str | None = None

        route_candidates: list[tuple[str, Any, bool]] = [(plan.primary_target, None, True)]
        route_candidates.extend(
            (evaluation.target, evaluation, False)
            for evaluation in plan.candidate_evaluations
        )

        for index, (target, evaluation, is_primary) in enumerate(route_candidates):
            if len(attempts) >= plan.max_attempts:
                break

            if index > 0:
                failover_count += 1

            if evaluation is not None and not evaluation.eligible:
                skipped.append(self._skip_record(target, self._skip_reason(evaluation.skip_reason)))
                continue

            domain = plan.failure_domains.get(target)
            if replay_authorized_domain is not None and (
                replay_contract is None
                or replay_contract.target_replay_domains.get(target)
                != replay_authorized_domain
            ):
                return RoutingResult(
                    trace_id=plan.trace_id,
                    requested_model=plan.requested_model,
                    failure=last_failure,
                    status_code=(last_failure.status_code if last_failure else None),
                    final_model=last_dispatched_target,
                    failover_count=failover_count,
                    attempts=tuple(attempts),
                    skipped_candidates=tuple(skipped),
                    outcome="terminal",
                )
            if not is_primary and domain in failed_domains:
                skipped.append(self._skip_record(target, "same_failure_domain"))
                continue

            if last_failure is not None:
                deadline_failure = self._wait_for_next_dispatch(
                    plan,
                    failover_count,
                    last_failure.retry_after_ms,
                )
                if deadline_failure is not None:
                    return self._exhausted(
                        plan,
                        attempts,
                        skipped,
                        failover_count,
                        deadline_failure,
                        final_model=last_dispatched_target,
                    )

            context = AttemptContext(
                trace_id=plan.trace_id,
                requested_model=plan.requested_model,
                target=target,
                request=request,
                ordinal=len(attempts) + 1,
                failover_count=failover_count,
                deadline_at_monotonic=plan.deadline_at_monotonic,
                timeout_seconds=None,
                primary=is_primary,
                failure_domain=domain,
            )

            account_lease = None
            context = self._select_account_context(context)
            if context is None:
                skipped.append(self._skip_record(target, "account_unavailable"))
                last_failure = self._gate_failure("account_unavailable")
                all_retryable_rate_limits = False
                continue

            gate_failure, gate_reason, _, gate_leases = self._run_gates(
                context,
                is_primary=is_primary,
            )
            if gate_failure is not None:
                skipped.append(self._skip_record(target, gate_reason or "not_ready"))
                last_failure = gate_failure
                minimum_retry_after_ms = self._minimum_retry_after(
                    minimum_retry_after_ms,
                    gate_failure.retry_after_ms,
                )
                if gate_failure.reason is not FailureReason.RATE_LIMIT:
                    all_retryable_rate_limits = False
                continue

            try:
                now = self._now()
                remaining = self._remaining_seconds(plan.deadline_at_monotonic, now)
                if remaining is not None and remaining < 1.0:
                    deadline_failure = self._deadline_failure()
                    skipped.append(self._skip_record(target, "deadline_insufficient"))
                    return self._exhausted(
                        plan,
                        attempts,
                        skipped,
                        failover_count,
                        deadline_failure,
                        final_model=last_dispatched_target,
                    )
                context = self._with_timeout(context, remaining)

                if self.account_pool is not None and context.account_id is not None:
                    try:
                        account_lease = self.account_pool.lease(context.account_id)
                    except Exception:
                        skipped.append(self._skip_record(target, "account_capacity_exhausted"))
                        last_failure = self._gate_failure("account_capacity_exhausted")
                        all_retryable_rate_limits = False
                        continue

                pair = (target, context.account_id)
                if pair in attempted_pairs:
                    skipped.append(self._skip_record(target, "account_unavailable"))
                    continue

                lease = self._acquire_attempt(context)
                if lease is None:
                    skipped.append(self._skip_record(target, "account_capacity_exhausted"))
                    last_failure = self._gate_failure("account_capacity_exhausted")
                    all_retryable_rate_limits = False
                    continue
                attempted_pairs.add(pair)
                started = self._now()
                last_dispatched_target = target
                try:
                    result = self._dispatch(dispatch, context)
                    self._record_circuit_result(gate_leases, result)
                finally:
                    self._release_attempt(lease, context)
                    self._release_account_lease(account_lease)
                    account_lease = None
            finally:
                self._release_account_lease(account_lease)
                self._release_gate_leases(gate_leases)

            attempt = self._attempt_record(context, started, result, dispatched=True)
            attempts.append(attempt)
            if result.success:
                return RoutingResult(
                    trace_id=plan.trace_id,
                    requested_model=plan.requested_model,
                    response=result.response,
                    status_code=result.status_code or 200,
                    final_model=target,
                    failover_count=failover_count,
                    attempts=tuple(attempts),
                    skipped_candidates=tuple(skipped),
                    outcome="success",
                )

            if result.failure is None or not self._retryable_before_commit(
                result,
                plan=plan,
                context=context,
                replay_contract=replay_contract,
            ):
                return RoutingResult(
                    trace_id=plan.trace_id,
                    requested_model=plan.requested_model,
                    response=result.response,
                    failure=result.failure,
                    status_code=result.status_code,
                    final_model=target,
                    failover_count=failover_count,
                    attempts=tuple(attempts),
                    skipped_candidates=tuple(skipped),
                    outcome="terminal",
                )

            if result.failure.ambiguous and replay_contract is not None:
                replay_authorized_domain = replay_contract.replay_domain

            if result.failure.status_code != 429:
                all_retryable_rate_limits = False
                saw_non_rate_limit_failure = True
            minimum_retry_after_ms = self._minimum_retry_after(
                minimum_retry_after_ms,
                result.failure.retry_after_ms,
            )
            last_failure = result.failure
            failed_domains = set(
                update_failed_domains(frozenset(failed_domains), domain, result.failure)
            )

        if last_failure is not None and last_failure.ambiguous:
            final_failure = last_failure
        elif last_failure is not None and not saw_non_rate_limit_failure and all_retryable_rate_limits:
            final_failure = FailureClass(
                reason=FailureReason.RATE_LIMIT,
                scope=FailureScope.MODEL,
                retryable=False,
                status_code=429,
                retry_after_ms=minimum_retry_after_ms,
            )
        elif self._deadline_expired(plan):
            final_failure = self._deadline_failure()
        else:
            final_failure = FailureClass(
                reason=FailureReason.OVERLOAD,
                scope=FailureScope.NONE,
                retryable=False,
                status_code=503,
            )
        return self._exhausted(
            plan,
            attempts,
            skipped,
            failover_count,
            final_failure,
            final_model=last_dispatched_target,
        )

    def _circuit_keys(self, context: AttemptContext) -> tuple[CircuitKey, ...]:
        target = context.target
        if "/" in target:
            provider, canonical_model = target.split("/", 1)
        else:
            provider, canonical_model = context.provider_kind or "unknown", target
        model_key = CircuitKey.model(provider, canonical_model)
        keys: list[CircuitKey] = [model_key]
        if context.failure_domain:
            keys.append(
                CircuitKey.failure_domain(
                    provider,
                    hash_circuit_identifier(context.failure_domain),
                )
            )
        if context.account_id:
            keys.append(
                CircuitKey.account(
                    provider,
                    hash_circuit_identifier(context.account_id),
                    canonical_model,
                )
            )
        return tuple(keys)

    def _select_account_context(self, context: AttemptContext) -> AttemptContext | None:
        """Attach an opaque pool profile only for explicitly wired Codex routes."""

        pool = self.account_pool
        if pool is None or not context.target.startswith("openai-codex/"):
            return context
        model = context.target.split("/", 1)[1]
        try:
            selection = pool.select(model, context.trace_id)
            if selection is None:
                return None
            return replace(
                context,
                account_id=selection.profile_id,
                provider_kind="openai-codex",
            )
        except Exception:
            # Account metadata is an optional gate; malformed pool state fails
            # closed for that candidate without changing other routes.
            return None

    @staticmethod
    def _release_account_lease(lease: Any) -> None:
        if lease is None:
            return
        try:
            release = getattr(lease, "release", None)
            if callable(release):
                release()
        except Exception:
            return

    def _record_circuit_result(
        self,
        gate_leases: tuple[tuple[Any, AttemptContext], ...],
        result: AttemptResult,
    ) -> None:
        for lease, _context in gate_leases:
            if isinstance(lease, _CircuitRuntimeLease):
                lease.record(result)

    def _run_gates(
        self,
        context: AttemptContext,
        *,
        is_primary: bool,
    ) -> tuple[FailureClass | None, str | None, int | None, tuple[tuple[Any, AttemptContext], ...]]:
        acquired: list[tuple[Any, AttemptContext]] = []
        if self.circuit_registry is not None:
            decision = self.circuit_registry.try_acquire(self._circuit_keys(context))
            if not decision.allowed:
                return (
                    self._gate_failure(decision.reason or "circuit_open"),
                    decision.reason or "circuit_open",
                    None,
                    (),
                )
            if decision.lease is not None:
                acquired.append((_CircuitRuntimeLease(self.circuit_registry, decision.lease), context))
        for name in ("readiness", "throttle", "fairness"):
            hook = getattr(self.hooks, name)
            if hook is None:
                if is_primary:
                    continue
                decision = GateDecision(False, self._GATE_DEFAULT_REASONS[name])
            else:
                raw = None
                try:
                    raw = hook(context)
                    decision = self._normalize_gate(raw, name)
                except Exception:
                    if isinstance(raw, Mapping):
                        self._release_gate(raw.get("lease"), context)
                    decision = GateDecision(False, self._GATE_DEFAULT_REASONS[name])

            if not decision.allowed:
                self._release_gate(decision.lease, context)
                self._release_gate_leases(tuple(acquired))
                return (
                    self._gate_failure(decision.reason or self._GATE_DEFAULT_REASONS[name], decision.retry_after_ms),
                    decision.reason,
                    decision.retry_after_ms,
                    (),
                )
            if decision.lease is not None:
                acquired.append((decision.lease, context))

        # Gate leases live until the attempt ends.  They stay private to the
        # router and are never included in the dispatcher context or trace.
        return None, None, None, tuple(acquired)

    def _release_gate_leases(
        self,
        gate_leases: tuple[tuple[Any, AttemptContext], ...],
    ) -> None:
        for lease, context in reversed(gate_leases):
            self._release_gate(lease, context)

    def _acquire_attempt(self, context: AttemptContext) -> Any:
        if self.hooks.acquire_attempt is not None:
            try:
                raw = self.hooks.acquire_attempt(context)
            except Exception:
                return None
            if isinstance(raw, GateDecision):
                if not raw.allowed:
                    if raw.lease is not None:
                        self._release_attempt(raw.lease, context)
                    return None
                return raw.lease if raw.lease is not None else True
            if isinstance(raw, Mapping):
                lease = raw.get("lease")
                allowed = raw.get("allowed")
                if not isinstance(allowed, bool) or not allowed:
                    if lease is not None:
                        self._release_attempt(lease, context)
                    return None
                return lease if lease is not None else True
            return raw if raw is not False else None
        return self.accounting.acquire(context)

    def _release_attempt(
        self,
        lease: Any,
        context: AttemptContext,
        gate_leases: tuple[tuple[Any, AttemptContext], ...] = (),
    ) -> None:
        try:
            if self.hooks.release_attempt is not None:
                self._invoke_release(self.hooks.release_attempt, lease, context)
            elif isinstance(lease, AttemptLease):
                self.accounting.release(lease)
            elif hasattr(lease, "release"):
                lease.release()
        finally:
            for gate_lease, gate_context in reversed(gate_leases):
                self._release_gate(gate_lease, gate_context)

    def _release_gate(self, lease: Any, context: AttemptContext) -> None:
        if lease is None:
            return
        try:
            if self.hooks.release_lease is not None:
                self._invoke_release(self.hooks.release_lease, lease, context)
            elif callable(lease):
                lease()
            elif hasattr(lease, "release"):
                lease.release()
        except Exception:
            # Cleanup must be best-effort and must never turn a safe release
            # into a second dispatch or leak the next attempt's accounting.
            pass

    def _wait_for_next_dispatch(
        self,
        plan: CandidatePlan,
        failover_count: int,
        retry_after_ms: int | None,
    ) -> FailureClass | None:
        remaining = self._remaining_seconds(plan.deadline_at_monotonic, self._now())
        if remaining is None:
            return None
        if remaining < 1.0:
            return self._deadline_failure()
        backoff = plan.backoff_policy
        exponent = max(0, int(failover_count) - 1)
        exponential_ms = float(backoff.initial_ms) * (float(backoff.multiplier) ** exponent)
        requested_ms = max(exponential_ms, float(retry_after_ms or 0))
        capped_ms = min(float(backoff.max_ms), requested_ms)
        if backoff.jitter_fraction:
            jitter = self.hooks.random_uniform(
                -float(backoff.jitter_fraction), float(backoff.jitter_fraction)
            )
            capped_ms *= max(0.0, 1.0 + float(jitter))
        capped_ms = min(float(backoff.max_ms), capped_ms)
        delay_seconds = capped_ms / 1000.0
        if delay_seconds > max(0.0, remaining - 1.0):
            return self._deadline_failure()
        if delay_seconds:
            self.hooks.sleep(delay_seconds)
        after_sleep = self._remaining_seconds(plan.deadline_at_monotonic, self._now())
        if after_sleep is not None and after_sleep < 1.0:
            return self._deadline_failure()
        return None

    def _dispatch(self, dispatch: Callable[..., Any], context: AttemptContext) -> AttemptResult:
        try:
            raw = self._invoke_dispatch(dispatch, context)
        except Exception as error:
            return self._normalize_exception(error)
        return self._normalize_result(raw)

    @staticmethod
    def _streaming_attempt_from_mapping(raw: Mapping[str, Any]) -> StreamingAttempt:
        failure = raw.get("failure", raw.get("classification"))
        if failure is not None and not isinstance(failure, FailureClass):
            failure = FailureClass()
        events = raw.get("events", raw.get("stream", ()))
        return StreamingAttempt(
            events=events,
            status_code=raw.get("status_code", 200),
            headers=raw.get("headers", {}),
            accepted=raw.get("accepted", True),
            response=raw.get("response"),
            failure=failure,
        )

    @staticmethod
    def _apply_guard(result: AttemptResult, guard: CommitGuard) -> AttemptResult:
        if result.commitment_state is not CommitState.UNCOMMITTED:
            guard.commit(result.commitment_state)
        if result.upstream_output_seen:
            guard.observe_upstream_output()
        if result.tool_output_seen:
            guard.mark_tool_output()
        if result.tool_execution_started:
            guard.mark_tool_execution_started()
        if result.irreversible_action:
            guard.mark_irreversible_action()
        if result.accepted_response:
            guard.mark_response_accepted()
        if result.client_disconnected:
            guard.mark_client_disconnect()
        snapshot = guard.snapshot()
        state = result.commitment_state
        if CommitGuard._STATE_ORDER[snapshot["commitment_state"]] > CommitGuard._STATE_ORDER[state]:
            state = snapshot["commitment_state"]
        return AttemptResult(
            response=result.response,
            failure=result.failure,
            status_code=result.status_code,
            commitment_state=state,
            upstream_output_seen=result.upstream_output_seen or snapshot["upstream_output_seen"],
            tool_output_seen=result.tool_output_seen or snapshot["tool_output_seen"],
            tool_execution_started=(
                result.tool_execution_started or snapshot["tool_execution_started"]
            ),
            irreversible_action=(
                result.irreversible_action or snapshot["irreversible_action"]
            ),
            accepted_response=result.accepted_response or snapshot["accepted_response"],
            client_disconnected=(
                result.client_disconnected or snapshot["client_disconnected"]
            ),
            committed=(
                result.committed
                or snapshot["committed"]
                or state is not CommitState.UNCOMMITTED
            ),
        )

    @staticmethod
    def _normalize_replay_contract(
        raw: ReplayContract | Mapping[str, Any] | None,
    ) -> ReplayContract | None:
        if raw is None or isinstance(raw, ReplayContract):
            return raw
        if not isinstance(raw, Mapping):
            return None
        try:
            return ReplayContract(
                idempotency_key=raw.get("idempotency_key", raw.get("key")),
                body_hash=raw.get("body_hash"),
                principal_hash=raw.get("principal_hash", raw.get("principal")),
                adapter_idempotent=raw.get("adapter_idempotent", False),
                replay_domain=raw.get("replay_domain"),
                target_replay_domains=raw.get(
                    "target_replay_domains",
                    raw.get("replay_domains", {}),
                ),
            )
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _normalize_exception(error: Exception) -> AttemptResult:
        failure = getattr(error, "failure", None) or getattr(error, "classification", None)
        if isinstance(failure, FailureClass):
            return AttemptResult(failure=failure)
        return FailoverRouter._unknown_result()

    @staticmethod
    def _invoke_dispatch(dispatch: Callable[..., Any], context: AttemptContext) -> Any:
        """Accept the canonical context callback plus simple adapter shims."""

        try:
            parameters = list(inspect.signature(dispatch).parameters.values())
        except (TypeError, ValueError):
            return dispatch(context)
        positional = [
            parameter
            for parameter in parameters
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(parameter.kind is inspect.Parameter.VAR_POSITIONAL for parameter in parameters)
        if has_varargs or len(positional) <= 1:
            return dispatch(context)
        if len(positional) == 2:
            return dispatch(context.target, context)
        if len(positional) == 3:
            return dispatch(context.target, context.request, context.timeout_seconds)
        return dispatch(context.target, context.request, context.timeout_seconds, context)

    @staticmethod
    def _normalize_result(raw: Any) -> AttemptResult:
        if raw is None:
            return AttemptResult()
        if isinstance(raw, AttemptResult):
            return raw
        if isinstance(raw, FailureClass):
            return AttemptResult(failure=raw)
        if isinstance(raw, Mapping):
            try:
                failure_markers = [
                    raw[key]
                    for key in ("failure", "classification")
                    if key in raw and raw[key] is not None
                ]
                if any(not isinstance(marker, FailureClass) for marker in failure_markers):
                    return FailoverRouter._unknown_result()
                failure = raw.get("failure")
                classification = raw.get("classification")
                if failure is not None and classification is not None and failure != classification:
                    return FailoverRouter._unknown_result()
                failure = failure or classification

                fields = FailoverRouter._mapping_attempt_fields(raw)
                status_code = raw.get("status_code")
                if status_code is not None and (
                    isinstance(status_code, bool)
                    or not isinstance(status_code, int)
                    or not 100 <= status_code <= 599
                ):
                    return FailoverRouter._unknown_result()

                if isinstance(failure, FailureClass):
                    return AttemptResult(
                        response=raw.get("response"),
                        failure=failure,
                        status_code=status_code,
                        **fields,
                    )
                if status_code is not None and status_code >= 400:
                    state = fields["commitment_state"]
                    failure = classify_status_failure(
                        status_code,
                        before_commit=(
                            not fields["committed"]
                            and state is CommitState.UNCOMMITTED
                            and not fields["upstream_output_seen"]
                            and not fields["tool_output_seen"]
                            and not fields["tool_execution_started"]
                        ),
                        retry_after_ms=raw.get("retry_after_ms"),
                    )
                    return AttemptResult(
                        response=raw.get("response", raw),
                        failure=failure,
                        status_code=status_code,
                        **fields,
                    )
                if status_code is not None:
                    return AttemptResult(
                        response=raw.get("response", raw),
                        status_code=status_code,
                        **fields,
                    )
                if "ok" in raw:
                    if not isinstance(raw["ok"], bool):
                        return FailoverRouter._unknown_result()
                    if raw["ok"] is False:
                        return AttemptResult(failure=FailureClass(), **fields)
                return AttemptResult(response=raw.get("response", raw), **fields)
            except (TypeError, ValueError):
                return FailoverRouter._unknown_result()
        return FailoverRouter._unknown_result()

    @staticmethod
    def _mapping_attempt_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
        fields = {
            "commitment_state": FailoverRouter._normalize_commitment_state(
                raw.get("commitment_state", CommitState.UNCOMMITTED)
            ),
            "committed": raw.get("committed", False),
            "upstream_output_seen": raw.get("upstream_output_seen", False),
            "tool_output_seen": raw.get("tool_output_seen", False),
            "tool_execution_started": raw.get("tool_execution_started", False),
            "irreversible_action": raw.get("irreversible_action", False),
            "accepted_response": raw.get("accepted_response", False),
            "client_disconnected": raw.get("client_disconnected", False),
        }
        for name in (
            "committed",
            "upstream_output_seen",
            "tool_output_seen",
            "tool_execution_started",
            "irreversible_action",
            "accepted_response",
            "client_disconnected",
        ):
            if not isinstance(fields[name], bool):
                raise TypeError(f"mapping {name} must be a boolean")
        retry_after_ms = raw.get("retry_after_ms")
        if retry_after_ms is not None and (
            isinstance(retry_after_ms, bool)
            or not isinstance(retry_after_ms, int)
            or retry_after_ms < 0
        ):
            raise ValueError("mapping retry_after_ms must be a non-negative integer")
        return fields

    @staticmethod
    def _unknown_result() -> AttemptResult:
        return AttemptResult(failure=FailureClass())

    @staticmethod
    def _normalize_gate(raw: Any, name: str) -> GateDecision:
        if isinstance(raw, GateDecision):
            if raw.allowed:
                return raw
            return GateDecision(
                False,
                FailoverRouter._GATE_DEFAULT_REASONS[name],
                raw.retry_after_ms,
                raw.lease,
            )
        if isinstance(raw, bool):
            return GateDecision(raw, None if raw else FailoverRouter._GATE_DEFAULT_REASONS[name])
        if isinstance(raw, Mapping):
            allowed = raw.get("allowed", raw.get("ok", False))
            if not isinstance(allowed, bool):
                raise TypeError("gate decision allowed must be a boolean")
            return GateDecision(
                allowed,
                None if allowed else FailoverRouter._GATE_DEFAULT_REASONS[name],
                raw.get("retry_after_ms"),
                raw.get("lease"),
            )
        return GateDecision(False, FailoverRouter._GATE_DEFAULT_REASONS[name])

    @staticmethod
    def _normalize_commitment_state(raw: Any) -> CommitState:
        if isinstance(raw, CommitState):
            return raw
        try:
            return CommitState(raw)
        except (TypeError, ValueError):
            # A malformed commitment marker must not authorize replay.
            return CommitState.CLIENT_HEADERS

    def _attempt_record(
        self,
        context: AttemptContext,
        started: float,
        result: AttemptResult,
        *,
        dispatched: bool,
    ) -> dict[str, Any]:
        failure = result.failure
        retryable = bool(failure and self._retryable_before_commit(result))
        provider_kind = context.provider_kind
        if provider_kind is None and "/" in context.target:
            provider_kind = context.target.split("/", 1)[0]
        record = {
            "ordinal": context.ordinal,
            "target_model": context.target,
            "provider_kind": provider_kind,
            "failure_domain_hash": self._hash_identifier(context.failure_domain),
            "gate_outcome": "passed",
            "dispatched": dispatched,
            "started_at": started,
            "latency_ms": max(0, int((self._now() - started) * 1000)),
            "status_code": result.status_code,
            "reason": failure.reason.value if failure else "success",
            "failure_scope": failure.scope.value if failure else None,
            "retryable": retryable,
            "ambiguous": bool(failure and failure.ambiguous),
            "commitment_state": result.commitment_state.value,
            "committed": result.committed,
            "upstream_output_seen": result.upstream_output_seen,
            "tool_output_seen": result.tool_output_seen,
            "tool_execution_started": result.tool_execution_started,
            "irreversible_action": result.irreversible_action,
            "accepted_response": result.accepted_response,
            "client_disconnected": result.client_disconnected,
            "outcome": "success" if result.success else ("retryable" if retryable else "terminal"),
        }
        if context.account_id is not None:
            record["account_hash"] = self._hash_identifier(context.account_id)
        return record

    @staticmethod
    def _skip_record(target: str, reason: str) -> dict[str, Any]:
        return {
            "target_model": target,
            "reason": FailoverRouter._skip_reason(reason) or SkipReason.UNKNOWN.value,
            "skipped": True,
        }

    @staticmethod
    def _observed_candidates(plan: CandidatePlan) -> list[dict[str, Any]]:
        return [
            {
                "target_model": evaluation.target,
                "eligible": evaluation.eligible,
                "reason": FailoverRouter._skip_reason(evaluation.skip_reason),
            }
            for evaluation in plan.candidate_evaluations
        ]

    @staticmethod
    def _skip_reason(reason: Any) -> str | None:
        if reason is None:
            return None
        if isinstance(reason, str) and reason in FailoverRouter._CIRCUIT_SKIP_REASONS:
            return reason
        try:
            return SkipReason(getattr(reason, "value", reason)).value
        except (TypeError, ValueError):
            return SkipReason.UNKNOWN.value

    def _retryable_before_commit(
        self,
        result: AttemptResult,
        *,
        plan: CandidatePlan | None = None,
        context: AttemptContext | None = None,
        replay_contract: ReplayContract | None = None,
    ) -> bool:
        if result.failure is None or result.committed_or_output_seen:
            return False
        if result.failure.safe_to_retry:
            return True
        if not result.failure.ambiguous or plan is None or context is None:
            return False
        return self._ambiguous_replay_allowed(plan, context, replay_contract)

    def _ambiguous_replay_allowed(
        self,
        plan: CandidatePlan,
        context: AttemptContext,
        replay_contract: ReplayContract | None,
    ) -> bool:
        if plan.ambiguous_replay_mode != "require_idempotency_key":
            return False
        if replay_contract is None or not replay_contract.valid:
            return False
        # Replay authorization is deliberately independent from the ordinary
        # failure-domain map. Every route target must carry its own explicit,
        # non-empty declaration for the one replay domain named by the
        # contract.
        replay_domain = replay_contract.replay_domain
        if not _valid_replay_identifier(replay_domain):
            return False
        required_targets = {
            plan.primary_target,
            *(evaluation.target for evaluation in plan.candidate_evaluations),
        }
        target_domains = replay_contract.target_replay_domains
        for target in required_targets:
            if target_domains.get(target) != replay_domain:
                return False
        if target_domains.get(context.target) != replay_domain:
            return False
        if not self.idempotency_registry.bind(replay_contract):
            return False
        return True

    @staticmethod
    def _gate_failure(reason: str, retry_after_ms: int | None = None) -> FailureClass:
        if reason == SkipReason.ROUTE_THROTTLED.value:
            return FailureClass(
                reason=FailureReason.RATE_LIMIT,
                scope=FailureScope.MODEL,
                retryable=True,
                status_code=429,
                retry_after_ms=retry_after_ms,
            )
        return FailureClass(
            reason=FailureReason.OVERLOAD,
            scope=FailureScope.MODEL,
            retryable=True,
            status_code=503,
            retry_after_ms=retry_after_ms,
        )

    @staticmethod
    def _minimum_retry_after(
        current: int | None,
        candidate: int | None,
    ) -> int | None:
        if candidate is None:
            return current
        return candidate if current is None else min(current, candidate)

    @staticmethod
    def _deadline_failure() -> FailureClass:
        return FailureClass(
            reason=FailureReason.TIMEOUT,
            scope=FailureScope.NONE,
            retryable=False,
            status_code=504,
        )

    def _exhausted(
        self,
        plan: CandidatePlan,
        attempts: list[dict[str, Any]],
        skipped: list[dict[str, Any]],
        failover_count: int,
        failure: FailureClass,
        *,
        final_model: str | None,
    ) -> RoutingResult:
        return RoutingResult(
            trace_id=plan.trace_id,
            requested_model=plan.requested_model,
            failure=failure,
            status_code=failure.status_code or 503,
            final_model=final_model,
            failover_count=failover_count,
            attempts=tuple(attempts),
            skipped_candidates=tuple(skipped),
            outcome="exhausted",
        )

    def _with_timeout(self, context: AttemptContext, remaining: float | None) -> AttemptContext:
        return AttemptContext(
            trace_id=context.trace_id,
            requested_model=context.requested_model,
            target=context.target,
            request=context.request,
            ordinal=context.ordinal,
            failover_count=context.failover_count,
            deadline_at_monotonic=context.deadline_at_monotonic,
            timeout_seconds=remaining,
            primary=context.primary,
            account_id=context.account_id,
            failure_domain=context.failure_domain,
            provider_kind=context.provider_kind,
        )

    def _now(self) -> float:
        return float(self.hooks.monotonic())

    @staticmethod
    def _remaining_seconds(deadline: float | None, now: float) -> float | None:
        return None if deadline is None else float(deadline) - float(now)

    def _deadline_expired(self, plan: CandidatePlan) -> bool:
        return bool(
            plan.deadline_at_monotonic is not None
            and self._remaining_seconds(plan.deadline_at_monotonic, self._now()) <= 0
        )

    @staticmethod
    def _hash_identifier(value: str | None) -> str | None:
        if value is None:
            return None
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _invoke_release(callback: Callable[..., Any], lease: Any, context: AttemptContext) -> Any:
        try:
            parameters = list(inspect.signature(callback).parameters.values())
        except (TypeError, ValueError):
            return callback(lease, context)
        positional = [
            parameter
            for parameter in parameters
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        return callback(lease) if len(positional) <= 1 else callback(lease, context)


__all__ = [
    "AttemptAccounting",
    "AttemptContext",
    "AttemptLease",
    "AttemptResult",
    "CommitGuard",
    "CommitState",
    "FailoverRouter",
    "GateDecision",
    "IdempotencyRegistry",
    "ReplayContract",
    "RouterHooks",
    "RoutingResult",
    "StreamChunk",
    "StreamingAttempt",
    "StreamingRelay",
]

# The spec names the policy loop an AttemptExecutor; retain that name as a
# compatibility entry point while keeping FailoverRouter the descriptive API.
AttemptExecutor = FailoverRouter
ExplicitPolicyRouter = FailoverRouter
RouteResult = RoutingResult
__all__ += ["AttemptExecutor", "ExplicitPolicyRouter", "RouteResult"]
