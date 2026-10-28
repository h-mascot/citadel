import base64
import json
from unittest import mock

import pytest

from lmo.codex_chat import messages_input
from lmo.codex_provider import CodexProviderAdapter, UnsupportedCapability
from tests.test_codex_provider import FakeTransport
from tests.test_codex_chat_tools import TOOLS

URL = "data:image/png;base64," + base64.b64encode(b"image-bytes").decode()

def image(url=URL, **extra):
    return {"type": "image_url", "image_url": {"url": url, **extra}}

def request(parts, **extra):
    return {"model": "m", "messages": [{"role": "user", "content": parts}], **extra}

def test_ordered_native_images_and_json_transcript():
    items = messages_input(request([{"type":"text","text":"before"}, image(),
                                   {"type":"text","text":"between"}, image("https://example.test/b.png"),
                                   {"type":"text","text":"after"}]))
    assert [x["type"] for x in items] == ["text","image","text","image","text"]
    assert items[1] == {"type":"image","url":URL}
    assert items[3] == {"type":"image","url":"https://example.test/b.png"}
    assert "before" in items[0]["text"]
    assert "between" in items[2]["text"]
    assert "after" in items[4]["text"]
    history = json.loads("".join(x["text"] for x in items if x["type"]=="text"))
    assert history[0]["role"] == "user"
    assert history[0]["content"][1]["image_url"]["url"] == "attachment:image-1"

def test_image_only_and_all_detail_values_omit_runtime_detail():
    for detail in (None, "auto", "low", "high"):
        part = image(**({} if detail is None else {"detail":detail}))
        items = messages_input(request([part]))
        assert [x for x in items if x["type"]=="image"] == [{"type":"image","url":URL}]

def test_mixed_tools_and_completed_history_preserves_images():
    req = request([image()], tools=TOOLS)
    req["messages"] += [
        {"role":"assistant","content":None,"tool_calls":[
            {"id":"call-1","type":"function","function":{"name":"echo","arguments":"{}"}}]},
        {"role":"tool","tool_call_id":"call-1","content":"actual result"},
        {"role":"user","content":[{"type":"text","text":"next"},image("https://example.test/next.png")]}]
    transport = FakeTransport([{"type":"turn.completed"}])
    CodexProviderAdapter(transport).chat_completions(req)
    items = next(p["input"] for m,p in transport.calls if m=="turn/start")
    assert [x["url"] for x in items if x["type"]=="image"] == [URL,"https://example.test/next.png"]
    history = json.loads("".join(x["text"] for x in items if x["type"]=="text"))
    assert history[1]["tool_calls"][0]["id"] == "call-1"
    assert history[2] == {"role":"tool","content":"actual result","tool_call_id":"call-1"}
    assert "dynamicTools" in next(p for m,p in transport.calls if m=="thread/start")

@pytest.mark.parametrize("part", [
    image("http://example.test/a"), image("file:///tmp/a"), image("https://user:pass@example.test/a"),
    image("https://example.test/a\n"), image("data:image/png;base64,%%%"), image("data:image/png;base64,"),
    image("data:text/plain;base64,YQ=="), image(detail="unsupported"),
    {"type":"image_url","image_url":{"url":42}}, {"type":"audio","audio":"x"},
    {"type":"text","text":42},
])
def test_invalid_parts_rejected_before_upstream(part):
    transport = FakeTransport()
    with pytest.raises(UnsupportedCapability):
        CodexProviderAdapter(transport).chat_completions(request([part]))
    assert transport.calls == []

def test_image_limits_before_upstream():
    from lmo import codex_chat
    for req in (request([image()] * 3), request([image()])):
        transport = FakeTransport()
        with mock.patch.object(codex_chat,"MAX_IMAGES",2), mock.patch.object(codex_chat,"MAX_IMAGE_BYTES",4):
            with pytest.raises(UnsupportedCapability):
                CodexProviderAdapter(transport).chat_completions(req)
        assert transport.calls == []

def test_aggregate_image_limit():
    from lmo import codex_chat
    with mock.patch.object(codex_chat,"MAX_IMAGE_TOTAL_BYTES",15):
        with pytest.raises(ValueError):
            messages_input(request([image(),image()]))

def test_legacy_text_and_tool_contract_unchanged():
    assert messages_input(request("hello")) == [{"type":"text","text":"user: hello"}]
    items = messages_input(request([{"type":"text","text":"hello"}], tools=TOOLS))
    assert json.loads(items[0]["text"]) == [{"role":"user","content":"hello"}]

def test_unsupported_tool_contract_still_rejected_with_image():
    transport = FakeTransport()
    with pytest.raises(UnsupportedCapability):
        CodexProviderAdapter(transport).chat_completions(request([image()], tools=TOOLS, tool_choice="required"))
    assert transport.calls == []
