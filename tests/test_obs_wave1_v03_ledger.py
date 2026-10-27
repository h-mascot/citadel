"""V03: dispatch identity, immutable persistence, and reported-usage semantics."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import uuid

import pytest

from lmo.state import StateStore
from lmo.usage_ledger import LedgerWriter, RequestLedger, Usage


@pytest.fixture
def ledger(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = LedgerWriter(store)
    owner = RequestLedger(writer, {'request_instance_id': str(uuid.uuid4()), 'trace_id': 'same-public-id', 'model_requested': 'requested'})
    yield owner, writer, store
    writer.close()
    store.close()


def begin(owner, account='removed-account'):
    return owner.begin(provider='azure', route_id='route', protocol_adapter='openai/v1', model_resolved='resolved', upstream_model='wire', account_id_snapshot=account)


def reasons(snapshot):
    return {k: v['reason'] for k, v in json.loads(snapshot['usage_provenance_json'])['fields'].items()}


def test_dispatch_order_repeated_account_and_no_usage_inheritance(ledger):
    owner, writer, store = ledger
    first, second, third = [begin(owner) for _ in range(3)]
    third.http_status, third.response_mode = 200, 'nonstream'
    third.observe({'usage': {'prompt_tokens': 11, 'completion_tokens': 7}})
    third.finish()
    second.finish(error='dispatch_failed', downstream_applicability='not_forwarded')
    first.http_status = 429
    first.finish(downstream_applicability='not_forwarded')
    assert writer.drain()
    rows = store.attempts_by_correlation_id('same-public-id')
    assert [row['attempt_ordinal'] for row in rows] == [1, 2, 3]
    assert [row['http_status'] for row in rows] == [429, None, 200]
    assert [row['input_tokens'] for row in rows] == [None, None, 11]
    assert [row['output_tokens'] for row in rows] == [None, None, 7]
    assert all(row['account_id_snapshot'] == 'removed-account' for row in rows)
    assert all(row['downstream_stream_outcome'] is None for row in rows)
    assert rows[1]['response_mode'] == 'no_response'
    assert set(reasons(rows[1]).values()) == {'interrupted_before_usage'}
    # Readback uses immutable identifiers, without any current account registry.
    store.close()
    reopened = StateStore(store.path)
    try:
        assert reopened.attempts_by_correlation_id('same-public-id') == rows
    finally:
        reopened.close()


def test_competing_finalizers_duplicate_and_conflicting_insert(ledger, caplog):
    owner, writer, store = ledger
    attempt = begin(owner)
    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = list(pool.map(lambda _: attempt.finish(), range(16)))
    assert snapshots == [snapshots[0]] * 16
    assert writer.drain()
    assert len(store.attempts_by_correlation_id('same-public-id')) == 1
    assert not store.insert_attempt_usage(snapshots[0])
    with pytest.raises(ValueError, match='consistency_conflict'):
        store.insert_attempt_usage({**snapshots[0], 'input_tokens': 999})
    assert 'attempt_ledger_consistency_conflict' in caplog.text
    assert store.attempts_by_correlation_id('same-public-id')[0]['input_tokens'] is None


@pytest.mark.parametrize('bad', [-1, 0.5, True, False, 2**63, '4', [], {}])
def test_invalid_values_remain_null_with_reason(bad):
    usage = Usage('groq', 'openai/v1')
    usage.observe({'usage': {'prompt_tokens': bad, 'completion_tokens': 0}})
    snapshot = usage.snapshot()
    assert snapshot['input_tokens'] is None
    assert snapshot['output_tokens'] == 0
    assert snapshot['usage_completeness'] == 'partial'
    assert reasons(snapshot)['input_tokens'] == 'invalid_reported_value'


def test_missing_partial_zero_and_total_are_not_fabricated():
    usage = Usage('groq', 'openai/v1')
    assert usage.snapshot()['usage_completeness'] == 'unknown'
    assert set(reasons(usage.snapshot()).values()) == {'not_reported'}
    usage.observe({'usage': {'total_tokens': 100}})
    assert usage.snapshot()['input_tokens'] is None
    assert usage.snapshot()['output_tokens'] is None
    assert set(reasons(usage.snapshot()).values()) == {'unrecognized_usage_schema'}
    usage.observe({'usage': {'prompt_tokens': 0}})
    assert usage.snapshot()['input_tokens'] == 0
    assert usage.snapshot()['output_tokens'] is None


def test_cumulative_repetition_not_summed_and_conflict_explicit():
    usage = Usage('xai', 'openai/v1')
    payload = {'usage': {'prompt_tokens': 8, 'completion_tokens': 3}}
    usage.observe(payload)
    usage.observe(payload)
    assert usage.snapshot()['input_tokens'] == 8
    assert usage.snapshot()['output_tokens'] == 3
    usage.observe({'usage': {'prompt_tokens': 9, 'completion_tokens': 3}})
    snapshot = usage.snapshot()
    assert snapshot['input_tokens'] is None
    assert snapshot['output_tokens'] == 3
    assert reasons(snapshot)['input_tokens'] == 'conflicting_reported_values'


def test_anthropic_final_output_overrides_message_start_cumulative_zero():
    usage = Usage('anthropic', 'anthropic-messages/v1')
    usage.observe({'type': 'message_start', 'message': {'usage': {'input_tokens': 8, 'output_tokens': 0}}})
    usage.observe({'type': 'message_delta', 'usage': {'output_tokens': 5}})
    snapshot = usage.snapshot()
    assert (snapshot['input_tokens'], snapshot['output_tokens']) == (8, 5)
    assert snapshot['usage_completeness'] == 'final'


@pytest.mark.parametrize('provider,protocol,payload,field', [
    ('azure', 'openai-responses/v1', {'usage': {'input_tokens': 8, 'output_tokens': 3, 'input_tokens_details': {'cached_tokens': 2}}}, 'input_tokens_details.cached_tokens'),
    ('anthropic', 'anthropic-messages/v1', {'usage': {'input_tokens': 8, 'output_tokens': 3, 'cache_read_input_tokens': 2}}, 'cache_read_input_tokens'),
    ('google', 'google-generative-ai/v1', {'usageMetadata': {'promptTokenCount': 8, 'candidatesTokenCount': 3, 'cachedContentTokenCount': 2}}, 'cachedContentTokenCount'),
])
def test_cache_namespaces_original_meaning_and_source(provider, protocol, payload, field):
    usage = Usage(provider, protocol)
    usage.observe(payload)
    snapshot = usage.snapshot()
    details = json.loads(snapshot['provider_usage_json'])
    assert list(details) == [provider]
    cached = details[provider]['fields'][field]
    assert cached['value'] == 2
    assert cached['mapping_version'] == 1
    assert cached['source'].endswith(field)
    assert snapshot['input_tokens'] == 8


@pytest.mark.parametrize('field,value', [('attempt_ordinal', True), ('input_tokens', True), ('output_tokens', False), ('attempt_ordinal', 1.5), ('attempt_ordinal', 0), ('input_tokens', -1), ('input_tokens', 1.5), ('duration_ms', -1), ('response_mode', 'invented')])
def test_sqlite_rejects_invalid_records(ledger, field, value):
    owner, writer, store = ledger
    snapshot = begin(owner).finish()
    assert writer.drain()
    malformed = {**snapshot, 'request_instance_id': str(uuid.uuid4()), field: value}
    with pytest.raises((sqlite3.IntegrityError, ValueError)):
        store.insert_attempt_usage(malformed)


def test_cancel_then_late_completion_seals_once_and_retains_unknown(ledger):
    owner, writer, store = ledger
    attempt = begin(owner)
    attempt.http_status, attempt.response_mode = 200, 'stream'
    owner.mark_served()
    owner.finish_pending(error='client_closed')
    attempt.observe({'usage': {'prompt_tokens': 999, 'completion_tokens': 999}})
    owner.finish_pending()
    assert writer.drain()
    row, = store.attempts_by_correlation_id('same-public-id')
    assert row['downstream_stream_outcome'] == 'client_closed'
    assert row['input_tokens'] is None
    assert row['output_tokens'] is None
    assert set(reasons(row).values()) == {'interrupted_before_usage'}
    assert writer.status()['committed'] == 1


def test_writer_retry_retains_inflight_count_and_payload_ownership():
    import threading

    class ControlledStore:
        def __init__(self):
            self.entered, self.release = threading.Event(), threading.Event()
            self.calls, self.rows = 0, []

        def insert_attempt_usage(self, record):
            self.calls += 1
            if self.calls == 1:
                self.entered.set()
                assert self.release.wait(3)
                raise sqlite3.OperationalError('database is locked')
            self.rows.append(dict(record))

    store = ControlledStore()
    writer = LedgerWriter(store, max_pending=1)
    payload = {'input_tokens': 3}
    try:
        assert writer.submit(payload)
        assert store.entered.wait(3)
        payload['input_tokens'] = 999
        assert writer.status()['pending'] == 1
        assert not writer.submit({'input_tokens': 4})
        assert writer.status()['pending_bytes'] > 0
        store.release.set()
        assert writer.drain(3)
        assert store.rows == [{'input_tokens': 3}]
        assert writer.status()['write_failures'] == 1
        assert writer.status()['dropped'] == 1
    finally:
        store.release.set()
        writer.close()


def test_writer_memory_bound_and_close_during_storage_failure():
    import threading
    import time

    class LockedStore:
        def __init__(self):
            self.failed = threading.Event()

        def insert_attempt_usage(self, record):
            self.failed.set()
            raise sqlite3.OperationalError('database is locked')

    store = LockedStore()
    writer = LedgerWriter(store, max_bytes=4500)
    try:
        assert not writer.submit({'payload': 'x' * 1000})
        assert writer.submit({'tokens': 1})
        assert store.failed.wait(3)
        assert not writer.drain(0)
        started = time.monotonic()
        writer.close(timeout=1)
        assert time.monotonic() - started < 1.5
        assert writer.status()['pending'] == 0
        assert writer.status()['dropped'] == 2
    finally:
        writer.close()


def test_serving_attempt_and_summary_callback_rollback_together(ledger, monkeypatch):
    owner, writer, store = ledger
    snapshot = begin(owner).finish()
    assert writer.drain()
    snapshot = {**snapshot, 'request_instance_id': str(uuid.uuid4())}
    called = []

    def rejected_summary(summary):
        called.append(summary)
        raise sqlite3.IntegrityError('summary rejected')

    monkeypatch.setattr(store, '_insert_request_stream_outcome_locked', rejected_summary, raising=False)
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_attempt_usage(snapshot, request_summary={'request_instance_id': snapshot['request_instance_id']})
    assert len(called) == 1
    assert len(store.attempts_by_correlation_id('same-public-id')) == 1


def test_authoritative_cache_conflicts_stay_explicit_and_namespaced():
    usage = Usage('azure', 'openai/v1')
    usage.observe({'usage': {'prompt_tokens': 8, 'completion_tokens': 3, 'prompt_tokens_details': {'cached_tokens': 2}}})
    usage.observe({'usage': {'prompt_tokens': 8, 'completion_tokens': 3, 'prompt_tokens_details': {'cached_tokens': 4}}})
    usage.observe({'usage': {'prompt_tokens': 8, 'completion_tokens': 3, 'prompt_tokens_details': {'cached_tokens': 2}}})
    cached = json.loads(usage.snapshot()['provider_usage_json'])['azure']['fields']['prompt_tokens_details.cached_tokens']
    assert cached['value'] is None
    assert cached['reason'] == 'conflicting_reported_values'
    assert cached['source'] == 'usage.prompt_tokens_details.cached_tokens'
    assert usage.snapshot()['input_tokens'] == 8
