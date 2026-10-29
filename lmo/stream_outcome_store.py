"""Immutable stream summaries and bounded, fail-open asynchronous persistence.

G4 may supply ``attempt_insert(connection)`` to insert the serving attempt in
exactly the summary transaction. No attempt ledger is invented by this lane.
"""
from __future__ import annotations

from collections import deque
import logging
from itertools import islice
import sqlite3
import sys
import threading
import time
from typing import Callable, Any

LOG = logging.getLogger(__name__)
FIELDS = (
    'request_instance_id', 'correlation_id', 'trace_id', 'attempt_ordinal',
    'upstream_stream_outcome', 'upstream_termination_reason',
    'downstream_stream_outcome', 'downstream_termination_reason',
    'provider_terminal_kind', 'observation_status', 'observation_reason',
    'finalized_at_utc', 'record_schema_version',
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS request_stream_outcomes (
 request_instance_id TEXT PRIMARY KEY NOT NULL,
 correlation_id TEXT NOT NULL,
 trace_id TEXT,
 attempt_ordinal INTEGER NOT NULL CHECK(typeof(attempt_ordinal)='integer' AND attempt_ordinal>=1),
 upstream_stream_outcome TEXT NOT NULL CHECK(upstream_stream_outcome IN ('completed','failed','incomplete','truncated','upstream_error','client_closed')),
 upstream_termination_reason TEXT,
 downstream_stream_outcome TEXT NOT NULL CHECK(downstream_stream_outcome IN ('completed','client_closed','failed','incomplete')),
 downstream_termination_reason TEXT,
 provider_terminal_kind TEXT CHECK(provider_terminal_kind IS NULL OR provider_terminal_kind IN ('completed','failed','incomplete','conflict')),
 observation_status TEXT NOT NULL CHECK(observation_status IN ('complete','limited','degraded','error','unsupported')),
 observation_reason TEXT,
 finalized_at_utc TEXT NOT NULL,
 record_schema_version INTEGER NOT NULL CHECK(typeof(record_schema_version)='integer' AND record_schema_version>=1),
 CHECK(upstream_stream_outcome!='incomplete' OR (upstream_termination_reason IS NOT NULL AND length(upstream_termination_reason)>0)),
 CHECK(observation_status='complete' OR (observation_reason IS NOT NULL AND length(observation_reason)>0))
);
CREATE INDEX IF NOT EXISTS idx_request_stream_outcomes_correlation
 ON request_stream_outcomes(correlation_id);
"""
INSERT = ('INSERT INTO request_stream_outcomes (' + ','.join(FIELDS) + ') VALUES ('
          + ','.join('?' for _ in FIELDS) + ') ON CONFLICT(request_instance_id) DO NOTHING')


def snapshot(summary: dict[str, Any]) -> dict[str, Any]:
    """Copy only schema fields; bound text so queued objects cannot retain bodies."""
    if set(summary) - set(FIELDS):
        raise ValueError('unknown_summary_field')
    result = {key: summary.get(key) for key in FIELDS}
    for key, value in result.items():
        if key in ('attempt_ordinal', 'record_schema_version'):
            if type(value) is not int or value < 1 or value > 2**63 - 1:
                raise ValueError('invalid_summary_integer')
        elif value is not None and (not isinstance(value, str) or len(value.encode('utf-8')) > 1024):
            raise ValueError('invalid_summary_text')
    return result


def insert_summary(conn: sqlite3.Connection, summary: dict[str, Any],
                   attempt_insert: Callable[[sqlite3.Connection], None] | None = None) -> str:
    """Caller owns transaction. Preserve original on inconsistent retries."""
    row = snapshot(summary)
    if attempt_insert is not None:
        attempt_insert(conn)
    cursor = conn.execute(INSERT, tuple(row[key] for key in FIELDS))
    if cursor.rowcount:
        return 'inserted'
    existing = conn.execute('SELECT ' + ','.join(FIELDS)
                            + ' FROM request_stream_outcomes WHERE request_instance_id=?',
                            (row['request_instance_id'],)).fetchone()
    # finalized_at_utc is lifecycle evidence, not a persistence-generated time.
    if tuple(existing) == tuple(row[key] for key in FIELDS):
        return 'identical'
    LOG.error('stream_persistence reason=consistency_conflict')
    return 'conflict'


class StreamOutcomeWriter:
    """One fixed worker; retry ownership stays charged to admission limits."""
    def __init__(self, path, *, max_records=4096, max_bytes=32 * 1024 * 1024,
                 retry_seconds=30.0, retry_backoff=1.0):
        self.path = str(path)
        self.max_records = min(max_records, 4096)
        self.max_bytes = min(max_bytes, 32 * 1024 * 1024)
        self.retry_seconds = min(retry_seconds, 30.0)
        self.retry_backoff = min(max(retry_backoff, 0.001), 1.0)
        self._condition = threading.Condition()
        self._pending = deque()
        self._bytes = 0
        self._accepting = True
        self._stop = False
        self._counts = dict(admitted=0, committed=0, dropped=0, write_failures=0,
                            conflicts=0, retries_expired=0)
        self._thread = threading.Thread(target=self._run, name='stream-outcome-writer', daemon=True)
        self._thread.start()

    def admit(self, summary):
        try:
            row = snapshot(summary)
            size = (sys.getsizeof(row) + sum(sys.getsizeof(key) + sys.getsizeof(value)
                    for key, value in row.items()) + 256)
        except Exception:
            with self._condition:
                self._counts['dropped'] += 1
            self._diagnose('invalid_record')
            return False
        with self._condition:
            if not self._accepting or len(self._pending) >= self.max_records or self._bytes + size > self.max_bytes:
                self._counts['dropped'] += 1
                self._diagnose('admission_rejected')
                return False
            self._pending.append((row, size, time.monotonic()))
            self._bytes += size
            self._counts['admitted'] += 1
            self._condition.notify_all()
            return True

    def _diagnose(self, reason):
        stats = self.stats()
        LOG.warning('stream_persistence reason=%s pending=%d pending_bytes=%d '
                    'oldest_pending_age=%.3f dropped=%d write_failures=%d',
                    reason, stats['pending'], stats['pending_bytes'],
                    stats['oldest_pending_age'], stats['dropped'], stats['write_failures'])

    def stats(self):
        with self._condition:
            return {**self._counts, 'pending': len(self._pending), 'pending_bytes': self._bytes,
                    'oldest_pending_age': max(0.0, time.monotonic() - self._pending[0][2]) if self._pending else 0.0}

    def _connect(self):
        # Fail-fast-under-sustained-lock contract: 50ms produced spurious
        # write failures under c16 delete-mode lock storms; 250ms rides out
        # brief WAL write-lock bursts while still surfacing real contention.
        conn = sqlite3.connect(self.path, timeout=0.25)
        # Observability rows are fail-open evidence (SPEC D5): the journal
        # mode is a persistent file property (WAL on the isolated
        # observability database), and synchronous NORMAL keeps summary
        # commits out of per-record fsync latency so the dedicated writer
        # never stalls behind syncs. Idempotent insertion is preserved.
        conn.execute('pragma synchronous=NORMAL')
        return conn

    def _run(self):
        conn = None
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._pending or self._stop)
                    if self._stop:
                        return
                    batch = list(islice(self._pending, 128))
                try:
                    if conn is None:
                        conn = self._connect()
                    with conn:
                        results = [insert_summary(conn, item[0]) for item in batch]
                except Exception:
                    # Release retry-local ownership before expired envelopes can
                    # leave the charged queue and new admissions consume capacity.
                    batch.clear()
                    if conn is not None:
                        conn.close()
                        conn = None
                    with self._condition:
                        self._counts['write_failures'] += 1
                        now = time.monotonic()
                        while self._pending and now - self._pending[0][2] >= self.retry_seconds:
                            _, size, _ = self._pending.popleft()
                            self._bytes -= size
                            self._counts['dropped'] += 1
                            self._counts['retries_expired'] += 1
                        self._diagnose('write_failed')
                        self._condition.notify_all()
                        self._condition.wait(timeout=self.retry_backoff)
                    continue
                # Committed envelopes must not remain retained while idle or
                # after their memory charge is returned to admission.
                batch.clear()
                with self._condition:
                    for result in results:
                        _, size, _ = self._pending.popleft()
                        self._bytes -= size
                        self._counts['conflicts' if result == 'conflict' else 'committed'] += 1
                    self._condition.notify_all()
        finally:
            if conn is not None:
                conn.close()

    def drain(self, timeout=10.0):
        deadline = time.monotonic() + min(max(timeout, 0), 10.0)
        with self._condition:
            while self._pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def close(self, timeout=10.0):
        started = time.monotonic()
        with self._condition:
            self._accepting = False
        drained = self.drain(timeout)
        with self._condition:
            self._stop = True
            self._condition.notify_all()
        self._thread.join(max(0.0, min(timeout, 10.0) - (time.monotonic() - started)))
        if not drained:
            self._diagnose('shutdown_pending')
        return drained
