"""Bounded direct app-server tool round trip; no external tool execution."""
import json
import sys

from lmo.config import load_config
from lmo.codex_runtime import create_codex_runtime


def main():
    runtime = create_codex_runtime(load_config(sys.argv[1]))
    try:
        adapter = runtime.route_adapters["openai-codex/gpt-6-astra"]
        tools = [{"type": "function", "function": {"name": "read_test_receipt", "description": "Get the test receipt. You must call this to learn the receipt value.", "parameters": {"type": "object", "properties": {}}}}]
        messages = [{"role": "user", "content": [{"type": "text", "text": "Call read_test_receipt now. Once its result is supplied, reply with only that exact receipt. Do not invent it."}]}]
        response = adapter.chat_completions({"model": "gpt-6-astra", "messages": messages, "tools": tools, "reasoning_effort": "medium"})
        choice = response["choices"][0]
        assert choice["finish_reason"] == "tool_calls", response
        call = choice["message"]["tool_calls"][0]
        assert call["function"]["name"] == "read_test_receipt", call
        assert json.loads(call["function"]["arguments"]) == {}, call
        print(json.dumps({"phase": "tool_call", "model": response["model"], "name": call["function"]["name"]}), flush=True)
        receipt = "ASTRA_TOOL_ROUNDTRIP_7C92_OK"
        messages += [choice["message"], {"role": "tool", "tool_call_id": call["id"], "content": receipt}]
        chunks = list(adapter.chat_completions({"model": "gpt-6-astra", "messages": messages, "tools": tools, "reasoning_effort": "medium"}, stream=True))
        content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        assert receipt in content, chunks
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop", chunks
        print(json.dumps({"phase": "tool_result", "model": "gpt-6-astra", "receipt": content, "stream": True}), flush=True)
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
