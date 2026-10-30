from __future__ import annotations

from pathlib import Path
import json
import logging
import sqlite3
import threading
import time
import uuid
from typing import Any

from .catalog import ModelRecord
from .stream_outcome_store import SCHEMA as STREAM_OUTCOME_SCHEMA, StreamOutcomeWriter, insert_summary

ATTEMPT_LEDGER_DDL = """
create table if not exists attempt_usage_ledger (
  request_instance_id text not null,
  attempt_ordinal integer not null check(typeof(attempt_ordinal)='integer' and attempt_ordinal >= 1),
  correlation_id text not null,
  trace_id text,
  provider text not null, route_id text not null, protocol_adapter text not null,
  model_requested text, model_resolved text, upstream_model text,
  account_id_snapshot text, principal_id_snapshot text,
  attribution_status text not null check(attribution_status in ('known','local','unknown')),
  attribution_reason text,
  started_at_utc text not null, ended_at_utc text not null,
  duration_ms real not null check(duration_ms >= 0),
  http_status integer,
  response_mode text not null check(response_mode in ('stream','nonstream','no_response')),
  upstream_stream_outcome text check(upstream_stream_outcome in ('completed','failed','incomplete','truncated','upstream_error','client_closed')),
  upstream_termination_reason text,
  downstream_stream_outcome text check(downstream_stream_outcome in ('completed','client_closed','failed','incomplete')),
  downstream_termination_reason text,
  provider_terminal_kind text check(provider_terminal_kind in ('completed','failed','incomplete')),
  provider_terminal_reason text,
  observation_status text not null check(observation_status in ('complete','limited','unsupported','error')),
  observation_reason text,
  downstream_applicability text not null check(downstream_applicability in ('served','not_forwarded','not_applicable')),
  input_tokens integer check(input_tokens is null or (typeof(input_tokens)='integer' and input_tokens >= 0 and input_tokens <= 9223372036854775807)),
  output_tokens integer check(output_tokens is null or (typeof(output_tokens)='integer' and output_tokens >= 0 and output_tokens <= 9223372036854775807)),
  usage_completeness text not null check(usage_completeness in ('final','partial','unknown')),
  usage_provenance_json text not null, provider_usage_json text not null,
  record_schema_version integer not null,
  recorded_at_utc text not null,
  primary key(request_instance_id, attempt_ordinal),
  check(attribution_status != 'unknown' or attribution_reason is not null),
  check(length(cast(usage_provenance_json as blob)) + length(cast(provider_usage_json as blob)) <= 16384)
);
create index if not exists idx_attempt_usage_correlation on attempt_usage_ledger(correlation_id);
"""

# Core state schema. The attempt-ledger DDL remains part of the state-file
# migration (additive schema, V08 rollback compatibility) even though wave-1
# observability WRITES route to an isolated file when isolation is enabled:
# the tables exist in both files, rows land only in the observability file.
CORE_SCHEMA = """
create table if not exists model_snapshots (
  model_id text primary key,
  provider text not null,
  endpoint text not null,
  route_model text not null,
  payload text not null,
  checked_at real not null
);
create index if not exists idx_model_snapshots_route_model on model_snapshots(route_model);
create table if not exists events (
  id integer primary key autoincrement,
  ts real not null,
  kind text not null,
  payload text not null
);
create table if not exists benchmark_leases (
  lease_id text primary key,
  holder text not null,
  model_id text,
  acquired_at real not null,
  expires_at real not null,
  released_at real
);
create table if not exists receipts (
  receipt_id text primary key,
  ts real not null,
  kind text not null,
  payload text not null
);
create table if not exists traces (
  trace_id text primary key,
  ts real not null,
  caller text,
  path text not null,
  model_requested text,
  model_resolved text,
  upstream_model text,
  status integer,
  latency_ms integer,
  ok integer not null,
  error_type text,
  prompt_hash text,
  response_hash text,
  input_tokens integer,
  output_tokens integer,
  payload text not null
);
create index if not exists idx_traces_ts on traces(ts desc);
create index if not exists idx_traces_model_requested on traces(model_requested);
create table if not exists route_health (
  route_id text primary key,
  ts real not null,
  ok integer not null,
  latency_ms integer,
  payload text not null
);
create table if not exists active_model_requests (
  request_id text primary key,
  ts real not null,
  model_id text not null,
  caller text,
  payload text not null
);
create index if not exists idx_active_model_requests_model on active_model_requests(model_id);
create index if not exists idx_active_model_requests_ts on active_model_requests(ts);
"""

SCHEMA = ATTEMPT_LEDGER_DDL + CORE_SCHEMA
# Observability file schema: both wave-1 tables, one transaction domain.
OBSERVABILITY_SCHEMA = ATTEMPT_LEDGER_DDL + STREAM_OUTCOME_SCHEMA

RUNTIME_FIELDS = {
    "active_requests",
    "request_count",
    "last_used_at",
    "last_request_started_at",
    "last_unload_reason",
    "last_load_result",
    "last_unload_result",
    "unload_failure_count",
    "unload_retry_at",
    "last_probe",
    "last_error_at",
    "recent_429_ts",
    "throttled_until",
}

