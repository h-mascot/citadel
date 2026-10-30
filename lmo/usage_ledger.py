"""Immutable, best-effort per-dispatch accounting. No billing estimates."""
from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import threading
import time
from typing import Any

log = logging.getLogger(__name__)
current_ledger: ContextVar[RequestLedger | None] = ContextVar('usage_ledger', default=None)
MAX_TOKEN = 2**63 - 1


class _Unset:
    """Sentinel distinguishing 'no deferred seal yet' from error=None."""


_UNSET = _Unset()

# Deferred-seal safety net (V07): a deferred seal whose async finalization
# path was unwound past (e.g. an exception skipped response close) would
# otherwise never fire. A single daemon reaper seals expired deferrals so
# every request keeps exactly one row set; the normal path (worker callback
# within milliseconds) never hits the grace period.
_DEFERRED_SEAL_LOCK = threading.Lock()
_DEFERRED_SEALS: dict[int, tuple["RequestLedger", float]] = {}
_DEFERRED_SEAL_GRACE = 0.25
_DEFERRED_REAPER: threading.Thread | None = None


def _register_deferred_seal(ledger: "RequestLedger") -> None:
    global _DEFERRED_REAPER
    with _DEFERRED_SEAL_LOCK:
        _DEFERRED_SEALS[id(ledger)] = (ledger, time.monotonic())
        if _DEFERRED_REAPER is None:
            _DEFERRED_REAPER = threading.Thread(
                target=_reap_deferred_seals_loop, name='ledger-deferred-seal-reaper', daemon=True)
            _DEFERRED_REAPER.start()


def _unregister_deferred_seal(ledger: "RequestLedger") -> None:
    with _DEFERRED_SEAL_LOCK:
        _DEFERRED_SEALS.pop(id(ledger), None)


