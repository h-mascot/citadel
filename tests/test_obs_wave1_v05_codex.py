"""Codex actual-dispatch attribution, internal failover and native usage."""
from types import SimpleNamespace
import time

import pytest

from lmo.codex_accounts import AccountPool, AccountProfile
from lmo.codex_provider import AmbiguousProviderFailure, CodexProviderAdapter, ProtocolError, RateLimitedProviderFailure
from lmo.codex_runtime import PooledCodexAdapter
from lmo.usage_ledger import RequestLedger, current_ledger


class Writer:
    def __init__(self):
        self.rows = []

    def submit(self, record):
        self.rows.append(record)
        return True


class Transport:
    containment_verified = True

    def __init__(self, events, failure=None):
        self.events, self.failure = events, failure
        self.dispatched = 0

    def request(self, method, params):
        if method == 'turn/start':
            self.dispatched += 1
            if self.failure:
                raise self.failure
            return {'turn': {'id': 'turn'}, 'events': self.events}
        return {}


def provider(events, failure=None):
    transport = Transport(events, failure)
    adapter = CodexProviderAdapter(transport, containment_verified=True)
    adapter._ensure_initialized = lambda: None
    adapter.create_thread = lambda *args: 'thread'
    return adapter, transport


@pytest.fixture
def ledger():
    writer = Writer()
    ledger = RequestLedger(writer, {'request_instance_id': 'instance', 'trace_id': 'trace'})
    token = current_ledger.set(ledger)
    try:
        yield ledger, writer
    finally:
        ledger.finish_pending()
        current_ledger.reset(token)


def pool_adapter(adapters):
    model = 'gpt-6-astra'
    profiles = [AccountProfile(profile_id=key, authorization_group='group', entitled_models=frozenset({model}), priority=index, last_refresh=time.monotonic()) for index, key in enumerate(adapters)]
    pool = AccountPool('pool', 'group', profiles)
    route = SimpleNamespace(id='astra', provider='codex', upstream_model=model)
    resources = {key: SimpleNamespace(adapter=value) for key, value in adapters.items()}
    return PooledCodexAdapter(route, pool, resources)


COMPLETED = {'method': 'turn/completed', 'params': {'turn': {'id': 'turn', 'status': 'completed'}}}


