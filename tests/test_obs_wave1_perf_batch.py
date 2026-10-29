"""Perf regression: batched ledger persistence must preserve V03 semantics.

Covers the G5 perf repair: one transaction/lock-hold per writer batch plus
best-effort WAL isolation, without changing exactly-once behavior.
"""
import uuid

import pytest

from lmo.state import StateStore
from lmo.stream_outcome_store import FIELDS
from lmo.usage_ledger import LedgerWriter, RequestLedger


def summary_for(request_instance_id: str, ordinal: int = 1) -> dict:
    base = {
        'request_instance_id': request_instance_id,
        'correlation_id': 'corr-1',
        'trace_id': 'trace-1',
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


def test_batch_path_persists_attempts_and_summaries_atomically(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = LedgerWriter(store)
    owner = RequestLedger(writer, {'request_instance_id': 'batch-req-1', 'trace_id': 't', 'model_requested': 'm'})
    try:
        attempts = [begin(owner, account_id_snapshot=f'acct-{i}') for i in range(3)]
        for index, attempt in enumerate(attempts):
            attempt.http_status, attempt.response_mode = 200, 'stream'
        # Three queued finals are drained as one writer batch (single pop).
        # One request instance owns at most ONE terminal summary (PK is
        # request_instance_id); the third attempt finishes without one.
        attempts[0].finish(request_summary=summary_for('batch-req-1', 1))
        attempts[1].finish()
        attempts[2].finish()
        assert writer.drain()
        with store._lock:
            direct = [dict(r) for r in store.conn.execute(
                'select * from attempt_usage_ledger where request_instance_id=? order by attempt_ordinal', ('batch-req-1',)).fetchall()]
        assert [r['attempt_ordinal'] for r in direct] == [1, 2, 3]
        assert all(r['http_status'] == 200 for r in direct)
        outcomes = {r['request_instance_id'] + str(r['attempt_ordinal']): r for r in store.request_stream_outcomes()}
        assert set(outcomes) == {'batch-req-11'}
        status = writer.status()
        assert status['committed'] >= 3
        assert status['pending'] == 0
    finally:
        writer.close()
        store.close()


def test_batch_store_method_rejects_poison_without_losing_the_rest(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = LedgerWriter(store)
    owner = RequestLedger(writer, {'request_instance_id': 'seed-req', 'trace_id': 't', 'model_requested': 'm'})
    try:
        seed = begin(owner)
        seed.http_status, seed.response_mode = 200, 'nonstream'
        seed.finish()
        assert writer.drain()
        with store._lock:
            good = dict(store.conn.execute('select * from attempt_usage_ledger').fetchone())
        good.pop('recorded_at_utc')
        good['request_instance_id'] = 'poison-req'
        poison = dict(good)
        poison['request_instance_id'] = 'poison-req'
        poison['attempt_ordinal'] = 'not-an-int'

        results = store.insert_attempt_usage_batch([(poison, None), (good, None)])
        poison_error = results[0][1]
        assert results[0][0] is False
        assert isinstance(poison_error, str) and 'invalid_attempt_ordinal' in poison_error
        assert results[1][0] is True and results[1][1] is None
        with store._lock:
            kept = [dict(r) for r in store.conn.execute(
                'select request_instance_id from attempt_usage_ledger order by request_instance_id').fetchall()]
        assert [r['request_instance_id'] for r in kept] == ['poison-req', 'seed-req']
    finally:
        writer.close()
        store.close()


def test_wal_enablement_is_opt_in_and_flag_off_stays_delete(tmp_path):
    plain = StateStore(tmp_path / 'plain.sqlite')
    try:
        mode_before = plain.conn.execute('pragma journal_mode').fetchone()[0]
        assert str(mode_before).lower() == 'delete'
    finally:
        plain.close()
    wal = StateStore(tmp_path / 'wal.sqlite')
    try:
        assert wal.enable_wal() is True
        assert str(wal.conn.execute('pragma journal_mode').fetchone()[0]).lower() == 'wal'
        # Regression: an implicit open transaction (startup writes never
        # committed) must not silently block the WAL switch — the exact
        # failure that kept the first V07 rerun in delete mode.
        wal2 = StateStore(tmp_path / 'wal2.sqlite')
        try:
            wal2.conn.execute("insert into events(ts,kind,payload) values (0,'probe','{}')")
            assert wal2.conn.in_transaction
            assert wal2.enable_wal() is True
            assert str(wal2.conn.execute('pragma journal_mode').fetchone()[0]).lower() == 'wal'
        finally:
            wal2.close()
    finally:
        wal.close()
    # Persistent file property; any later connection sees WAL.
    reopened = StateStore(tmp_path / 'wal.sqlite')
    try:
        assert str(reopened.conn.execute('pragma journal_mode').fetchone()[0]).lower() == 'wal'
    finally:
        reopened.close()


def test_shutdown_drains_one_hundred_queued_attempts(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = LedgerWriter(store)
    owner = RequestLedger(writer, {'request_instance_id': 'bulk-req', 'trace_id': 't', 'model_requested': 'm'})
    try:
        for _ in range(100):
            attempt = begin(owner)
            attempt.http_status, attempt.response_mode = 200, 'nonstream'
            attempt.finish()
        assert writer.drain(timeout=20)
        status = writer.status()
        assert status['committed'] == 100
        assert status['pending'] == 0
        assert status['dropped'] == 0
        assert status['write_failures'] == 0
    finally:
        writer.close()
        store.close()
