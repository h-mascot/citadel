"""V03/V05: non-stream JSON delivery attribution at the write boundary.

The serving attempt must not be sealed as served before the response bytes
actually reach the client, and a failed write must not claim served.
"""
import json
import uuid

import pytest

from lmo.server import _json_response
from lmo.state import StateStore
from lmo.usage_ledger import LedgerWriter, RequestLedger


class _Socket:
    def __init__(self, failure=None):
        self.data = bytearray()
        self.failure = failure

    def write(self, data):
        if self.failure is not None:
            raise self.failure
        self.data.extend(data)

    def flush(self):
        if self.failure is not None:
            raise self.failure


class _Handler:
    _ledger = None
    _client_disconnected = False

    def __init__(self, failure=None):
        self.wfile = _Socket(failure)
        self.status = None
        self.headers = []

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers.append((key, value))

    def end_headers(self):
        pass


@pytest.fixture
def ledger(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite')
    writer = LedgerWriter(store)
    owner = RequestLedger(writer, {'request_instance_id': str(uuid.uuid4()), 'trace_id': 'nonstream-trace'})
    yield owner, writer, store
    writer.close()
    store.close()


def dispatch(owner, *, status=200):
    attempt = owner.begin(provider='xai', route_id='xai/model', protocol_adapter='openai/v1', model_resolved='xai/model', upstream_model='wire', account_id_snapshot='account')
    attempt.http_status, attempt.response_mode = status, 'nonstream'
    attempt.observe({'usage': {'prompt_tokens': 3, 'completion_tokens': 2}})
    return attempt


def test_successful_json_write_marks_served_and_seals_without_stream_outcome(ledger):
    owner, writer, store = ledger
    attempt = dispatch(owner)
    handler = _Handler()
    handler._ledger = owner
    payload = {'id': 'chatcmpl-1', 'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}
    _json_response(handler, 200, payload, headers={'X-Citadel-Trace-Id': 'nonstream-trace'}, served=True)
    # Byte parity: the observer never rewrites the delivered body.
    assert bytes(handler.wfile.data) == json.dumps(payload, sort_keys=True).encode()
    assert ('Content-Length', str(len(handler.wfile.data))) in handler.headers
    assert attempt.applicability == 'served'
    owner.finish_pending()
    assert writer.drain()
    row, = store.attempts_by_correlation_id('nonstream-trace')
    assert row['downstream_applicability'] == 'served'
    assert row['downstream_stream_outcome'] is None
    assert row['downstream_termination_reason'] is None
    assert row['response_mode'] == 'nonstream'
    assert (row['input_tokens'], row['output_tokens']) == (3, 2)


def test_non_inference_json_response_does_not_claim_served(ledger):
    owner, writer, store = ledger
    attempt = dispatch(owner)
    handler = _Handler()
    handler._ledger = owner
    _json_response(handler, 200, {'ok': True, 'pools': []})
    assert attempt.applicability == 'not_applicable'
    owner.finish_pending()
    assert writer.drain()
    row, = store.attempts_by_correlation_id('nonstream-trace')
    assert row['downstream_applicability'] == 'not_applicable'
    assert row['downstream_stream_outcome'] is None


def test_failed_json_write_is_not_attributed_as_served(ledger):
    owner, writer, store = ledger
    attempt = dispatch(owner)
    handler = _Handler(failure=BrokenPipeError())
    handler._ledger = owner
    _json_response(handler, 200, {'ok': True}, served=True)
    assert handler._client_disconnected is True
    assert attempt.applicability == 'not_forwarded'
    owner.finish_pending(error='client_closed')
    assert writer.drain()
    row, = store.attempts_by_correlation_id('nonstream-trace')
    assert row['downstream_applicability'] == 'not_forwarded'
    assert row['downstream_stream_outcome'] is None
    # Provider-reported usage survives a delivery failure: the upstream did the
    # work, only downstream attribution changes.
    assert (row['input_tokens'], row['output_tokens']) == (3, 2)