def test_codex_native_usage_is_cumulative_and_snapshotted(ledger):
    owner, writer = ledger
    usage = lambda n: {'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {'total': {'inputTokens': n, 'outputTokens': 0, 'cachedInputTokens': 2}}}}
    adapter, transport = provider([usage(3), usage(7), COMPLETED])
    pooled = pool_adapter({'profile-a': adapter})
    pooled.chat_completions({'model': 'requested', 'messages': []})
    assert transport.dispatched == 1
    # Non-stream success seals only after the request owner records delivery.
    assert writer.rows == []
    owner.mark_served()
    owner.finish_pending()
    row, = writer.rows
    assert row['downstream_applicability'] == 'served'
    assert row['response_mode'] == 'nonstream'
    assert row['downstream_stream_outcome'] is None
    assert row['account_id_snapshot'] == 'profile-a'
    assert row['model_requested'] == 'requested'
    assert row['upstream_model'] == 'gpt-6-astra'
    assert row['input_tokens'] == 7
    assert row['output_tokens'] == 0
    assert 'codex' in row['provider_usage_json']
    assert 'params.tokenUsage.total.inputTokens' in row['usage_provenance_json']
    assert row['http_status'] is None  # stdio inference has no HTTP response
    pooled.resources.clear()
    assert row['account_id_snapshot'] == 'profile-a'


def test_codex_rejected_dispatch_retry_has_separate_profile_row(ledger):
    owner, writer = ledger
    rejected, first = provider([], RateLimitedProviderFailure())
    accepted, second = provider([COMPLETED])
    pool_adapter({'a': rejected, 'b': accepted}).chat_completions({'model': 'requested', 'messages': []})
    assert first.dispatched == second.dispatched == 1
    assert [row['attempt_ordinal'] for row in writer.rows] == [1]
    owner.mark_served()
    owner.finish_pending()
    assert [row['attempt_ordinal'] for row in writer.rows] == [1, 2]
    assert [row['account_id_snapshot'] for row in writer.rows] == ['a', 'b']
    assert writer.rows[0]['response_mode'] == 'no_response'
    assert writer.rows[0]['downstream_applicability'] == 'not_forwarded'
    assert writer.rows[1]['downstream_applicability'] == 'served'
    assert all(row['input_tokens'] is None for row in writer.rows)


def test_codex_stream_usage_before_terminal_and_seal_after_delivery(ledger):
    owner, writer = ledger
    adapter, _ = provider([{'usage': {'input_tokens': 4, 'output_tokens': 5}}, COMPLETED])
    stream = pool_adapter({'profile': adapter}).chat_completions({'model': 'requested', 'messages': []}, stream=True)
    owner.mark_served()
    list(stream)
    assert writer.rows == []
    owner.downstream_finished('completed')
    owner.finish_pending()
    row, = writer.rows
    assert row['downstream_applicability'] == 'served'
    assert row['downstream_stream_outcome'] == 'completed'
    assert row['http_status'] is None
    assert row['input_tokens'] == 4
    assert row['output_tokens'] == 5
    assert row['upstream_stream_outcome'] == 'completed'
    stream.close()
    owner.finish_pending()
    assert len(writer.rows) == 1


def test_codex_abandoned_stream_seals_once_with_unknown_usage(ledger):
    owner, writer = ledger
    adapter, _ = provider([{'method': 'item/agentMessage/delta', 'params': {'delta': 'hello'}}, COMPLETED])
    stream = pool_adapter({'profile': adapter}).chat_completions({'messages': []}, stream=True)
    next(stream)
    stream.close()
    stream.close()
    owner.finish_pending(error='server_interruption')
    owner.finish_pending()
    row, = writer.rows
    assert row['input_tokens'] is None
    assert row['output_tokens'] is None
    assert row['upstream_stream_outcome'] == 'incomplete'
    assert 'interrupted_before_usage' in row['usage_provenance_json']


def test_codex_thread_setup_failure_is_not_an_inference_attempt(ledger):
    owner, writer = ledger
    adapter, transport = provider([])
    def fail(*args):
        raise ProtocolError()
    adapter.create_thread = fail
    with pytest.raises(ProtocolError):
        pool_adapter({'profile': adapter}).chat_completions({'messages': []})
    assert transport.dispatched == 0
    assert owner.attempts == []
    assert writer.rows == []


def test_codex_flag_off_does_not_allocate():
    adapter, transport = provider([COMPLETED])
    token = current_ledger.set(None)
    try:
        pool_adapter({'profile': adapter}).chat_completions({'messages': []})
    finally:
        current_ledger.reset(token)
    assert transport.dispatched == 1


def test_codex_stream_hidden_retry_preserves_attempt_usage(ledger):
    owner, writer = ledger
    failure = {'method': 'turn/completed', 'params': {'turn': {'status': 'failed', 'error': {'codexErrorInfo': 'serverOverloaded'}}}}
    rejected, first = provider([{'usage': {'input_tokens': 1}}, failure])
    accepted, second = provider([{'usage': {'input_tokens': 9, 'output_tokens': 2}}, COMPLETED])
    stream = pool_adapter({'a': rejected, 'b': accepted}).chat_completions({'messages': []}, stream=True)
    list(stream)
    owner.finish_pending()
    assert first.dispatched == second.dispatched == 1
    assert [row['attempt_ordinal'] for row in writer.rows] == [1, 2]
    assert [row['account_id_snapshot'] for row in writer.rows] == ['a', 'b']
    assert writer.rows[0]['input_tokens'] == 1
    assert writer.rows[0]['output_tokens'] is None
    assert writer.rows[0]['downstream_applicability'] == 'not_forwarded'
    assert writer.rows[1]['input_tokens'] == 9


def test_codex_failure_after_output_remains_pending_for_downstream(ledger):
    owner, writer = ledger
    failure = {'method': 'turn/completed', 'params': {'turn': {'status': 'failed', 'error': {'codexErrorInfo': 'serverOverloaded'}}}}
    adapter, _ = provider([{'type': 'item.agent_message.delta', 'delta': 'sent'}, failure])
    stream = pool_adapter({'profile': adapter}).chat_completions({'messages': []}, stream=True)
    next(stream)
    with pytest.raises(AmbiguousProviderFailure):
        next(stream)
    assert writer.rows == []
    owner.finish_pending(error='upstream_error')
    row, = writer.rows
    assert row['provider_terminal_kind'] == 'failed'


@pytest.mark.parametrize('status, expected', [('failed', 'failed'), ('interrupted', 'incomplete'), ('cancelled', 'incomplete'), ('incomplete', 'incomplete')])
def test_codex_provider_terminal_status_keeps_actual_evidence(ledger, status, expected):
    owner, writer = ledger
    terminal = {'method': 'turn/completed', 'params': {'turn': {'id': 'turn', 'status': status}}}
    adapter, _ = provider([terminal])
    stream = pool_adapter({'profile': adapter}).chat_completions({'messages': []}, stream=True)
    owner.mark_served()
    chunks = list(stream)
    # Existing translation remains unchanged even for provider failure evidence.
    assert chunks[-1]['choices'][0]['finish_reason'] == 'stop'
    owner.downstream_finished('completed')
    owner.finish_pending()
    row, = writer.rows
    assert row['provider_terminal_kind'] == expected
    assert row['upstream_stream_outcome'] == expected
    assert row['downstream_stream_outcome'] == 'completed'
    assert row['http_status'] is None