DEFAULT_ACTIVE_REQUEST_TTL_SECONDS = 900.0


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.executescript(SCHEMA + STREAM_OUTCOME_SCHEMA)
        self._stream_outcome_writer = None
        self.conn.commit()
        # Wave-1 observability isolation (V07): when enabled, observability
        # reads/writes route to a dedicated SQLite file so background
        # observability commits never contend with handler-thread state
        # writes on this database's single write lock. None until
        # enable_isolated_observability() activates it.
        self.obs_conn: sqlite3.Connection | None = None
        self._obs_lock = threading.RLock()
        self.observability_path: Path | None = None

    def enable_isolated_observability(self, path: str | Path) -> bool:
        """Route wave-1 observability storage to a dedicated SQLite file.

        Creates the file, applies the observability schema, and switches
        every observability read/write to it. The state file keeps the
        additive tables (migration/rollback compatibility) but receives no
        observability rows while isolation is active. WAL + synchronous
        NORMAL on the observability connection: SPEC D5 requires idempotent
        insertion with fail-open persistence, not crash-safe completeness,
        so observability commits skip per-record fsync. Never raises.
        """
        try:
            target = Path(path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(target, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            mode = str(conn.execute("pragma journal_mode=WAL").fetchone()[0]).lower()
            if mode != "wal":
                conn.close()
                logging.getLogger(__name__).error(
                    "observability_isolation_wal_failed expected=wal actual=%s", mode)
                return False
            conn.execute("pragma synchronous=NORMAL")
            conn.execute("pragma busy_timeout=250")
            conn.executescript(OBSERVABILITY_SCHEMA)
            conn.commit()
            with self._obs_lock:
                previous = self.obs_conn
                self.observability_path = target
                self.obs_conn = conn
            if previous is not None:
                previous.close()
            return True
        except Exception as exc:
            logging.getLogger(__name__).error(
                "observability_isolation_enable_failed reason=%s", type(exc).__name__)
            return False

    def _obs_pair(self) -> tuple[sqlite3.Connection, threading.RLock]:
        """Connection+lock owning observability rows (isolated file when enabled)."""
        if self.obs_conn is not None:
            return self.obs_conn, self._obs_lock
        return self.conn, self._lock

    def start_stream_outcome_writer(self) -> StreamOutcomeWriter:
        with self._lock:
            if self._stream_outcome_writer is None:
                self._stream_outcome_writer = StreamOutcomeWriter(
                    self.observability_path or self.path)
            return self._stream_outcome_writer

    def admit_stream_outcome(self, summary: dict[str, Any]) -> bool:
        return self.start_stream_outcome_writer().admit(summary)

    def drain_stream_outcomes(self, timeout: float = 10.0) -> bool:
        writer = self._stream_outcome_writer
        return writer is None or writer.drain(timeout)

    def insert_stream_outcome(self, summary: dict[str, Any], attempt_insert=None) -> str:
        """Atomic serving-attempt/summary hook for the attempt-ledger lane."""
        conn, lock = self._obs_pair()
        with lock, conn:
            return insert_summary(conn, summary, attempt_insert)

    def _insert_request_stream_outcome_locked(self, summary: dict[str, Any]) -> None:
        """G4 integration hook: persist the G3 summary inside the caller's
        already-open attempt-ledger transaction. Never commits independently."""
        insert_summary(self._obs_pair()[0], summary)

    def request_stream_outcomes(self, correlation_id: str | None = None) -> list[dict[str, Any]]:
        conn, lock = self._obs_pair()
        with lock:
            sql = "SELECT * FROM request_stream_outcomes"
            params = ()
            if correlation_id is not None:
                sql += " WHERE correlation_id=?"
                params = (correlation_id,)
            sql += " ORDER BY request_instance_id, attempt_ordinal"
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def _persist_attempt_locked(self, conn: sqlite3.Connection, values: dict[str, Any], request_summary: dict[str, Any] | None) -> bool:
        """Validate and insert one attempt (+optional summary) inside the
        caller's open transaction. Caller must hold the observability lock.
        Raises ValueError for invalid/consistent-conflict records; performs
        no commit.
        """
        if type(values.get('attempt_ordinal')) is not int:
            raise ValueError('invalid_attempt_ordinal')
        for field in ('input_tokens', 'output_tokens'):
            if values.get(field) is not None and type(values[field]) is not int:
                raise ValueError('invalid_attempt_token_value')
        allowed = {row['name'] for row in conn.execute('pragma table_info(attempt_usage_ledger)')}
        if set(values) != allowed:
            raise ValueError('invalid_attempt_columns')
        cursor = conn.execute(
            'insert into attempt_usage_ledger (' + ','.join(values) + ') values (' + ','.join('?' for _ in values) + ') on conflict (request_instance_id,attempt_ordinal) do nothing',
            [values[column] for column in values],
        )
        if not cursor.rowcount:
            existing = conn.execute('select * from attempt_usage_ledger where request_instance_id=? and attempt_ordinal=?', (values['request_instance_id'], values['attempt_ordinal'])).fetchone()
            if any(existing[key] != value for key, value in values.items() if key != 'recorded_at_utc'):
                logging.getLogger(__name__).error('attempt_ledger_consistency_conflict')
                raise ValueError('attempt_ledger_consistency_conflict')
        if request_summary is not None:
            callback = getattr(self, '_insert_request_stream_outcome_locked', None)
            if callback is None:
                raise ValueError('request_summary_writer_unavailable')
            callback(request_summary)
        return bool(cursor.rowcount)

    def _attempt_busy_window(self, conn: sqlite3.Connection, timeout: float) -> int | None:
        """Snapshot current busy_timeout; widen it for one insert window."""
        busy_timeout = conn.execute('pragma busy_timeout').fetchone()[0]
        conn.execute(f'pragma busy_timeout={int(timeout)}')
        return int(busy_timeout)

    def insert_attempt_usage(self, record: dict[str, Any], *, request_summary: dict[str, Any] | None = None) -> bool:
        """Insert an immutable attempt, optionally with a G3 summary transaction.

        Summary schema is owned by G3. Its validated insert callback runs under
        this transaction and must never commit independently.
        """
        from .usage_ledger import utc_now
        values = dict(record)
        values.pop('recorded_at_utc', None)
        values['recorded_at_utc'] = utc_now()
        conn, lock = self._obs_pair()
        if not lock.acquire(timeout=0.1):
            raise sqlite3.OperationalError('attempt_ledger_store_busy')
        try:
            busy_timeout = self._attempt_busy_window(conn, 100)
            try:
                with conn:
                    return self._persist_attempt_locked(conn, values, request_summary)
            finally:
                conn.execute(f'pragma busy_timeout={busy_timeout}')
        finally:
            lock.release()

    def insert_attempt_usage_batch(self, items: list[tuple[dict[str, Any], dict[str, Any] | None]]) -> list[tuple[bool, str | None]]:
        """Persist many attempts (+optional summaries) in ONE transaction and
        ONE lock acquisition, so the observability writer amortizes its commit
        and lock hold over the whole batch instead of per record.

        Returns one ``(persisted, error)`` per input item, in order. ValueError
        items are reported as failures without aborting the rest of the batch
        and without partial writes for the failing item itself. Exactly-once
        semantics are unchanged (same conflict rules as the single-item path).
        """
        from .usage_ledger import utc_now
        prepared: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        for record, summary in items:
            values = dict(record)
            values.pop('recorded_at_utc', None)
            values['recorded_at_utc'] = utc_now()
            prepared.append((values, summary))
        results: list[tuple[bool, str | None]] = []
        conn, lock = self._obs_pair()
        if not lock.acquire(timeout=5.0):
            raise sqlite3.OperationalError('attempt_ledger_store_busy')
        try:
            busy_timeout = self._attempt_busy_window(conn, 100)
            try:
                with conn:
                    for values, summary in prepared:
                        try:
                            results.append((self._persist_attempt_locked(conn, values, summary), None))
                        except ValueError as exc:
                            results.append((False, str(exc) or type(exc).__name__))
                return results
            finally:
                conn.execute(f'pragma busy_timeout={busy_timeout}')
        finally:
            lock.release()

    def enable_wal(self) -> bool:
        """Best-effort WAL journal for the observability storage file (the
        isolated observability database when enabled, otherwise the state
        database). WAL removes the exclusive database lock from commits, so
        background observability commits stop blocking other writers on the
        same file. Persistent file property; old executables open WAL
        databases transparently (V08). Called only from flag-on
        observability wiring. Never raises.

        Failure mode guarded here: switching journal mode is rejected from
        inside an open transaction, and the connection may hold an implicit
        one from startup writes — flush it first, then switch, then VERIFY
        (a silent no-op here is exactly the V07 regression we must avoid)."""
        conn, lock = self._obs_pair()
        try:
            with lock:
                if conn.in_transaction:
                    conn.commit()
                mode = str(conn.execute('pragma journal_mode').fetchone()[0]).lower()
                if mode != 'wal':
                    conn.execute('pragma journal_mode=WAL').fetchone()
                final = str(conn.execute('pragma journal_mode').fetchone()[0]).lower()
                if final != 'wal':
                    logging.getLogger(__name__).error('attempt_ledger_wal_enable_failed expected=wal actual=%s', final)
                    return False
                return True
        except Exception as exc:
            logging.getLogger(__name__).error('attempt_ledger_wal_enable_failed reason=%s', type(exc).__name__)
            return False

    def attempts_by_correlation_id(self, correlation_id: str) -> list[dict[str, Any]]:
        conn, lock = self._obs_pair()
        with lock:
            return [dict(row) for row in conn.execute(
                'select * from attempt_usage_ledger where correlation_id=? order by request_instance_id,attempt_ordinal',
                (correlation_id,),
            )]

    def close(self) -> None:
        if self._stream_outcome_writer is not None:
            self._stream_outcome_writer.close()
        with self._lock:
            self.conn.close()
        with self._obs_lock:
            if self.obs_conn is not None:
                self.obs_conn.close()
                self.obs_conn = None

    def record_event(self, kind: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._insert_event(kind, payload)
            self.conn.commit()

    def _insert_event(self, kind: str, payload: dict[str, Any]) -> None:
        """Insert an event inside the caller's transaction."""
        self.conn.execute(
            "insert into events (ts, kind, payload) values (?, ?, ?)",
            (time.time(), kind, json.dumps(payload, sort_keys=True)),
        )

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select id, ts, kind, payload from events order by id desc limit ?", (limit,)).fetchall()
            return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "payload": json.loads(r["payload"])} for r in rows]

    def save_receipt(self, kind: str, payload: dict[str, Any]) -> str:
        with self._lock:
            receipt_id = payload.get("receipt_id") or str(uuid.uuid4())
            payload = {**payload, "receipt_id": receipt_id}
            self.conn.execute(
                "insert or replace into receipts (receipt_id, ts, kind, payload) values (?, ?, ?, ?)",
                (receipt_id, time.time(), kind, json.dumps(payload, sort_keys=True)),
            )
            self.conn.commit()
            self.record_event("receipt_saved", {"kind": kind, "receipt_id": receipt_id})
            return receipt_id

    def save_trace(self, trace: dict[str, Any], retention_limit: int = 10_000) -> str:
        with self._lock:
            trace_id = str(trace["trace_id"])
            payload = dict(trace)
            ts = float(payload.get("ts") or time.time())
            usage_obj = payload.get("usage")
            usage = usage_obj if isinstance(usage_obj, dict) else {}
            self.conn.execute(
                """insert or replace into traces
                (trace_id, ts, caller, path, model_requested, model_resolved, upstream_model, status, latency_ms, ok, error_type, prompt_hash, response_hash, input_tokens, output_tokens, payload)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trace_id,
                    ts,
                    payload.get("caller"),
                    payload.get("path") or "",
                    payload.get("model_requested"),
                    payload.get("model_resolved"),
                    payload.get("upstream_model"),
                    payload.get("status"),
                    payload.get("latency_ms"),
                    1 if payload.get("ok") else 0,
                    payload.get("error_type"),
                    payload.get("prompt_hash"),
                    payload.get("response_hash"),
                    usage.get("input_tokens") or usage.get("prompt_tokens"),
                    usage.get("output_tokens") or usage.get("completion_tokens"),
                    json.dumps(payload, sort_keys=True),
                ),
            )
            # Fable 5 L2 (2026-06-12): retention prune moved out of the
            # request hot path into a background thread (see
            # `LMOHTTPServer._retention_loop`). The hot path now only
            # inserts; the prune runs every 60s.
            self.conn.commit()
            return trace_id

    def prune_traces(self, retention_limit: int = 10_000) -> int:
        """Delete traces beyond the retention limit. Returns rowcount.

        Called from a background thread. Cheap: uses
        `ts < (SELECT ts FROM traces ORDER BY ts DESC LIMIT 1 OFFSET ?)`
        so the subquery materializes only the boundary row.
        """
        if retention_limit <= 0:
            return 0
        with self._lock:
            # Keep the N newest; delete everything older than the
            # Nth-newest. With N=10 and 15 traces, OFFSET 9 LIMIT 1
            # returns the 10th-newest row, and `ts <` keeps it and
            # the 9 newer, deleting the 5 older.
            cursor = self.conn.execute(
                "delete from traces where ts < ("
                "  select ts from traces order by ts desc limit 1 offset ?"
                ")",
                (retention_limit - 1,),
            )
            self.conn.commit()
            return cursor.rowcount

    def recent_traces(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select payload from traces order by ts desc limit ?", (limit,)).fetchall()
            return [json.loads(row["payload"]) for row in rows]

    # Stable read-only alias used by compatibility smoke callers.
    load_traces = recent_traces

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        """Fetch a single trace by id. Returns None if not found.

        Fable 5 O1 (2026-06-12): operators previously had to grep the
        SQLite file when they had a `X-Citadel-Trace-Id` from a failed
        client request.
        """
        with self._lock:
            row = self.conn.execute(
                "select payload from traces where trace_id = ? order by ts desc limit 1",
                (trace_id,),
            ).fetchone()
            return json.loads(row["payload"]) if row else None

    def related_traces(
        self,
        model_requested: str,
        *,
        around_ts: float,
        window_seconds: float = 60.0,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Traces for the same model within ±window_seconds of `around_ts`.

        Used by the `/admin/traces/<id>` endpoint to surface context:
        "this trace failed; here are the previous N attempts for the
        same model around the same time".
        """
        with self._lock:
            lo = around_ts - window_seconds
            hi = around_ts + window_seconds
            rows = self.conn.execute(
                "select payload from traces "
                "where json_extract(payload, '$.model_requested') = ? "
                "and ts between ? and ? "
                "order by ts desc limit ?",
                (model_requested, lo, hi, limit + 1),
            ).fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def active_requests(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "select payload from active_model_requests order by ts asc limit ?",
                (limit,),
            ).fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def usage_summary(self, *, recent_seconds: float = 300.0, limit: int = 100) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            active_rows = self.conn.execute(
                "select payload from active_model_requests order by ts asc limit ?",
                (limit,),
            ).fetchall()
            active = [json.loads(row["payload"]) for row in active_rows]
            recent_rows = self.conn.execute(
                "select payload from traces where ts >= ? order by ts desc limit ?",
                (now - float(recent_seconds), limit),
            ).fetchall()
            recent = [json.loads(row["payload"]) for row in recent_rows]

        active_by_model: dict[str, int] = {}
        active_by_caller: dict[str, int] = {}
        active_by_model_caller: dict[str, int] = {}
        for item in active:
            model = str(item.get("model_resolved") or item.get("model_requested") or item.get("model_id") or "unknown")
            caller = str(item.get("caller") or "unknown")
            active_by_model[model] = active_by_model.get(model, 0) + 1
            active_by_caller[caller] = active_by_caller.get(caller, 0) + 1
            key = f"{model}::{caller}"
            active_by_model_caller[key] = active_by_model_caller.get(key, 0) + 1

        recent_by_caller: dict[str, dict[str, int]] = {}
        recent_by_model: dict[str, dict[str, int]] = {}
        for item in recent:
            caller = str(item.get("caller") or "unknown")
            model = str(item.get("model_resolved") or item.get("model_requested") or "unknown")
            status = str(item.get("status") or "unknown")
            caller_bucket = recent_by_caller.setdefault(caller, {"total": 0})
            caller_bucket["total"] += 1
            caller_bucket[status] = caller_bucket.get(status, 0) + 1
            model_bucket = recent_by_model.setdefault(model, {"total": 0})
            model_bucket["total"] += 1
            model_bucket[status] = model_bucket.get(status, 0) + 1

        return {
            "ok": True,
            "window_seconds": float(recent_seconds),
            "active_count": len(active),
            "active": active,
            "active_by_model": active_by_model,
            "active_by_caller": active_by_caller,
            "active_by_model_caller": active_by_model_caller,
            "recent_count": len(recent),
            "recent_by_caller": recent_by_caller,
            "recent_by_model": recent_by_model,
            "recent": recent,
        }

    def save_route_health(self, route_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            data = {**payload, "route_id": route_id}
            self.conn.execute(
                "insert or replace into route_health (route_id, ts, ok, latency_ms, payload) values (?, ?, ?, ?, ?)",
                (route_id, float(data.get("ts") or time.time()), 1 if data.get("ok") else 0, data.get("latency_ms"), json.dumps(data, sort_keys=True)),
            )
            self.conn.commit()

    def route_health(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select payload from route_health order by ts desc").fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def _existing_payload(self, model_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("select payload from model_snapshots where model_id=?", (model_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def upsert_live_model(self, record: dict[str, Any]) -> dict[str, Any]:
        """Refresh one discovery record without deleting other models or leases."""
        with self._lock, self.conn:
            payload = dict(record)
            existing = self._existing_payload(payload["id"]) or {}
            for key in RUNTIME_FIELDS:
                if key in existing:
                    payload[key] = existing[key]
            payload.setdefault("active_requests", 0)
            payload.setdefault("request_count", 0)
            self.conn.execute(
                """insert into model_snapshots (model_id, provider, endpoint, route_model, payload, checked_at)
                values (?, ?, ?, ?, ?, ?)
                on conflict(model_id) do update set provider=excluded.provider, endpoint=excluded.endpoint,
                route_model=excluded.route_model, payload=excluded.payload, checked_at=excluded.checked_at""",
                (payload["id"], payload["provider"], payload["endpoint"], payload["route_model"],
                 json.dumps(payload, sort_keys=True), payload["checked_at"]),
            )
            return payload

    def save_catalog(self, records: list[ModelRecord]) -> None:
        now = time.time()
        model_ids = {r.id for r in records}
        with self._lock, self.conn:
            if model_ids:
                placeholders = ",".join("?" for _ in model_ids)
                self.conn.execute(f"delete from model_snapshots where model_id not in ({placeholders})", tuple(model_ids))
            else:
                self.conn.execute("delete from model_snapshots")
            for r in records:
                payload = r.to_dict()
                existing = self._existing_payload(r.id)
                if existing:
                    for key in RUNTIME_FIELDS:
                        if key in existing and key not in payload:
                            payload[key] = existing[key]
                    payload["active_requests"] = int(existing.get("active_requests", 0) or 0)
                    payload["request_count"] = int(existing.get("request_count", 0) or 0)
                    payload["last_used_at"] = existing.get("last_used_at") or (now if payload.get("loaded") else None)
                else:
                    payload["active_requests"] = 0
                    payload["request_count"] = 0
                    payload["last_used_at"] = now if payload.get("loaded") else None
                self.conn.execute(
                    """insert into model_snapshots (model_id, provider, endpoint, route_model, payload, checked_at)
                    values (?, ?, ?, ?, ?, ?)
                    on conflict(model_id) do update set provider=excluded.provider, endpoint=excluded.endpoint,
                    route_model=excluded.route_model, payload=excluded.payload, checked_at=excluded.checked_at""",
                    (r.id, r.provider, r.endpoint, r.route_model, json.dumps(payload, sort_keys=True), r.checked_at),
                )
        self.record_event("catalog_saved", {"count": len(records)})

    def load_catalog(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select payload from model_snapshots order by model_id").fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def get_model(self, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._existing_payload(model_id)

    def find_model(self, model_id_or_route_model: str) -> dict[str, Any] | None:
        """Resolve one catalog record without decoding the whole catalog."""
        with self._lock:
            row = self.conn.execute(
                "select payload from model_snapshots "
                "where model_id=? or route_model=? order by model_id limit 1",
                (model_id_or_route_model, model_id_or_route_model),
            ).fetchone()
            return json.loads(row["payload"]) if row else None

    def _reconcile_active_count_locked(
        self,
        model_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Reconcile one model's counter without expiring live leases.

        Admission already holds ``self._lock``. Keep the counter correction
        and admission writes in the same StateStore transaction so this
        connection does not deliberately split its own view of the lease
        table and snapshot. This does not claim a cross-connection snapshot
        guarantee; age-based cleanup remains the responsibility of the
        explicit recovery sweep in :meth:`reconcile_active_requests`.
        """
        row = self.conn.execute(
            "select count(*) as count from active_model_requests where model_id=?",
            (model_id,),
        ).fetchone()
        actual = int(row["count"] if row else 0)
        previous = int(payload.get("active_requests", 0) or 0)
        if previous == actual:
            return payload

        now = time.time()
        payload = dict(payload)
        payload["active_requests"] = actual
        if actual == 0 and payload.get("state") == "busy":
            payload["state"] = "idle"
        self.conn.execute(
            "update model_snapshots set payload=?, checked_at=? where model_id=?",
            (json.dumps(payload, sort_keys=True), now, model_id),
        )
        return payload

    def reconcile_active_requests(
        self,
        model_id: str | None = None,
        *,
        max_age_seconds: float = DEFAULT_ACTIVE_REQUEST_TTL_SECONDS,
        clear_all: bool = False,
    ) -> dict[str, Any]:
        """Make snapshot active counters match live active request leases."""
        with self._lock:
            now = time.time()
            deleted_expired = 0
            deleted_active = 0
            params: list[Any] = []
            where = ""
            if model_id is not None:
                where = " where model_id=?"
                params.append(model_id)

            if clear_all:
                if model_id is None:
                    cur = self.conn.execute("delete from active_model_requests")
                else:
                    cur = self.conn.execute("delete from active_model_requests where model_id=?", (model_id,))
                deleted_active = cur.rowcount
            elif max_age_seconds > 0:
                cutoff = now - float(max_age_seconds)
                if model_id is None:
                    stale_rows = self.conn.execute(
                        "select request_id, ts, payload from active_model_requests where ts < ?",
                        (cutoff,),
                    ).fetchall()
                else:
                    stale_rows = self.conn.execute(
                        "select request_id, ts, payload from active_model_requests where model_id=? and ts < ?",
                        (model_id, cutoff),
                    ).fetchall()
                for stale_row in stale_rows:
                    try:
                        stale_payload = json.loads(stale_row["payload"])
                    except Exception:
                        stale_payload = {}
                    started_at = float(stale_payload.get("started_at") or stale_row["ts"] or 0)
                    if started_at >= cutoff:
                        continue
                    self.conn.execute("delete from active_model_requests where request_id=?", (stale_row["request_id"],))
                    deleted_expired += 1

            counts = {
                str(row["model_id"]): int(row["count"])
                for row in self.conn.execute(
                    f"select model_id, count(*) as count from active_model_requests{where} group by model_id",
                    tuple(params),
                ).fetchall()
            }
            if model_id is None:
                rows = self.conn.execute("select model_id, payload from model_snapshots").fetchall()
            else:
                rows = self.conn.execute("select model_id, payload from model_snapshots where model_id=?", (model_id,)).fetchall()

            changed: list[dict[str, Any]] = []
            for row in rows:
                mid = str(row["model_id"])
                payload = json.loads(row["payload"])
                actual = int(counts.get(mid, 0))
                previous = int(payload.get("active_requests", 0) or 0)
                if previous == actual:
                    continue
                payload["active_requests"] = actual
                if actual == 0 and payload.get("state") == "busy":
                    payload["state"] = "idle"
                self.conn.execute(
                    "update model_snapshots set payload=?, checked_at=? where model_id=?",
                    (json.dumps(payload, sort_keys=True), now, mid),
                )
                changed.append({"model_id": mid, "previous": previous, "actual": actual})
            self.conn.commit()
            return {"ok": True, "deleted_expired": deleted_expired, "deleted_active": deleted_active, "changed": changed}

    def update_model_payload(self, model_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return None
            payload.update(fields)
            payload["checked_at"] = time.time()
            self.conn.execute(
                "update model_snapshots set payload=?, checked_at=? where model_id=?",
                (json.dumps(payload, sort_keys=True), payload["checked_at"], model_id),
            )
            self.conn.commit()
            self.record_event("model_state_updated", {"model_id": model_id, "fields": sorted(fields)})
            return payload

    def update_models_payload(self, model_ids: list[str], **fields: Any) -> list[dict[str, Any]]:
        """Atomically apply identical runtime state to every model in an unload scope."""
        updated: list[dict[str, Any]] = []
        now = time.time()
        with self._lock, self.conn:
            for model_id in model_ids:
                payload = self._existing_payload(model_id)
                if not payload:
                    continue
                payload.update(fields)
                payload["checked_at"] = now
                self.conn.execute(
                    "update model_snapshots set payload=?, checked_at=? where model_id=?",
                    (json.dumps(payload, sort_keys=True), now, model_id),
                )
                self.conn.execute(
                    "insert into events (ts, kind, payload) values (?, ?, ?)",
                    (now, "model_state_updated", json.dumps({"model_id": model_id, "fields": sorted(fields)}, sort_keys=True)),
                )
                updated.append(payload)
        return updated

    def try_begin_request(
        self,
        model_id: str,
        max_concurrent_requests: int,
        request: dict[str, Any] | None = None,
        fairness: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self.conn:
            payload = self._existing_payload(model_id)
            if not payload:
                return {"ok": False, "reason": "model_not_found"}
            if payload.get("live_capacity") is not None:
                max_concurrent_requests = min(max_concurrent_requests, max(1, int(payload["live_capacity"])))
            # Admission must not expire long-running live leases just because
            # they crossed the recovery TTL. Reconcile counters from the
            # lease table, but leave age-based cleanup to explicit recovery
            # sweeps so hot-gate concurrency remains fail-closed.
            payload = self._reconcile_active_count_locked(model_id, payload)
            request_payload = dict(request or {})
            fairness_enabled = bool(fairness and fairness.get("enabled", True))
            active_rows = self._active_requests_for_model(model_id) if fairness_enabled else []
            active_before = int(payload.get("active_requests", 0) or 0)
            fairness_block = self._fairness_block(
                active_rows,
                request_payload,
                max_concurrent_requests=max_concurrent_requests,
                fairness=fairness or {},
            )
            if fairness_block:
                return {
                    "ok": False,
                    "reason": fairness_block["reason"],
                    "active_requests": active_before,
                    "max_concurrent_requests": max_concurrent_requests,
                    "payload": payload,
                    "active_callers": self._active_callers_for_model(model_id),
                    **fairness_block,
                }
            if active_before >= max_concurrent_requests:
                return {
                    "ok": False,
                    "reason": "model_busy",
                    "active_requests": active_before,
                    "max_concurrent_requests": max_concurrent_requests,
                    "payload": payload,
                    "active_callers": self._active_callers_for_model(model_id),
                }
            now = time.time()
            active = active_before + 1
            count = int(payload.get("request_count", 0) or 0) + 1
            payload.update({"active_requests": active, "request_count": count, "last_request_started_at": now, "state": "busy"})
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            request_id = str(request_payload.get("request_instance_id") or request_payload.get("trace_id") or request_payload.get("request_id") or uuid.uuid4())
            request_payload.update({"request_id": request_id, "model_id": model_id, "started_at": now})
            self.conn.execute(
                "insert or replace into active_model_requests (request_id, ts, model_id, caller, payload) values (?, ?, ?, ?, ?)",
                (
                    request_id,
                    now,
                    model_id,
                    request_payload.get("caller"),
                    json.dumps(request_payload, sort_keys=True),
                ),
            )
            self._insert_event("request_started", {"model_id": model_id, "active_requests": active, "caller": (request or {}).get("caller")})
            return {"ok": True, "payload": payload}

    def _active_requests_for_model(self, model_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "select payload from active_model_requests where model_id=? order by ts asc",
            (model_id,),
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def _fairness_block(
        self,
        active_rows: list[dict[str, Any]],
        request_payload: dict[str, Any],
        *,
        max_concurrent_requests: int,
        fairness: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not fairness or not fairness.get("enabled", True):
            return None

        classes = fairness.get("classes") if isinstance(fairness.get("classes"), dict) else {}
        traffic_class = str(request_payload.get("traffic_class") or "interactive")
        caller_group = self._caller_group(request_payload)
        class_policy = classes.get(traffic_class) if isinstance(classes.get(traffic_class), dict) else {}

        active_class = 0
        active_group = 0
        active_by_group: dict[str, int] = {}
        interactive_by_group: dict[str, int] = {}
        for row in active_rows:
            row_class = str(row.get("traffic_class") or "interactive")
            row_group = self._caller_group(row)
            if row_class == "interactive":
                interactive_by_group[row_group] = interactive_by_group.get(row_group, 0) + 1
            if row_class == traffic_class:
                active_class += 1
                if row_group == caller_group:
                    active_group += 1
                active_by_group[row_group] = active_by_group.get(row_group, 0) + 1

        class_max = self._optional_int(class_policy.get("max_concurrent"))
        if class_max is not None and active_class >= class_max:
            return {
                "reason": f"{traffic_class}_busy",
                "traffic_class": traffic_class,
                "caller_group": caller_group,
                "active_class": active_class,
                "class_max_concurrent": class_max,
            }

        burst = self._optional_int(class_policy.get("burst_per_caller"))
        if burst is not None and active_group >= burst:
            return {
                "reason": "caller_busy",
                "traffic_class": traffic_class,
                "caller_group": caller_group,
                "active_caller_group": active_group,
                "burst_per_caller": burst,
            }

        interactive_policy = classes.get("interactive") if isinstance(classes.get("interactive"), dict) else {}
        reserved = self._optional_int(interactive_policy.get("reserved_per_caller")) or 0
        known_callers = [str(item) for item in (fairness.get("known_callers") or []) if str(item)]
        reserved_gap = 0
        if reserved > 0 and known_callers:
            for group in known_callers:
                active_interactive = int(interactive_by_group.get(group, 0))
                if traffic_class == "interactive" and group == caller_group:
                    active_interactive += 1
                reserved_gap += max(0, reserved - active_interactive)
            if len(active_rows) + 1 + reserved_gap > max_concurrent_requests:
                return {
                    "reason": "reserved_capacity",
                    "traffic_class": traffic_class,
                    "caller_group": caller_group,
                    "reserved_per_caller": reserved,
                    "reserved_gap": reserved_gap,
                    "known_callers": known_callers,
                }

        return None

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _caller_group(payload: dict[str, Any]) -> str:
        agent = payload.get("agent")
        if agent:
            return str(agent)
        group = payload.get("caller_group")
        if group:
            return str(group)
        caller = str(payload.get("caller") or "unknown")
        return caller.split("/", 1)[0] if "/" in caller else caller

    def _active_callers_for_model(self, model_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "select caller, count(*) as count from active_model_requests where model_id=? group by caller",
            (model_id,),
        ).fetchall()
        return {str(row["caller"] or "unknown"): int(row["count"]) for row in rows}

    def record_429(
        self,
        model_id: str,
        *,
        window_seconds: float = 5.0,
        threshold: int = 3,
        cooldown_seconds: float = 5.0,
        max_cooldown_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Append a 429 timestamp to the model's sliding-window ring.

        Returns the updated record plus a `recent_429_count` field. The
        proxy checks this on every request; once the count crosses the
        configured threshold, the next request gets a synthesised
        `model_throttled` 503 with `Retry-After: storm_cooldown_seconds`
        so the upstream gets a chance to drain.

        Fable 5 hardening (2026-06-17).
        F4 hardening (2026-07-02): exponential backoff — each successive
        storm within `window_seconds` doubles the cooldown up to
        `max_cooldown_seconds`. This prevents a flat-5s gate from holding
        a model back equally hard for a 3-burst as for a 30-burst.
        """
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return {}
            now = time.time()
            cutoff = now - float(window_seconds)
            ring = [float(x) for x in (payload.get("recent_429_ts") or []) if float(x) >= cutoff]
            ring.append(now)
            payload["recent_429_ts"] = ring[-32:]  # cap ring at 32
            gate_until = float(payload.get("throttled_until", 0) or 0)
            if len(ring) >= max(1, int(threshold)):
                # If we are re-entering throttle while already throttled,
                # double the remaining cooldown (exp backoff). If we are
                # entering fresh, apply the base cooldown.
                if gate_until > now:
                    remaining = gate_until - now
                    gate_until = now + min(remaining * 2.0, float(max_cooldown_seconds))
                else:
                    gate_until = now + float(cooldown_seconds)
            payload["throttled_until"] = gate_until if gate_until > now else 0.0
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            self.conn.commit()
            payload["recent_429_count"] = len(ring)
            payload["retry_after_seconds"] = max(0.0, float(payload.get("throttled_until", 0) or 0) - now)
            return payload

    def evaluate_throttle_gate(
        self,
        model_id: str,
        threshold: int,
        cooldown_seconds: float,
        *,
        window_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Check whether the model is currently in throttle-gate mode.

        Returns a dict with `throttled` (bool), `retry_after_seconds`
        (float, only set if throttled), and `recent_429_count` (int).
        Fable 5 hardening (2026-06-17).
        """
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return {"throttled": False, "recent_429_count": 0}
            now = time.time()
            ring = [float(x) for x in (payload.get("recent_429_ts") or [])]
            cutoff = now - float(window_seconds)
            recent = [t for t in ring if t >= cutoff]
            gate_until = float(payload.get("throttled_until", 0) or 0)
            if len(recent) >= max(1, int(threshold)):
                gate_until = max(gate_until, now + float(cooldown_seconds))
            throttled = gate_until > now
            payload["recent_429_ts"] = recent[-32:]
            payload["throttled_until"] = gate_until if throttled else 0.0
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            self.conn.commit()
            return {
                "throttled": bool(throttled),
                "retry_after_seconds": max(0.0, gate_until - now) if throttled else 0.0,
                "recent_429_count": len(recent),
            }

    def begin_request(self, model_id: str) -> dict[str, Any] | None:
        result = self.try_begin_request(model_id, 10**9)
        return result.get("payload") if result.get("ok") else None

    def end_request(
        self,
        model_id: str,
        *,
        ok: bool,
        error: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self.conn:
            payload = self._existing_payload(model_id)
            if not payload:
                return None
            now = time.time()
            active_before = int(payload.get("active_requests", 0) or 0)
            removed_active = False
            if request_id:
                cur = self.conn.execute(
                    "delete from active_model_requests where request_id=? and model_id=?",
                    (request_id, model_id),
                )
                removed_active = cur.rowcount > 0
            else:
                row = self.conn.execute(
                    "select request_id from active_model_requests where model_id=? order by ts asc limit 1",
                    (model_id,),
                ).fetchone()
                if row:
                    self.conn.execute("delete from active_model_requests where request_id=?", (row["request_id"],))
                    removed_active = True
            if removed_active:
                active = int(
                    self.conn.execute(
                        "select count(*) as count from active_model_requests where model_id=?",
                        (model_id,),
                    ).fetchone()["count"]
                )
            elif request_id:
                active = active_before
            else:
                active = max(0, active_before - 1)
            fields: dict[str, Any] = {"active_requests": active, "last_used_at": now}
            if ok:
                fields.update({"state": "idle" if active == 0 else "busy", "healthy": True, "loaded": True, "error": None})
                # F4 hardening (2026-07-02): a successful upstream request
                # is evidence the upstream has recovered. Clear the
                # throttle gate so the next request doesn't have to wait
                # out a stale 429-storm cooldown.
                if float(payload.get("throttled_until", 0) or 0) > now:
                    fields["throttled_until"] = 0.0
                # Also drop the 429 ring: otherwise the next
                # evaluate_throttle_gate call sees a still-full window and
                # immediately re-applies the gate we just cleared.
                if payload.get("recent_429_ts"):
                    fields["recent_429_ts"] = []
            else:
                # A transient upstream failure should not leave the model stuck in
                # `busy`; otherwise the next request tries to cold-load even for
                # always-on cloud/static endpoints and fails with a misleading
                # local_model_unavailable/no_load_command_configured error.
                fields.update({"state": "idle" if active == 0 else "busy", "last_error_at": now, "error": error})
            payload.update(fields)
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            # Persist lease deletion/counter cleanup before the optional
            # completion event. If event recording fails, the completed
            # request must not strand capacity; the event itself may be lost.
            self.conn.commit()
            self._insert_event("request_finished", {"model_id": model_id, "active_requests": active, "ok": ok, "error": error})
            self.conn.commit()
            return payload

    def idle_unload_candidates(self, policies: dict[str, Any], now: float | None = None) -> list[tuple[dict[str, Any], Any, float]]:
        now = now or time.time()
        candidates: list[tuple[dict[str, Any], Any, float]] = []
        for record in self.load_catalog():
            policy = policies.get(record.get("id")) or policies.get(record.get("provider")) or policies.get("default")
            if not policy or getattr(policy, "keep_resident", False):
                continue
            if not record.get("loaded") or record.get("active_requests", 0):
                continue
            retry_at = float(record.get("unload_retry_at", 0) or 0)
            if retry_at > now:
                continue
            if record.get("provider") != "ollama" and not getattr(policy, "unload_command", []):
                continue
            ttl = int(getattr(policy, "idle_ttl_seconds", 0) or 0)
            if ttl < 0:
                continue
            last_used = record.get("last_used_at") or record.get("checked_at")
            if last_used is None:
                continue
            idle_for = now - float(last_used)
            if idle_for >= ttl:
                candidates.append((record, policy, idle_for))
        return candidates

    def active_lease(self, now: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            now = now or time.time()
            row = self.conn.execute(
                "select * from benchmark_leases where released_at is null and expires_at > ? order by acquired_at asc limit 1",
                (now,),
            ).fetchone()
            return dict(row) if row else None

    def acquire_lease(self, holder: str, model_id: str | None = None, ttl_seconds: int = 3600) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            row = self.conn.execute(
                "select * from benchmark_leases where released_at is null and expires_at > ? order by acquired_at asc limit 1",
                (now,),
            ).fetchone()
            if row:
                return {"ok": False, "reason": "lease_active", "lease": dict(row)}
            lease = {
                "lease_id": str(uuid.uuid4()),
                "holder": holder,
                "model_id": model_id,
                "acquired_at": now,
                "expires_at": now + ttl_seconds,
                "released_at": None,
            }
            self.conn.execute(
                "insert into benchmark_leases (lease_id, holder, model_id, acquired_at, expires_at, released_at) values (?, ?, ?, ?, ?, ?)",
                (lease["lease_id"], holder, model_id, lease["acquired_at"], lease["expires_at"], None),
            )
            self.conn.commit()
            self.record_event("lease_acquired", lease)
            return {"ok": True, "lease": lease}

    def release_lease(self, lease_id: str) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            cur = self.conn.execute(
                "update benchmark_leases set released_at=? where lease_id=? and released_at is null",
                (now, lease_id),
            )
            self.conn.commit()
            ok = cur.rowcount == 1
            self.record_event("lease_released" if ok else "lease_release_miss", {"lease_id": lease_id})
            return {"ok": ok, "lease_id": lease_id}
