"""Selective SSE usage extraction without retained content or whole events."""
import json

import pytest

from lmo.usage_sse import UsageSSEParser


def parse(chunks):
    rows = []
    parser = UsageSSEParser(rows.append)
    for chunk in chunks:
        parser.feed(chunk)
        assert parser.retained_bytes <= 65536
    parser.finish()
    return rows, parser


@pytest.mark.parametrize('wrapper', ['usage', 'message', 'response', 'usageMetadata'])
def test_selects_usage_under_each_supported_path(wrapper):
    usage = {'input_tokens': 4, 'output_tokens': 0}
    value = {wrapper: {'usage': usage}} if wrapper in {'message', 'response'} else {wrapper: usage}
    value.update(type='message_delta', content='discarded')
    rows, parser = parse([b'data: ' + json.dumps(value).encode() + b'\n\n'])
    expected = {wrapper: {'usage': usage}} if wrapper in {'message', 'response'} else {wrapper: usage}
    expected['type'] = 'message_delta'
    assert rows == [expected]
    assert parser.status == 'complete'


def test_every_byte_partition_preserves_utf8_multiline_crlf_and_type():
    wire = ': heartbeat\r\ndata: {"content":"不要保存 café 😺",\r\ndata: "message":{"usage":{"input_tokens":19}},\r\ndata: "type":"message_start"}\r\n\r\ndata: [DONE]\r\n\r\n'.encode()
    expected = [{'message': {'usage': {'input_tokens': 19}}, 'type': 'message_start'}]
    for split in range(len(wire) + 1):
        rows, parser = parse([wire[:split], wire[split:]])
        assert rows == expected
        assert parser.status == 'complete'
    rows, parser = parse([bytes([value]) for value in wire])
    assert rows == expected
    assert parser.status == 'complete'


def test_megabyte_content_is_never_retained_and_usage_still_selected():
    rows = []
    parser = UsageSSEParser(rows.append)
    parser.feed(b'data: {"choices":[{"delta":{"content":"')
    for _ in range(128):
        parser.feed(b'content-must-not-be-kept' * 400)
        assert parser.retained_bytes < 8192
        assert 'content-must-not-be-kept' not in repr(parser.__dict__)
    parser.feed(b'"}}],"usage":{"prompt_tokens":12,"completion_tokens":4}}\n\n')
    assert rows == [{'usage': {'prompt_tokens': 12, 'completion_tokens': 4}}]
    assert parser.status == 'complete'


def test_nested_usage_lookalikes_inside_content_are_ignored():
    wire = b'data: {"choices":[{"usage":{"prompt_tokens":999}}],"text":"\\\"usage\\\":{fake}","usage":{"prompt_tokens":3}}\n\n'
    rows, parser = parse([wire])
    assert rows == [{'usage': {'prompt_tokens': 3}}]
    assert parser.status == 'complete'


def test_large_usage_degrades_without_retaining_whole_event():
    rows, parser = parse([b'data: {"usage":{"details":"' + b'x' * 100000 + b'"}}\n\n'])
    assert rows == []
    assert parser.status == 'limited'
    assert parser.reason == 'usage_selection_limit'
    assert parser.retained_bytes < 8192


def test_partial_final_event_never_emits_usage():
    rows, parser = parse([b'data: {"usage":{"input_tokens":1}}\n'])
    assert rows == []
    assert parser.status == 'error'
    assert parser.reason == 'unfinished_sse_event'


def test_malformed_event_recovers_at_next_event_and_preserves_degradation():
    rows, parser = parse([b'data: {"x": [}\n\ndata: {"usage":{"input_tokens":2}}\n\n'])
    assert rows == [{'usage': {'input_tokens': 2}}]
    assert parser.status == 'error'


def test_escaped_key_and_non_usage_primitives_are_parsed_without_retention():
    rows, parser = parse([b'data: {"a":[true,false,null,1.2e-3],"us\\u0061ge":{"input_tokens":8}}\n\n'])
    assert rows == [{'usage': {'input_tokens': 8}}]
    assert parser.status == 'complete'


def test_callback_failure_is_contained():
    parser = UsageSSEParser(lambda payload: (_ for _ in ()).throw(RuntimeError()))
    parser.feed(b'data: {"usage":{"input_tokens":1}}\n\n')
    assert parser.status == 'error'
    assert parser.reason == 'usage_callback_error'


def test_sse_event_name_supplies_type_when_json_has_none():
    rows, parser = parse([b'event: message_delta\ndata: {"usage":{"output_tokens":3}}\n\n'])
    assert rows == [{'type': 'message_delta', 'usage': {'output_tokens': 3}}]
    assert parser.status == 'complete'


@pytest.mark.parametrize('value', [None, 'bad', 5, False])
def test_selected_scalars_remain_explicit_for_usage_uncertainty(value):
    wire = b'data: ' + json.dumps({'usage': value}).encode() + b'\n\n'
    rows, parser = parse([wire])
    assert rows == [{'usage': value}]
    assert parser.status == 'complete'


def test_event_without_data_does_not_leak_type_into_next_event():
    rows, parser = parse([b'event: ping\n\ndata: {"usage":{"input_tokens":1}}\n\n'])
    assert rows == [{'usage': {'input_tokens': 1}}]
    assert parser.status == 'complete'


@pytest.mark.parametrize('wire', [b'data: {"usage":{"input_tokens":3}}\n', b'data: {"content":"\xf0\x9f'])
def test_observed_response_eof_preserves_bytes_and_marks_unknown_usage(wire):
    from io import BytesIO
    from lmo.usage_ledger import ObservedResponse, RequestLedger

    class Writer:
        def __init__(self):
            self.rows = []

        def submit(self, row):
            self.rows.append(row)

    class HTTPResponse(BytesIO):
        status = 200
        headers = {'Content-Type': 'text/event-stream'}

    writer = Writer()
    owner = RequestLedger(writer, {'request_instance_id': 'eof-instance', 'trace_id': 'eof-trace'})
    attempt = owner.begin(provider='azure', route_id='route', protocol_adapter='openai/v1')
    attempt.http_status, attempt.response_mode = 200, 'stream'
    response = ObservedResponse(HTTPResponse(wire), attempt)
    assert response.read() == wire
    assert response.read() == b''
    response.close()
    attempt.finish()
    row, = writer.rows
    assert row['observation_status'] == 'error'
    assert row['observation_reason'] in {'invalid_utf8', 'unfinished_sse_event'}
    assert row['input_tokens'] is None
    assert row['output_tokens'] is None
    provenance = json.loads(row['usage_provenance_json'])
    assert {field['reason'] for field in provenance['fields'].values()} == {'unrecognized_usage_schema'}
