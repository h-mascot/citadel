"""Bounded, observation-only protocol evidence for streamed response bodies.

No body or full event is retained. The JSON tokenizer keeps only short keys and
terminal scalar fields; content strings are scanned and discarded incrementally.
"""
import codecs
import json

ADAPTERS = frozenset({"openai-chat-v1", "openai-responses-v1", "anthropic-messages-v1", "google-generate-content-v1", "unknown-v1", "codex-generated-chat-v1"})
MAX_DEPTH = 32
MAX_TOKEN = 128


def select_adapter(protocol_shape):
    aliases = {"openai_chat": "openai-chat-v1", "openai-chat": "openai-chat-v1", "openai_responses": "openai-responses-v1", "responses": "openai-responses-v1", "anthropic": "anthropic-messages-v1", "google": "google-generate-content-v1"}
    return protocol_shape if protocol_shape in ADAPTERS else aliases.get(protocol_shape, "unknown-v1")


class _JSONFields:
    """Streaming JSON grammar with selected scalar extraction, not event buffering."""
    def __init__(self):
        self.stack = []
        self.root_done = False
        self.lex = None
        self.token = ""
        self.escape = False
        self.unicode_remaining = 0
        self.string_key = False
        self.keep = False
        self.fields = {}

    def _path(self):
        return tuple(frame[2] if frame[0] == "object" else "*" for frame in self.stack)

    def _wants(self):
        path = self._path()
        return path in {("type",), ("status",), ("error",), ("response", "status"), ("response", "incomplete_details", "reason"), ("candidates", "*", "finishReason"), ("choices", "*", "finish_reason")}

    def _value(self):
        if not self.stack:
            if self.root_done:
                raise ValueError("multiple_json_values")
            self.root_done = True
            return
        frame = self.stack[-1]
        if frame[1] not in {"value", "first_value"}:
            raise ValueError("invalid_json")
        frame[1] = "comma"

    def _scalar(self, value):
        if self._wants():
            path = self._path()
            values = self.fields.setdefault(path, [])
            if value not in values:
                if len(values) >= 8:
                    raise OverflowError("selected_fields_limit")
                values.append(value)
        self._value()

    def feed(self, char):
        if self.lex == "string":
            if self.keep:
                self.token += char
                if len(self.token) > MAX_TOKEN:
                    raise OverflowError("selected_token_limit")
            if self.unicode_remaining:
                if char not in "0123456789abcdefABCDEF":
                    raise ValueError("invalid_json_escape")
                self.unicode_remaining -= 1
            elif self.escape:
                if char == "u":
                    self.unicode_remaining = 4
                elif char not in '\"\\/bfnrt':
                    raise ValueError("invalid_json_escape")
                self.escape = False
            elif char == "\\":
                self.escape = True
            elif char == '"':
                if self.keep:
                    value = json.loads('"' + self.token)
                else:
                    value = None
                self.lex = None
                if self.string_key:
                    self.stack[-1][2] = value
                    self.stack[-1][1] = "colon"
                else:
                    self._scalar(value)
            elif ord(char) < 32:
                raise ValueError("invalid_json_string")
            return
        if self.lex == "atom":
            if char not in " \t\r\n,]}":
                self.token += char
                if len(self.token) > MAX_TOKEN:
                    raise OverflowError("token_limit")
                return
            self.lex = None
            self._scalar(json.loads(self.token))
        if char.isspace():
            return
        frame = self.stack[-1] if self.stack else None
        state = frame[1] if frame else "value"
        if char in "}]":
            kind = "object" if char == "}" else "array"
            if not frame or frame[0] != kind or state not in {"first_key", "first_value", "comma"}:
                raise ValueError("invalid_json_close")
            self.stack.pop()
            self._value()
        elif char == ",":
            if not frame or state != "comma":
                raise ValueError("invalid_json_comma")
            frame[1] = "key" if frame[0] == "object" else "value"
        elif char == ":":
            if not frame or state != "colon":
                raise ValueError("invalid_json_colon")
            frame[1] = "value"
        elif char == '"':
            self.string_key = state in {"key", "first_key"}
            if not self.string_key and state not in {"value", "first_value"}:
                raise ValueError("invalid_json_string")
            self.keep = self.string_key or self._wants()
            self.token = ""
            self.escape = False
            self.lex = "string"
        elif char in "{[":
            if state not in {"value", "first_value"}:
                raise ValueError("invalid_json_container")
            if self._path() == ("error",):
                self.fields[("error",)] = [True]
            if len(self.stack) >= MAX_DEPTH:
                raise OverflowError("nesting_limit")
            self.stack.append(["object", "first_key", None] if char == "{" else ["array", "first_value", None])
        else:
            if state not in {"value", "first_value"}:
                raise ValueError("invalid_json_value")
            self.lex = "atom"
            self.token = char

    def finish(self):
        if self.lex == "atom":
            self.feed(" ")
        if self.lex or self.stack or not self.root_done:
            raise ValueError("partial_json")
        return self.fields