def _reap_deferred_seals_loop() -> None:
    while True:
        time.sleep(0.05)
        now = time.monotonic()
        expired: list[RequestLedger] = []
        with _DEFERRED_SEAL_LOCK:
            for key, (ledger, registered) in list(_DEFERRED_SEALS.items()):
                if now - registered >= _DEFERRED_SEAL_GRACE:
                    expired.append(ledger)
                    del _DEFERRED_SEALS[key]
        for ledger in expired:
            try:
                ledger.seal_deferred_now()
            except Exception:
                log.warning('deferred_seal_reaper_failed')


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def token_value(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_TOKEN else None


class Usage:
    def __init__(self, provider: str, protocol: str):
        self.provider, self.protocol = provider, protocol
        self.values: dict[str, int | None] = {'input_tokens': None, 'output_tokens': None}
        self.reasons = {key: 'not_reported' for key in self.values}
        self.sources: dict[str, str] = {}
        self.provider_fields: dict[str, Any] = {}
        self.seen = False

    def observe(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        codex_native = False
        if 'codex' in self.protocol:
            params = payload.get('params', {})
            if isinstance(params, dict):
                native = params.get('tokenUsage')
                if isinstance(native, dict) and isinstance(native.get('total'), dict):
                    codex_native = True
                    total = native['total']
                    payload = {'usage': {
                        **({'input_tokens': total['inputTokens']} if 'inputTokens' in total else {}),
                        **({'output_tokens': total['outputTokens']} if 'outputTokens' in total else {}),
                        **({'input_tokens_details': {'cached_tokens': total['cachedInputTokens']}} if 'cachedInputTokens' in total else {}),
                    }}
                elif isinstance(params.get('usage'), dict):
                    payload = {'usage': params['usage']}
        protocol = self.protocol
        source = 'params.tokenUsage.total' if codex_native else 'usage'
        usage = payload.get('usage')
        if 'google-generative-ai' in protocol:
            source, usage = 'usageMetadata', payload.get('usageMetadata')
            mapping = {'input_tokens': 'promptTokenCount', 'output_tokens': 'candidatesTokenCount'}
        elif 'google-interactions' in protocol:
            mapping = {'input_tokens': 'total_input_tokens', 'output_tokens': 'total_output_tokens'}
        elif 'anthropic' in protocol or 'responses' in protocol or 'codex' in protocol:
            mapping = {'input_tokens': 'input_tokens', 'output_tokens': 'output_tokens'}
            if isinstance(payload.get('response'), dict):
                source, usage = 'response.usage', payload['response'].get('usage')
            if isinstance(payload.get('message'), dict):
                source, usage = 'message.usage', payload['message'].get('usage')
        else:
            mapping = {'input_tokens': 'prompt_tokens', 'output_tokens': 'completion_tokens'}
        if usage is None:
            return
        self.seen = True
        if not isinstance(usage, dict):
            for key in self.values:
                self.reasons[key] = 'unrecognized_usage_schema'
            return
        recognized = False
        for field, wire in mapping.items():
            if wire not in usage:
                continue
            recognized = True
            if 'anthropic' in protocol and field == 'output_tokens' and payload.get('type') == 'message_start':
                # Anthropic's opening output count is provisional; the delta
                # carries the authoritative cumulative output usage.
                continue
            value = token_value(usage[wire])
            native_wire = {'input_tokens': 'inputTokens', 'output_tokens': 'outputTokens'}[field] if codex_native else wire
            self.sources[field] = f'{source}.{native_wire}'
            if value is None:
                self.values[field] = None
                self.reasons[field] = 'invalid_reported_value'
            elif self.reasons[field] in {'invalid_reported_value', 'conflicting_reported_values'}:
                continue
            elif not codex_native and self.values[field] is not None and self.values[field] != value:
                self.values[field] = None
                self.reasons[field] = 'conflicting_reported_values'
            else:
                self.values[field], self.reasons[field] = value, None
        if not recognized:
            for key in self.values:
                if self.values[key] is None:
                    self.reasons[key] = 'unrecognized_usage_schema'
        # Only documented scalar cache/counter locations, never provider cache keys.
        for key in ('cache_creation_input_tokens', 'cache_read_input_tokens', 'cachedContentTokenCount', 'thoughtsTokenCount'):
            if key in usage:
                self._provider_value(key, usage[key], f'{source}.{key}', cumulative=codex_native)
        for group in ('prompt_tokens_details', 'input_tokens_details', 'completion_tokens_details', 'output_tokens_details'):
            details = usage.get(group)
            if isinstance(details, dict):
                for key in ('cached_tokens', 'reasoning_tokens', 'audio_tokens'):
                    if key in details:
                        cache_source = 'params.tokenUsage.total.cachedInputTokens' if codex_native and group == 'input_tokens_details' and key == 'cached_tokens' else f'{source}.{group}.{key}'
                        self._provider_value(f'{group}.{key}', details[key], cache_source, cumulative=codex_native)

    def _provider_value(self, key: str, reported: Any, source: str, *, cumulative: bool) -> None:
        value = token_value(reported)
        reason = 'invalid_reported_value' if value is None else None
        previous = self.provider_fields.get(key)
        if previous is not None:
            if previous.get('reason') in {'invalid_reported_value', 'conflicting_reported_values'}:
                return
            if not cumulative and previous['value'] != value:
                value, reason = None, 'conflicting_reported_values'
        self.provider_fields[key] = {'value': value, 'reason': reason, 'source': source, 'mapping_version': 1}

    def snapshot(self, interrupted: bool = False) -> dict[str, Any]:
        reasons = dict(self.reasons)
        if interrupted:
            reasons = {k: 'interrupted_before_usage' if v == 'not_reported' else v for k, v in reasons.items()}
        completeness = 'final' if all(v is not None for v in self.values.values()) else 'partial' if any(v is not None for v in self.values.values()) else 'unknown'
        if interrupted and completeness == 'final':
            completeness = 'partial'
        provenance = {'version': 1, 'fields': {k: {'source': self.sources.get(k), 'reason': reasons[k], 'completeness': completeness} for k in self.values}}
        provider = {self.provider: {'protocol_adapter': self.protocol, 'mapping_version': 1, 'fields': self.provider_fields}}
        return {**self.values, 'usage_completeness': completeness, 'usage_provenance_json': json.dumps(provenance, sort_keys=True), 'provider_usage_json': json.dumps(provider, sort_keys=True)}


class LedgerWriter:
    """One bounded worker; retries retain their original queue ownership.

    Batching: the worker drains up to ``_BATCH`` envelopes per store call so
    the shared state store takes ONE transaction/commit and ONE lock hold per
    batch instead of per record. Durability note: a batch still buffered in
    this queue at hard-crash time is lost (bounded by admission limits), the
    same fail-open contract as before batching; a persisted record is always
    whole (exactly-once via PK conflict rules, never partially applied).
    """

    _BATCH = 64

    def __init__(self, store: Any, *, max_pending: int = 4096, max_bytes: int = 32 * 1024 * 1024):
        self.store, self.max_pending, self.max_bytes = store, max_pending, max_bytes
        if hasattr(store, 'enable_wal'):
            try:
                store.enable_wal()
            except Exception:
                pass
        self._queue: deque[tuple[bytes, int, float]] = deque()
        self._condition = threading.Condition()
        self._bytes = self._pending = 0
        self._oldest: float | None = None
        self._closing = False
        self._close_deadline: float | None = None
        self.dropped = self.write_failures = self.committed = 0
        self._thread = threading.Thread(target=self._run, name='attempt-ledger-writer', daemon=True)
        self._thread.start()

    def submit(self, record: dict[str, Any], request_summary: dict[str, Any] | None = None) -> bool:
        payload = json.dumps([record, request_summary], sort_keys=True).encode()
        # Queue immutable bytes. Charge conservative decoding/row overhead too,
        # including the fixed worker's in-flight envelope during SQLite retry.
        size = len(payload) * 8 + 4096
        with self._condition:
            if self._closing or self._pending >= self.max_pending or self._bytes + size > self.max_bytes:
                self.dropped += 1
                log.warning('attempt_ledger_drop reason=admission_bound pending=%d bytes=%d', self._pending, self._bytes)
                return False
            now = time.monotonic()
            self._queue.append((payload, size, now))
            self._pending += 1
            self._bytes += size
            self._oldest = self._oldest or now
            self._condition.notify()
            return True

    def status(self) -> dict[str, Any]:
        with self._condition:
            return {'pending': self._pending, 'pending_bytes': self._bytes, 'oldest_pending_age': max(0, time.monotonic() - self._oldest) if self._oldest else 0, 'dropped': self.dropped, 'write_failures': self.write_failures, 'committed': self.committed}

    def drain(self, timeout: float = 10) -> bool:
        deadline = time.monotonic() + min(10, timeout)
        with self._condition:
            while self._pending and time.monotonic() < deadline:
                self._condition.wait(max(0, deadline - time.monotonic()))
            return not self._pending

    def close(self, timeout: float = 10) -> None:
        deadline = time.monotonic() + min(10, timeout)
        with self._condition:
            self._closing = True
            self._close_deadline = time.monotonic() + max(0, min(9, timeout - 1))
            self._condition.notify_all()
        self._thread.join(max(0, deadline - time.monotonic()))
        if self._pending:
            log.warning('attempt_ledger_shutdown pending=%d', self._pending)

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue:
                    if self._closing:
                        return
                    self._condition.wait()
                if self._close_deadline is not None and time.monotonic() >= self._close_deadline:
                    self.dropped += len(self._queue)
                    self._queue.clear()
                    self._pending = self._bytes = 0
                    self._oldest = None
                    self._condition.notify_all()
                    return
                batch = []
                while self._queue and len(batch) < self._BATCH:
                    batch.append(self._queue.popleft())
            outcomes = self._persist(batch)
            sizes = [size for _, size, _ in batch]
            with self._condition:
                for size in sizes:
                    self._pending -= 1
                    self._bytes -= size
                self._oldest = self._queue[0][2] if self._queue else None
                self._condition.notify_all()

    def _persist(self, batch: list[tuple[bytes, int, float]]) -> None:
        """Persist one popped batch; only counters/metrics mutate here."""
        decoded: list[tuple[Any, Any, float]] = []
        expired: list[int] = []
        for index, (payload, _size, admitted) in enumerate(batch):
            if time.monotonic() - admitted >= 30:
                expired.append(index)
            else:
                decoded.append((*json.loads(payload), admitted))
        if expired:
            with self._condition:
                self.dropped += len(expired)
            log.warning('attempt_ledger_drop reason=retry_expired count=%d', len(expired))
        if not decoded:
            return
        if len(decoded) == 1:
            record, summary, admitted = decoded[0]
            self._persist_one(record, summary, admitted)
            return
        records = [(record, summary) for record, summary, _admitted in decoded]
        try:
            results = self.store.insert_attempt_usage_batch(records)
        except Exception as exc:
            self.write_failures += 1
            log.warning('attempt_ledger_write_failed reason=%s_fallback_to_single', type(exc).__name__)
            for record, summary, admitted in decoded:
                self._persist_one(record, summary, admitted)
            return
        for (persisted, error), _admitted in zip(results, decoded):
            if persisted:
                self.committed += 1
            else:
                self.write_failures += 1
                self.dropped += 1
                log.warning('attempt_ledger_drop reason=batch_item_rejected error=%s', error)

    def _persist_one(self, record: Any, summary: Any, admitted: float) -> None:
        delay = 0.01
        while True:
            if time.monotonic() - admitted >= 30:
                self.dropped += 1
                log.warning('attempt_ledger_drop reason=retry_expired')
                break
            try:
                if summary is None:
                    self.store.insert_attempt_usage(record)
                else:
                    self.store.insert_attempt_usage(record, request_summary=summary)
                self.committed += 1
                break
            except Exception as exc:
                self.write_failures += 1
                log.warning('attempt_ledger_write_failed reason=%s', type(exc).__name__)
                if time.monotonic() - admitted >= 30 or self._closing:
                    self.dropped += 1
                    break
                time.sleep(delay)
                delay = min(1, delay * 2)


class RequestLedger:
    def __init__(self, writer: LedgerWriter, trace: dict[str, Any]):
        self.writer, self.trace = writer, dict(trace)
        self.attempts: list[Attempt] = []
        self._lock = threading.Lock()
        # Bounded teardown barriers (e.g. stream-lifecycle finalization)
        # run once, before any attempt is sealed by finish_pending.
        self._observation_waiters: list[Any] = []
        # Deferred-completion finalize gate (V07): when observation work is
        # still running on parse workers at teardown, finish_pending defers
        # the seal; the LAST completing observation callback seals and
        # submits the rows on the worker. The handler thread never waits
        # for the parse drain (c1 first-byte budget).
        self._async_observation_refs = 0
        self._deferred_seal_error: Any = _UNSET

    def register_observation_waiter(self, waiter: Any) -> None:
        self._observation_waiters.append(waiter)

    def begin_async_observation(self) -> None:
        with self._lock:
            self._async_observation_refs += 1

    def observation_complete(self) -> None:
        seal_now = False
        error = None
        with self._lock:
            self._async_observation_refs -= 1
            if self._async_observation_refs <= 0 and self._deferred_seal_error is not _UNSET:
                seal_now = True
                error = self._deferred_seal_error
                self._deferred_seal_error = _UNSET
        if seal_now:
            _unregister_deferred_seal(self)
            self._seal_pending_now(error, wait_observations=False)

    def seal_deferred_now(self) -> None:
        """Reaper path: seal an expired deferral with whatever is recorded
        (an async finalization path was unwound past). Idempotent with the
        normal last-callback seal; rows are never lost to a stuck ref."""
        error = None
        with self._lock:
            if self._deferred_seal_error is _UNSET:
                return
            error = self._deferred_seal_error
            self._deferred_seal_error = _UNSET
        _unregister_deferred_seal(self)
        self._seal_pending_now(error, wait_observations=False)

    def begin(self, *, provider: str, route_id: str, protocol_adapter: str, model_requested: str | None = None, model_resolved: str | None = None, upstream_model: str | None = None, account_id_snapshot: str | None = None, principal_id_snapshot: str | None = None, local: bool = False) -> Attempt:
        with self._lock:
            for previous in self.attempts:
                if previous._sealed is None and (previous.applicability == 'not_forwarded' or (previous.upstream_finished and previous.applicability != 'served')):
                    previous.finish(downstream_applicability='not_forwarded')
            attempt = Attempt(self, len(self.attempts) + 1, provider=provider, route_id=route_id, protocol_adapter=protocol_adapter, model_requested=model_requested or self.trace.get('model_requested'), model_resolved=model_resolved, upstream_model=upstream_model, account_id_snapshot=account_id_snapshot, principal_id_snapshot=principal_id_snapshot, local=local)
            self.attempts.append(attempt)
            return attempt

    def mark_served(self) -> None:
        for attempt in reversed(self.attempts):
            if attempt._sealed is None:
                attempt.applicability = 'served'
                return

    def mark_delivery_failed(self) -> None:
        """Conservative attribution when no complete response reached the client."""
        for attempt in reversed(self.attempts):
            if attempt._sealed is None:
                attempt.applicability = 'not_forwarded'
                return

    def downstream_finished(self, outcome: str, reason: str | None = None) -> None:
        for attempt in reversed(self.attempts):
            if attempt._sealed is None and attempt.applicability == 'served':
                attempt.record.update(downstream_stream_outcome=outcome, downstream_termination_reason=reason)
                return

    def attach_stream_evidence(self, evidence: dict[str, Any]) -> bool:
        for attempt in reversed(self.attempts):
            if attempt._sealed is None and attempt.applicability == 'served':
                for field, value in evidence.items():
                    if value is not None and attempt.record.get(field) is None:
                        attempt.record[field] = value
                return True
        return False

    def serving_stream_evidence(self) -> dict[str, Any] | None:
        fields = (
            'upstream_stream_outcome',
            'provider_terminal_kind',
            'upstream_termination_reason',
            'observation_status',
            'observation_reason',
        )
        for attempt in reversed(self.attempts):
            if attempt._sealed is None and attempt.applicability == 'served':
                evidence = {field: attempt.record.get(field) for field in fields}
                if evidence['upstream_stream_outcome'] is not None or evidence['provider_terminal_kind'] is not None:
                    return evidence
        return None

    def serving_attempt_ordinal(self) -> int | None:
        for attempt in reversed(self.attempts):
            if attempt._sealed is None and attempt.applicability == 'served':
                return attempt.ordinal
        return None

    def attach_stream_summary(self, summary: dict[str, Any]) -> bool:
        fields = (
            'upstream_stream_outcome',
            'provider_terminal_kind',
            'upstream_termination_reason',
            'observation_status',
            'observation_reason',
            'downstream_stream_outcome',
            'downstream_termination_reason',
        )
        for attempt in reversed(self.attempts):
            if attempt._sealed is None and attempt.applicability == 'served':
                attempt.request_summary = dict(summary)
                attempt.record.update({field: summary[field] for field in fields if summary.get(field) is not None})
                return True
        return False

    def finish_pending(self, error: str | None = None) -> None:
        with self._lock:
            if self._async_observation_refs > 0:
                # Observation finalization still runs on a parse worker:
                # defer the seal to the last completing callback (V07
                # deferred completion). The handler never blocks on the
                # parse drain; rows still seal exactly once, and the
                # reaper guarantees the seal even if a finalization path
                # was unwound past.
                if self._deferred_seal_error is _UNSET:
                    self._deferred_seal_error = error
                    _register_deferred_seal(self)
                return
        self._seal_pending_now(error)

    def _seal_pending_now(self, error: str | None = None, wait_observations: bool = True) -> None:
        if wait_observations:
            for waiter in self._observation_waiters:
                try:
                    waiter()
                except Exception:
                    pass
        for attempt in self.attempts:
            if attempt.applicability == 'served' and attempt.response_mode == 'stream' and attempt.record['downstream_stream_outcome'] is None:
                attempt.record.update(downstream_stream_outcome='client_closed' if error == 'client_closed' else 'incomplete', downstream_termination_reason=error or 'server_interrupted')
            attempt.finish(error=error, downstream_applicability=attempt.applicability, request_summary=attempt.request_summary, wait_observations=wait_observations)


class Attempt:
    def __init__(self, owner: RequestLedger, ordinal: int, *, local: bool, **snapshot: Any):
        self.owner, self.ordinal = owner, ordinal
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._sealed: dict[str, Any] | None = None
        self.http_status: int | None = None
        self.response_mode = 'no_response'
        self.request_summary: dict[str, Any] | None = None
        # Ordinary JSON delivery has no downstream stream classification.
        # A response helper explicitly marks converted or native SSE served.
        self.applicability = 'not_applicable'
        self.upstream_finished = False
        self.interrupted = False
        self.upstream_ended: tuple[float, str] | None = None
        self.usage = Usage(snapshot['provider'], snapshot['protocol_adapter'])
        # Per-attempt bounded teardown barriers (usage-parser finalization)
        # run once, before this attempt seals — including seals triggered
        # mid-failover by RequestLedger.begin (V07 deferred completion).
        self._observation_waiters: list[Any] = []
        known = bool(snapshot['account_id_snapshot'] or snapshot['principal_id_snapshot'])
        self.record = {**snapshot, 'request_instance_id': owner.trace['request_instance_id'], 'attempt_ordinal': ordinal, 'correlation_id': owner.trace['trace_id'], 'trace_id': owner.trace['trace_id'], 'started_at_utc': utc_now(), 'attribution_status': 'local' if local else 'known' if known else 'unknown', 'attribution_reason': None if local or known else 'no_stable_principal', 'upstream_stream_outcome': None, 'upstream_termination_reason': None, 'downstream_stream_outcome': None, 'downstream_termination_reason': None, 'provider_terminal_kind': None, 'provider_terminal_reason': None, 'observation_status': 'complete', 'observation_reason': None}

    def register_observation_waiter(self, waiter: Any) -> None:
        self._observation_waiters.append(waiter)

    def observe(self, payload: Any) -> None:
        with self._lock:
            if self._sealed is None:
                try:
                    self.usage.observe(payload)
                except Exception:
                    self.record.update(observation_status='error', observation_reason='usage_observer_error')
                    log.warning('attempt_usage_observation_failed reason=observer_error')

    def finish(self, error: str | None = None, downstream_applicability: str = 'not_applicable', request_summary: dict[str, Any] | None = None, wait_observations: bool = True) -> dict[str, Any]:
        # Bounded observation barrier (V07): wait for deferred parser
        # finalization BEFORE sealing so the row carries the observation
        # status. On timeout the row seals with whatever is recorded —
        # the documented degradation, never a first-byte stall. Skipped
        # when the seal itself runs as the last observation callback on
        # a parse worker (ordering already guarantees finalization).
        if wait_observations:
            for waiter in self._observation_waiters:
                try:
                    waiter()
                except Exception:
                    pass
        with self._lock:
            if self._sealed is not None:
                return dict(self._sealed)
            ended, ended_utc = self.upstream_ended if self.upstream_ended is not None and downstream_applicability != 'served' else (time.monotonic(), utc_now())
            record = {**self.record, 'ended_at_utc': ended_utc, 'duration_ms': max(0, (ended - self.started) * 1000), 'http_status': self.http_status, 'response_mode': self.response_mode, 'downstream_applicability': downstream_applicability, **self.usage.snapshot((bool(error) or self.interrupted or self.record['upstream_stream_outcome'] in {'incomplete','upstream_error','client_closed'}) and self.record['provider_terminal_kind'] != 'completed'), 'record_schema_version': 1}
            if self.response_mode == 'stream' and self.http_status is not None and 200 <= self.http_status < 300 and record['upstream_stream_outcome'] is None:
                record.update(upstream_stream_outcome='incomplete', upstream_termination_reason=error or record['observation_reason'] or 'stream_observer_unavailable')
                if record['observation_status'] == 'complete':
                    record.update(observation_status='unsupported', observation_reason='stream_observer_unavailable')
            self._sealed = record
            try:
                self.owner.writer.submit(record, request_summary=request_summary) if request_summary is not None else self.owner.writer.submit(record)
            except Exception:
                log.warning('attempt_ledger_drop reason=admission_error')
            log.info('attempt_finalized usage_completeness=%s attribution_status=%s', record['usage_completeness'], record['attribution_status'])
            return dict(record)

    seal = finish


class ObservedResponse:
    """Observe only reads already performed by the relay; forward exact bytes."""
    def __init__(self, response: Any, attempt: Attempt):
        self.response, self.attempt = response, attempt
        self._parser: Any = None
        self._parse_handle: Any = None
        self._eof = False
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.response, name)

    def __enter__(self) -> ObservedResponse:
        self.response.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        self.attempt.upstream_finished = True
        self.attempt.upstream_ended = (time.monotonic(), utc_now())
        self._finish_parser()
        return self.response.__exit__(exc_type, exc, tb)

    def read(self, *args: Any, **kwargs: Any) -> bytes:
        try:
            data = self.response.read(*args, **kwargs)
        except BaseException:
            self.attempt.interrupted = True
            if self.attempt.response_mode == 'stream' and self.attempt.http_status is not None and 200 <= self.attempt.http_status < 300:
                self.attempt.record.update(upstream_stream_outcome='upstream_error', upstream_termination_reason='reader_error')
            raise
        try:
            if self.attempt.response_mode == 'stream':
                self._feed(data)
            elif data:
                # This is the existing nonstream read result, never retained.
                self.attempt.observe(json.loads(data))
            if not data or not args or args[0] in (None, -1):
                # EOF finalization is deferred to _finish_parser so the
                # parser is only ever touched by one thread at a time.
                self._eof = True
        except Exception:
            self.attempt.record.update(observation_status='error', observation_reason='unrecognized_usage_schema')
        return data

    def _feed(self, data: bytes) -> None:
        if self._parse_handle is None:
            from .usage_sse import UsageSSEParser
            from . import obs_workers
            self._parser = UsageSSEParser(self.attempt.observe)
            # Parse off the handler thread: the per-character machines cost
            # ~2 ms/KiB of SSE and must not delay forwarded bytes (V07).
            self._parse_handle = obs_workers.bind(
                self._parser, 'feed', finish_method='finish', finish_uses_result=False)
        try:
            self._parse_handle.call(data)
        except Exception:
            # Pool unavailable or saturated: parse inline (correct, slower).
            self._parser.feed(data)

    def _sync_parser_status(self) -> None:
        if self._parser.status != 'complete':
            self.attempt.record.update(observation_status=self._parser.status, observation_reason=self._parser.reason)
            for field, value in self.attempt.usage.values.items():
                if value is None:
                    self.attempt.usage.reasons[field] = 'observation_limited' if self._parser.status == 'limited' else 'unrecognized_usage_schema'

    def _finish_parser(self) -> None:
        if getattr(self, '_parser_finalized', False):
            return
        self._parser_finalized = True
        handle = getattr(self, '_parse_handle', None)
        if handle is not None:
            owner = getattr(self.attempt, 'owner', None)
            async_taken = False
            if owner is not None:
                # Take the finalize-gate ref BEFORE enqueueing: a fast
                # worker must never observe a negative ref count.
                owner.begin_async_observation()
            try:
                # Deferred completion (V07): the worker thread drains the
                # queued feeds, runs the finish, and syncs the parser
                # status in a continuation. The handler never blocks; the
                # ledger seals when the LAST async observation completes.
                async_taken = bool(handle.finish_async((), self._parser_finished))
                if async_taken:
                    self.attempt.register_observation_waiter(handle.wait_once)
                    return
                # No task ever reached a worker: this thread is the sole
                # owner of the parser state.
                handle.finish()
                self._sync_parser_status()
            except Exception:
                self.attempt.record.update(observation_status='error', observation_reason='usage_observer_error')
            finally:
                if not async_taken and owner is not None:
                    # Inline/exception paths release the ref here; the
                    # async path releases it in _parser_finished.
                    owner.observation_complete()
            return
        if self._parser is not None:
            try:
                self._parser.finish()
                self._sync_parser_status()
            except Exception:
                self.attempt.record.update(observation_status='error', observation_reason='usage_observer_error')

    def _parser_finished(self, _result: Any) -> None:
        """Continuation for finish_async: runs on the worker thread."""
        owner = getattr(self.attempt, 'owner', None)
        try:
            self._sync_parser_status()
        except Exception:
            try:
                self.attempt.record.update(observation_status='error', observation_reason='usage_observer_error')
            except Exception:
                pass
        finally:
            if owner is not None:
                owner.observation_complete()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._finish_parser()
            self.response.close()
