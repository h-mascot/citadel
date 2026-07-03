"""Self-contained smoke test for the tool-translation helpers."""
from lmo.server import _responses_input_items, _translate_tool, _translate_tool_choice


def test_tool_message_translates_to_function_call_output():
    msgs = [
        {"role": "user", "content": "what is the weather in Lagos?"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\": \"Lagos\"}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "31C, sunny"},
    ]
    items = _responses_input_items(msgs)
    types = [i.get("type") for i in items]
    assert types == ["message", "function_call", "function_call_output"], types
    fc = next(i for i in items if i["type"] == "function_call")
    assert fc["name"] == "get_weather"
    assert fc["call_id"] == "call_1"
    out = next(i for i in items if i["type"] == "function_call_output")
    assert out["call_id"] == "call_1"
    assert out["output"] == "31C, sunny"
    print("ok messages")


def test_translate_tool_function_envelope():
    chat = {"type": "function", "function": {"name": "x", "description": "do x", "parameters": {"type": "object"}}}
    out = _translate_tool(chat)
    assert out == {"type": "function", "name": "x", "description": "do x", "parameters": {"type": "object"}}
    print("ok tool envelope")


def test_translate_tool_choice_forced_function_envelope():
    chat = {"type": "function", "function": {"name": "get_weather"}}
    assert _translate_tool_choice(chat) == {"type": "function", "name": "get_weather"}
    assert _translate_tool_choice("auto") == "auto"
    print("ok tool choice")


def test_orphan_tool_message_dropped():
    msgs = [{"role": "tool", "tool_call_id": "", "content": "x"}]
    assert _responses_input_items(msgs) == []
    print("ok orphan tool")


if __name__ == "__main__":
    test_tool_message_translates_to_function_call_output()
    test_translate_tool_function_envelope()
    test_translate_tool_choice_forced_function_envelope()
    test_orphan_tool_message_dropped()
    print("all green")