class StreamObserver:
    """Consume copies of bytes and seal one independent upstream observation.

    Callers own delivery causality and must pass ``client_closed`` only for a
    verified disconnect. ``finish`` is idempotent and returns defensive copies.
    """
    def __init__(self, adapter):
        self.adapter = select_adapter(adapter)
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.terminal = None
        self.terminal_reason = None
        self.conflict = False
        self.status = "complete"
        self.reason = None
        self.parser = None
        self.data_prefix = ""
        self.event_data = False
        self.line_prefix = ""
        self.line_mode = None
        self.line_nonempty = False
        self.skip_space = False
        self.pending_cr = False
        self.snapshot = None
        if self.adapter == "unknown-v1":
            self._degrade("unsupported", "unsupported_protocol")

    def _degrade(self, status, reason):
        if self.status == "complete":
            self.status, self.reason = status, reason

    def _terminal(self, kind):
        if self.terminal is None:
            self.terminal = kind
        elif self.terminal != kind:
            self.conflict = True

    def _fields(self, fields):
        # Repeated selected fields (including different candidates) retain every
        # bounded distinct value, so conflicting evidence cannot be overwritten.
        for path, values in fields.items():
            if isinstance(values, list):
                for value in values:
                    self._fields({path: value})
                return self._fields({key: value for key, value in fields.items() if key != path})
        detail = fields.get(("response", "incomplete_details", "reason"))
        if detail in {"max_output_tokens", "content_filter"}:
            self.terminal_reason = "provider_" + detail
        kind = fields.get(("type",))
        if fields.get(("error",)):
            self._terminal("failed")
        if self.adapter == "openai-responses-v1":
            mapping = {"response.completed": "completed", "response.failed": "failed", "response.incomplete": "incomplete", "error": "failed"}
            if kind in mapping:
                self._terminal(mapping[kind])
        elif self.adapter == "codex-generated-chat-v1":
            if fields.get(("choices", "*", "finish_reason")) in {"stop", "tool_calls"}:
                self._terminal("completed")
        elif self.adapter == "anthropic-messages-v1":
            if kind in {"message_stop", "error"}:
                self._terminal("completed" if kind == "message_stop" else "failed")
        elif self.adapter == "google-generate-content-v1":
            finish = fields.get(("candidates", "*", "finishReason"))
            if finish:
                if finish in {"MAX_TOKENS", "SAFETY", "RECITATION", "OTHER", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "MALFORMED_FUNCTION_CALL"}:
                    self.terminal_reason = "provider_" + finish.lower()
                self._terminal("completed" if finish == "STOP" else "incomplete")

    def event(self, event):
        if self.snapshot is not None:
            return
        try:
            fields = {(key,): event[key] for key in ("type", "status", "error") if key in event}
            detail = event.get("response", {}).get("incomplete_details") or {}
            if "reason" in detail:
                fields[("response", "incomplete_details", "reason")] = detail["reason"]
            for choice in event.get("choices", []):
                if "finish_reason" in choice:
                    fields[("choices", "*", "finish_reason")] = choice["finish_reason"]
            for candidate in event.get("candidates", []):
                if "finishReason" in candidate:
                    self._fields({("candidates", "*", "finishReason"): candidate["finishReason"]})
            self._fields(fields)
        except Exception:
            self._degrade("degraded", "parser_error")

    def _data(self, char):
        if self.parser is None:
            self.data_prefix += char
            if len(self.data_prefix) <= 6 and "[DONE]".startswith(self.data_prefix):
                return
            self.parser = _JSONFields()
            prefix, self.data_prefix = self.data_prefix, ""
            for item in prefix:
                self.parser.feed(item)
        else:
            self.parser.feed(char)

    def _end_event(self):
        if self.event_data:
            if self.data_prefix == "[DONE]":
                if self.adapter == "openai-chat-v1":
                    self._terminal("completed")
            elif self.parser is not None:
                self._fields(self.parser.finish())
            elif self.data_prefix.strip():
                raise ValueError("invalid_event")
        self.parser = None
        self.data_prefix = ""
        self.event_data = False

    def _line_end(self):
        if not self.line_nonempty:
            self._end_event()
        self.line_prefix = ""
        self.line_mode = None
        self.line_nonempty = False
        self.skip_space = False

    def _char(self, char):
        if self.pending_cr:
            self.pending_cr = False
            if char == "\n":
                return
        if char in "\r\n":
            self._line_end()
            self.pending_cr = char == "\r"
            return
        self.line_nonempty = True
        if self.line_mode == "ignore":
            return
        if self.line_mode == "data":
            if self.skip_space:
                self.skip_space = False
                if char == " ":
                    return
            self._data(char)
            return
        self.line_prefix += char
        if self.line_prefix == "data:":
            if self.event_data:
                self._data("\n")
            self.event_data = True
            self.line_mode = "data"
            self.skip_space = True
        elif not "data:".startswith(self.line_prefix):
            self.line_mode = "ignore"
            self.line_prefix = ""

    def feed(self, data):
        if self.snapshot is not None or self.status != "complete":
            return
        try:
            for offset in range(0, len(data), 4096):
                try:
                    decoded = self.decoder.decode(data[offset:offset + 4096])
                except UnicodeDecodeError as error:
                    # IncrementalDecoder reports its buffered bytes together with
                    # this slice. Preserve all valid prefix evidence before the
                    # invalid sequence, just as an earlier feed call would.
                    for char in error.object[:error.start].decode("utf-8"):
                        self._char(char)
                    raise
                for char in decoded:
                    self._char(char)
        except OverflowError:
            self._degrade("limited", "observer_state_limit")
        except Exception:
            self._degrade("degraded", "parser_error")

    def finish(self, reason="eof"):
        if self.snapshot is not None:
            return dict(self.snapshot)
        partial = self.event_data or self.line_mode == "data"
        if self.status == "complete":
            try:
                self.decoder.decode(b"", final=True)
            except UnicodeError:
                partial = True
        if reason == "upstream_error":
            outcome = "upstream_error"
        elif reason == "client_closed":
            outcome = "client_closed"
        elif reason != "eof":
            outcome = "incomplete"
        elif self.conflict:
            outcome, reason = "incomplete", "conflicting_terminal_events"
        elif self.status != "complete":
            outcome = "incomplete"
        elif partial:
            outcome, reason = "truncated", "partial_frame"
        elif self.terminal:
            outcome = self.terminal
            if outcome == "incomplete":
                reason = self.terminal_reason or "provider_incomplete"
        else:
            outcome, reason = "truncated", "missing_terminal_event"
        self.snapshot = dict(upstream_stream_outcome=outcome, provider_terminal_kind=self.terminal, upstream_termination_reason=reason, observation_status=self.status, observation_reason=self.reason)
        return dict(self.snapshot)
