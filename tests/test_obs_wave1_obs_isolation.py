"""V07 storage isolation: wave-1 observability rows live in a dedicated file.

Covers the G5 perf pivot after batching+WAL alone failed the added-p50 bar:
per-record observability commits contended with handler-thread state writes
on the state database's single write lock. ``enable_isolated_observability``
routes every observability read/write to a sibling SQLite file so the two
write domains never share a lock. State file keeps the additive (empty)
tables for migration/rollback compatibility (SPEC 10.7, V08).
"""
import sqlite3

from lmo.state import StateStore
from lmo.stream_outcome_store import FIELDS
from lmo.usage_ledger import LedgerWriter, RequestLedger


def summary_for(request_instance_id: str, ordinal: int = 1) -> dict:
    base = {
        'request_instance_id': request_instance_id,
        'correlation_id': 'corr-iso',
        'trace_id': 'trace-iso',
        'attempt_ordinal': ordinal,
        'upstream_stream_outcome': 'completed',
        'upstream_termination_reason': None,
        'downstream_stream_outcome': 'completed',
        'downstream_termination_reason': None,
        'provider_terminal_kind': 'completed',
        'observation_status': 'complete',
        'observation_reason': None,
        'finalized_at_utc': '2026-10-29T00:00:00Z',
        'record_schema_version': 1,
    }
    assert set(base) == set(FIELDS)
    return base


def begin(owner, **kwargs):
    return owner.begin(provider='azure', route_id='route', protocol_adapter='openai/v1',
                       model_resolved='resolved', upstream_model='wire', **kwargs)


def obs_probe(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def test_isolation_routes_ledger_and_summary_rows_out_of_state_db(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    try:
        assert store.enable_isolated_observability(tmp_path / 'observability.sqlite') is True
        writer = LedgerWriter(store)
        owner = RequestLedger(writer, {'request_instance_id': 'iso-req-1', 'trace_id': 't', 'model_requested': 'm'})
        attempt = begin(owner, account_id_snapshot='acct-iso')
        attempt.http_status, attempt.response_mode = 200, 'stream'
        attempt.finish(request_summary=summary_for('iso-req-1', 1))
        assert writer.drain()
        assert store.drain_stream_outcomes()

        # Rows are readable through the store's routed helpers...
        [row] = store.attempts_by_correlation_id('t')
        assert row['request_instance_id'] == 'iso-req-1'
        [summary] = store.request_stream_outcomes()
        assert summary['request_instance_id'] == 'iso-req-1'
        # ...and physically present ONLY in the isolated file.
        probe = obs_probe(tmp_path / 'observability.sqlite')
        try:
            assert probe.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 1
            assert probe.execute('select count(*) from request_stream_outcomes').fetchone()[0] == 1
        finally:
            probe.close()
        # The state database keeps the additive tables but zero rows.
        assert store.conn.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 0
        assert store.conn.execute('select count(*) from request_stream_outcomes').fetchone()[0] == 0
        # Ordinary state writes still work on the state connection.
        store.record_event('isolation_probe', {'ok': True})
        assert store.conn.execute('select count(*) from events').fetchone()[0] == 1
        writer.close()
    finally:
        store.close()


def test_isolated_file_uses_wal_and_normal_sync(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    try:
        obs_path = tmp_path / 'observability.sqlite'
        assert store.enable_isolated_observability(obs_path) is True
        probe = sqlite3.connect(obs_path)
        try:
            mode = str(probe.execute('pragma journal_mode').fetchone()[0]).lower()
            assert mode == 'wal'
        finally:
            probe.close()
        conn, _ = store._obs_pair()
        assert conn is store.obs_conn
        assert int(conn.execute('pragma synchronous').fetchone()[0]) == 1  # NORMAL
        assert int(conn.execute('pragma busy_timeout').fetchone()[0]) == 250
        # The state database stays in its default rollback-journal mode.
        assert str(store.conn.execute('pragma journal_mode').fetchone()[0]).lower() == 'delete'
    finally:
        store.close()


def test_stream_outcome_writer_targets_isolated_file(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    try:
        assert store.enable_isolated_observability(tmp_path / 'observability.sqlite') is True
        writer = store.start_stream_outcome_writer()
        assert str(writer.path) == str(tmp_path / 'observability.sqlite')
        assert store.admit_stream_outcome(summary_for('iso-req-2', 1))
        assert writer.drain()
        assert store.request_stream_outcomes()[0]['request_instance_id'] == 'iso-req-2'
        assert store.conn.execute('select count(*) from request_stream_outcomes').fetchone()[0] == 0
        writer.close()
    finally:
        store.close()


def test_batch_inserts_land_in_isolated_file(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    try:
        assert store.enable_isolated_observability(tmp_path / 'observability.sqlite') is True
        writer = LedgerWriter(store)
        owner = RequestLedger(writer, {'request_instance_id': 'iso-batch', 'trace_id': 't', 'model_requested': 'm'})
        for _ in range(5):
            attempt = begin(owner)
            attempt.http_status, attempt.response_mode = 200, 'nonstream'
            attempt.finish()
        assert writer.drain(timeout=20)
        rows = store.attempts_by_correlation_id('t')
        assert len(rows) == 5
        probe = obs_probe(tmp_path / 'observability.sqlite')
        try:
            assert probe.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 5
        finally:
            probe.close()
        assert store.conn.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 0
        writer.close()
    finally:
        store.close()


def test_failed_isolation_keeps_single_file_behavior(tmp_path):
    # An unusable observability target must not raise and must leave the
    # store on the single-file path (fail-open D5: proxy output unaffected).
    store = StateStore(tmp_path / 'state.sqlite')
    try:
        # A path whose parent is an existing FILE cannot host the database.
        blocker = tmp_path / 'blocker'
        blocker.write_text('not a directory')
        assert store.enable_isolated_observability(blocker / 'observability.sqlite') is False
        assert store.obs_conn is None
        conn, lock = store._obs_pair()
        assert conn is store.conn and lock is store._lock
        writer = LedgerWriter(store)
        owner = RequestLedger(writer, {'request_instance_id': 'fallback-req', 'trace_id': 't', 'model_requested': 'm'})
        attempt = begin(owner)
        attempt.http_status, attempt.response_mode = 200, 'nonstream'
        attempt.finish()
        assert writer.drain()
        assert len(store.attempts_by_correlation_id('t')) == 1
        assert store.conn.execute('select count(*) from attempt_usage_ledger').fetchone()[0] == 1
        writer.close()
    finally:
        store.close()
