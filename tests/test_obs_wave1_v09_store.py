"""Summary immutability, transactional hook, bounded fail-open storage faults."""
import sqlite3
import time

import pytest

from lmo.state import StateStore
from lmo.stream_outcome_store import StreamOutcomeWriter


def summary(key='request-1', **changes):
    row = dict(request_instance_id=key, correlation_id='shared-public', trace_id=None,
               attempt_ordinal=1, upstream_stream_outcome='completed',
               upstream_termination_reason='normal_eof', downstream_stream_outcome='completed',
               downstream_termination_reason='final_send', provider_terminal_kind='completed',
               observation_status='complete', observation_reason=None,
               finalized_at_utc='2026-10-27T12:00:00+00:00', record_schema_version=1)
    return {**row, **changes}


def test_immutable_retries_restart_and_shared_public_id(tmp_path, caplog):
    path = tmp_path / 'state.sqlite'
    store = StateStore(path)
    assert store.insert_stream_outcome(summary()) == 'inserted'
    assert store.insert_stream_outcome(summary()) == 'identical'
    assert store.insert_stream_outcome(summary(downstream_stream_outcome='client_closed')) == 'conflict'
    assert 'consistency_conflict' in caplog.text
    assert store.insert_stream_outcome(summary('request-2')) == 'inserted'
    store.close()
    reopened = StateStore(path)
    assert len(reopened.request_stream_outcomes('shared-public')) == 2
    assert reopened.request_stream_outcomes()[0]['downstream_stream_outcome'] == 'completed'
    reopened.close()


def test_attempt_hook_is_atomic(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    def callback(conn):
        conn.execute("INSERT INTO events(ts,kind,payload) VALUES(0,'attempt','{}')")
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_stream_outcome(summary(upstream_stream_outcome='bogus'), callback)
    assert store.recent_events() == []
    assert store.request_stream_outcomes() == []
    assert store.insert_stream_outcome(summary(), callback) == 'inserted'
    assert len(store.recent_events()) == 1
    store.close()


@pytest.mark.parametrize('changes', [
    {'attempt_ordinal': 0}, {'attempt_ordinal': True},
    {'upstream_stream_outcome': 'bogus'}, {'downstream_stream_outcome': 'truncated'},
    {'provider_terminal_kind': 'bogus'}, {'observation_status': 'bogus'},
    {'upstream_stream_outcome': 'incomplete', 'upstream_termination_reason': ''},
    {'observation_status': 'limited', 'observation_reason': ''},
    {'record_schema_version': 0},
    {'upstream_stream_outcome': 'incomplete', 'upstream_termination_reason': None},
    {'observation_status': 'degraded', 'observation_reason': None},
])
def test_schema_constraints(tmp_path, changes):
    store = StateStore(tmp_path / 'state.sqlite')
    with pytest.raises((sqlite3.IntegrityError, ValueError)):
        store.insert_stream_outcome(summary(**changes))
    assert store.request_stream_outcomes() == []
    store.close()


def test_healthy_writer_drains_and_copies(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = store.start_stream_outcome_writer()
    row = summary()
    assert writer.admit(row)
    row['correlation_id'] = 'mutated'
    assert writer.drain(2)
    assert writer.stats()['pending'] == 0
    assert store.request_stream_outcomes()[0]['correlation_id'] == 'shared-public'
    store.close()


def test_sqlite_busy_retry_retains_ownership_and_recovers(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    locker = sqlite3.connect(store.path)
    locker.execute('BEGIN EXCLUSIVE')
    writer = StreamOutcomeWriter(store.path, max_records=1, retry_backoff=.01)
    assert writer.admit(summary())
    deadline = time.monotonic() + 2
    while writer.stats()['write_failures'] == 0 and time.monotonic() < deadline:
        time.sleep(.01)
    assert writer.stats()['write_failures'] > 0
    assert writer.stats()['pending'] == 1
    assert not writer.admit(summary('request-2'))
    locker.rollback()
    locker.close()
    assert writer.drain(2)
    assert writer.stats()['committed'] == 1
    assert writer.close(1)
    store.close()


def test_disk_failure_expires_without_sensitive_logs(tmp_path, monkeypatch, caplog):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = StreamOutcomeWriter(store.path, retry_seconds=.03, retry_backoff=.01)
    def fail():
        raise sqlite3.OperationalError('disk full SECRET raw exception')
    monkeypatch.setattr(writer, '_connect', fail)
    assert writer.admit(summary())
    assert writer.drain(2)
    stats = writer.stats()
    assert stats['retries_expired'] == stats['dropped'] == 1
    assert stats['committed'] == stats['pending_bytes'] == 0
    assert 'SECRET' not in caplog.text
    assert writer.close(1)
    store.close()


def test_payload_bound_shutdown_pending_and_closed_admission(tmp_path, monkeypatch, caplog):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = StreamOutcomeWriter(store.path, max_bytes=1)
    assert not writer.admit(summary())
    assert writer.stats()['pending'] == 0
    assert writer.close(.1)
    assert not writer.admit(summary())
    writer = StreamOutcomeWriter(store.path, retry_backoff=.01)
    monkeypatch.setattr(writer, '_connect', lambda: (_ for _ in ()).throw(sqlite3.OperationalError()))
    assert writer.admit(summary())
    started = time.monotonic()
    assert not writer.close(.05)
    assert time.monotonic() - started < .2
    assert writer.stats()['pending'] == 1
    assert 'shutdown_pending' in caplog.text
    writer._thread.join(1)
    assert not writer._thread.is_alive()
    store.close()


def test_writer_transaction_batch_never_exceeds_128(tmp_path, monkeypatch):
    store = StateStore(tmp_path / 'state.sqlite')
    sizes = []
    class Connection:
        def __init__(self):
            self.conn = sqlite3.connect(store.path)
        def __enter__(self):
            self.count = 0
            self.conn.__enter__()
            return self
        def __exit__(self, *args):
            sizes.append(self.count)
            return self.conn.__exit__(*args)
        def close(self):
            self.conn.close()
        def execute(self, *args):
            self.count += int(args[0].startswith('INSERT'))
            return self.conn.execute(*args)
    writer = StreamOutcomeWriter(store.path)
    monkeypatch.setattr(writer, '_connect', Connection)
    for index in range(300):
        assert writer.admit(summary(str(index)))
    assert writer.drain(3)
    assert sum(sizes) == 300
    assert max(sizes) <= 128
    assert len(store.request_stream_outcomes()) == 300
    assert writer.close(1)
    store.close()
