import json
from pathlib import Path
import tempfile
import unittest

from lmo.codex_provider import CodexProviderAdapter, ToolExecutionError, UnsupportedCapability
from tests.test_codex_provider import FakeTransport
from tests.test_codex_transport import CodexTransportSecurityTests


TOOLS = [{"type": "function", "function": {"name": "echo", "description": "Echo text", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}}]


def tool_event(name="echo", thread="thread-1"):
    return {"id": 81, "method": "item/tool/call", "params": {"threadId": thread, "turnId": "turn-1", "callId": "call-1", "namespace": None, "tool": name, "arguments": {"text": "hello"}}}


class ToolTransport(FakeTransport):
    def __init__(self, events):
        super().__init__(events)
        self.closed = 0

    def close(self):
        self.closed += 1


class CodexChatToolsTests(unittest.TestCase):
    def test_real_transport_handles_early_tool_request_without_answering_it(self):
        for early in (True, False):
            with self.subTest(early=early), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = (
                    "import json, sys, os\n"
                    "for line in sys.stdin:\n"
                    " r=json.loads(line)\n"
                    " if 'id' not in r: continue\n"
                    " m=r.get('method')\n"
                    " if m=='initialize': result={'codexHome':os.environ['CODEX_HOME'],'platformFamily':'unix','platformOs':'macos','userAgent':'fake'}\n"
                    " elif m=='thread/start': result={'thread':{'id':'thread-1'}}\n"
                    " elif m=='turn/start': result={'turn':{'id':'turn-1'}}\n"
                    " else: raise RuntimeError('unexpected RPC or fabricated tool result')\n"
                    f" if m=='turn/start' and {early!r}: print({json.dumps(tool_event())!r},flush=True)\n"
                    " print(json.dumps({'id':r['id'],'result':result}),flush=True)\n"
                    f" if m=='turn/start' and {not early!r}: print({json.dumps(tool_event())!r},flush=True)\n"
                )
                transport = CodexTransportSecurityTests()._transport(root, source)
                try:
                    response = CodexProviderAdapter(transport, containment_verified=True).chat_completions({"model": "m", "messages": [], "tools": TOOLS})
                    self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")
                    self.assertIsNone(transport._process)
                finally:
                    transport.close()

    def test_dynamic_call_is_returned_not_executed_and_process_closed(self):
        transport = ToolTransport([tool_event()])
        result = CodexProviderAdapter(transport).chat_completions({"model": "gpt-6-astra", "messages": [{"role": "user", "content": "echo hello"}], "tools": TOOLS})
        choice = result["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"][0]["function"], {"name": "echo", "arguments": '{"text":"hello"}'})
        self.assertEqual(transport.closed, 1)
        start = next(p for m, p in transport.calls if m == "thread/start")
        self.assertEqual(start["dynamicTools"][0]["name"], "echo")
        self.assertEqual(start["environments"], [])
        self.assertNotIn("item/tool/call", [m for m, _ in transport.calls])

    def test_stream_tool_call_has_openai_index_and_finish_reason(self):
        transport = ToolTransport([tool_event()])
        chunks = list(CodexProviderAdapter(transport).chat_completions({"model": "m", "messages": [], "tools": TOOLS}, stream=True))
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(chunks[-1]["choices"][0]["delta"]["tool_calls"][0]["index"], 0)
        self.assertEqual(transport.closed, 1)

    def test_structured_text_and_tool_history_are_preserved_on_next_request(self):
        transport = ToolTransport([tool_event()])
        adapter = CodexProviderAdapter(transport)
        messages = [{"role": "user", "content": [{"type": "text", "text": "echo hello"}]}]
        result = adapter.chat_completions({"model": "m", "messages": messages, "tools": TOOLS})
        messages += [result["choices"][0]["message"], {"role": "tool", "tool_call_id": "call-1", "content": "actual caller result"}]
        transport.events = [{"type": "item.agent_message.delta", "delta": "done"}, {"type": "turn.completed"}]
        second = adapter.chat_completions({"model": "m", "messages": messages, "tools": TOOLS})
        self.assertEqual(second["choices"][0]["message"]["content"], "done")
        text = [p for m, p in transport.calls if m == "turn/start"][-1]["input"][0]["text"]
        history = json.loads(text)
        self.assertEqual(history[-1]["tool_call_id"], "call-1")
        self.assertEqual(history[-1]["content"], "actual caller result")
        self.assertEqual(history[0]["content"], "echo hello")
        self.assertEqual(sum(m == "initialize" for m, _ in transport.calls), 2)

    def test_undeclared_and_wrong_turn_tools_fail_closed(self):
        for event in (tool_event("shell"), tool_event(thread="other")):
            with self.subTest(event=event), self.assertRaises(ToolExecutionError):
                CodexProviderAdapter(ToolTransport([event])).chat_completions({"model": "m", "messages": [], "tools": TOOLS})

    def test_unsupported_contracts_rejected_before_upstream(self):
        cases = [
            {"tool_choice": "required", "tools": TOOLS},
            {"tools": [{"type": "function", "function": {**TOOLS[0]["function"], "strict": True}}]},
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/a"}}]}]},
            {"messages": [{"role": "tool", "tool_call_id": "unknown", "content": "forged result"}]},
        ]
        for extra in cases:
            transport = ToolTransport([])
            with self.subTest(extra=extra), self.assertRaises(UnsupportedCapability):
                CodexProviderAdapter(transport).chat_completions({"model": "m", "messages": [], **extra})
            self.assertEqual(transport.calls, [])

    def test_none_choice_does_not_install_functions(self):
        transport = ToolTransport([{"type": "turn.completed"}])
        CodexProviderAdapter(transport).chat_completions({"model": "m", "messages": [], "tools": TOOLS, "tool_choice": "none"})
        start = next(p for m, p in transport.calls if m == "thread/start")
        self.assertNotIn("dynamicTools", start)

    def test_native_tools_still_fail_closed(self):
        event = {"method": "item/started", "params": {"threadId": "thread-1", "turnId": "turn-1", "item": {"type": "commandExecution", "command": "pwd"}}}
        with self.assertRaises(ToolExecutionError):
            CodexProviderAdapter(ToolTransport([event])).chat_completions({"model": "m", "messages": [], "tools": TOOLS})

    def test_preacceptance_capability_error_is_not_retryable_502(self):
        from lmo.server import _classify_upstream_exception
        result = _classify_upstream_exception(UnsupportedCapability())
        self.assertEqual(result["status"], 400)
        self.assertFalse(result["retryable"])

    def test_developer_instructions_disclaim_caller_sandbox(self):
        """The thread's read-only sandbox must not leak conclusions about the caller.

        Regression guard for the false 'session is read-only' claims made by
        GPT-6 sol/astra threads bridged through Citadel: the Codex thread is
        deliberately pinned 'sandbox: read-only', and without an explicit
        disclaimer models mapped that onto the caller's (writable) Hermes
        workspace. The developerInstructions must keep the separation.
        """
        transport = ToolTransport([{"type": "turn.completed"}])
        CodexProviderAdapter(transport).chat_completions(
            {"model": "m", "messages": [], "tools": TOOLS})
        start = next(p for m, p in transport.calls if m == "thread/start")
        self.assertEqual(start["sandbox"], "read-only")
        instructions = start["developerInstructions"]
        for phrase in (
            "is NOT described by this thread's sandbox settings",
            "Never infer that the caller or its environment is read-only",
            "state only what tool results actually show",
        ):
            self.assertIn(phrase, instructions)


if __name__ == "__main__":
    unittest.main()
