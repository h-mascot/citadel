"""Bounded, observation-only protocol evidence for streamed response bodies.

No body or full event is retained. The JSON tokenizer keeps only short keys and
terminal scalar fields; content strings are scanned and discarded incrementally.
+ Bulk skip of plain string content keeps the parser byte-identical while
  avoiding one Python iteration per character (wave-1 first-byte budget).
"""
import codecs
import json
import re
from typing import Any

_PLAIN_STRING_SCAN = re.compile(r'["\x5c\x00-\x1f]')
_LINE_TERM = re.compile(r'\r\n|\r|\n')
# V07 clean-skip scans (see _fast_collect): a payload without a backslash
# serialises every key literally, so no wanted leaf literal proves the walk
# collects nothing (values, including nulls, are collected only at wanted
# paths whose leaf key must appear literally), and no long atom proves the
# repr/MAX_TOKEN guards cannot fire.
_WANT_LEAF_SCAN = re.compile(r'"(?:type|status|error|reason|finishReason|finish_reason)"')
_LONG_ATOM_SCAN = re.compile(r'"[^"\x5c]{62,}|\d{63,}')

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
        # Event-level fast path state (see feed()); None = replay mode.
        self._fast_segments: list[tuple[str, str]] | None = []
        self._fast_tail: list[str] = []
        self._fast_needs_replay = False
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
            self._fast_rearm()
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
                    # Preserve all valid prefix evidence before invalid UTF-8.
                    if self._fast_segments is not None:
                        self._fast_flush()
                    for char in error.object[:error.start].decode("utf-8"):
                        self._char(char)
                    raise
                if self._fast_segments is not None:
                    self._fast_feed(decoded)
                else:
                    self._feed_chars(decoded)
        except OverflowError:
            self._degrade("limited", "observer_state_limit")
        except Exception:
            self._degrade("degraded", "parser_error")

    # ------------------------------------------------------------------
    # Event-level fast path (V07): most SSE events are content chunks that
    # select nothing. Buffer each event's lines and validate with C-level
    # json.loads plus a strict guard walk; commit only when the per-char
    # machine provably observes nothing, else replay the buffered text
    # through it unchanged. Behaviour stays byte-identical.
    # ------------------------------------------------------------------
    _FAST_MAX_EVENT = 2048
    _FAST_WANTS = frozenset({("type",), ("status",), ("error",), ("response", "status"), ("response", "incomplete_details", "reason"), ("candidates", "*", "finishReason"), ("choices", "*", "finish_reason")})

    def _fast_armed(self):
        return self._fast_segments is not None and self.status == "complete"

    def _fast_feed(self, text):
        assert self._fast_segments is not None
        # Linear buffer: one pending string plus a scan position instead of
        # re-joining and re-scanning the tail per line (V07 hot path).
        # Consume lines BEFORE the oversize check: a bulk feed (>2 KiB of
        # well-framed events) must stream through the fast path, not replay
        # per-character. Only a single over-long line — or a terminator-less
        # pending tail that outgrows the cap — falls back to the machine.
        buf = self._fast_tail[0] + text if self._fast_tail else text
        pos = 0
        while True:
            match = _LINE_TERM.search(buf, pos)
            if match is None:
                self._fast_tail = [buf[pos:]]
                if len(buf) - pos > self._FAST_MAX_EVENT:
                    self._fast_flush()
                return
            line, term = buf[pos:match.start()], match.group()
            if len(line) > self._FAST_MAX_EVENT:
                self._fast_tail = [buf[pos:]]
                self._fast_flush()
                return
            pos = match.end()
            if line == "":
                self._fast_tail = [buf[pos:]]
                self._fast_commit()
                if self._fast_segments is None:
                    rest = self._fast_tail[0] if self._fast_tail else ""
                    self._fast_tail = []
                    if rest:
                        self._feed_chars(rest)
                    return
                continue
            self._fast_segments.append((line, term))
            if not line.startswith("data:"):
                self._fast_needs_replay = True

    def _fast_commit(self):
        segments = self._fast_segments if self._fast_segments is not None else []
        needs_replay = self._fast_needs_replay
        self._fast_segments = []
        self._fast_needs_replay = False
        if needs_replay or not self._fast_armed() or not segments:
            self._fast_replay(segments)
            return
        payloads = [line[5:] for line, _ in segments if line.startswith("data:")]
        payload = "\n".join(payloads)
        fields = self._fast_collect(payload)
        if fields is not None:
            # Equivalent to self._fields(self.parser.finish()): clear the
            # event exactly like _end_event() would.
            self._fields(fields)
            self.parser = None
            self.data_prefix = ""
            self.event_data = False
            return
        self._fast_replay(segments)

    def _fast_replay(self, segments):
        text = "".join(line + term for line, term in segments)
        self._fast_segments = None
        self._fast_needs_replay = False
        # _fast_tail stays owned by _fast_feed (post-event remainder).
        if text:
            self._feed_chars(text)
        # The blank terminator still has to run through the machine.
        self._feed_chars("\n")

    def _fast_flush(self):
        buf = "".join(self._fast_tail)
        segments = self._fast_segments if self._fast_segments is not None else []
        self._fast_segments = None
        self._fast_tail = []
        self._fast_needs_replay = False
        text = "".join(line + term for line, term in segments) + buf
        if text:
            self._feed_chars(text)

    def _fast_rearm(self):
        if (self._fast_segments is None and self.status == "complete"
                and self.snapshot is None):
            self._fast_segments = []
            self._fast_needs_replay = False

    def _fast_scan_clean(self, payload):
        """True when the per-char machine would observe nothing."""
        return self._fast_collect(payload) == {}

    class _FastReplay(Exception):
        """Internal: a guard tripped; replay the event through the machine."""

    def _fast_collect(self, payload):
        """Collect wanted fields exactly like _JSONFields, or None to replay.

        Walks the parsed document in source order replicating the machine's
        selection (per-path ordered distinct values, 8-value cap), its token
        and depth limits, and its string-keeping rules. Any case the walk
        cannot decide exactly raises _FastReplay and the event replays
        through the per-character machine unchanged.
        """
        if not payload:
            return None
        try:
            value = json.loads(payload)
        except ValueError:
            return None
        # V07 clean-skip: for a parsed object, no wanted leaf literal (so no
        # value, including null, is collected), no long atom (repr/MAX_TOKEN
        # guards cannot fire), and a bounded container count (depth guard
        # cannot fire) prove the recursive walk returns {} exactly. Invalid
        # JSON still replays above (e.g. the [DONE] sentinel is machine
        # evidence).
        if ('\\' not in payload
                and _WANT_LEAF_SCAN.search(payload) is None
                and _LONG_ATOM_SCAN.search(payload) is None
                and payload.count('{') + payload.count('[') <= MAX_DEPTH):
            return {}
        fields: dict[tuple[str, ...], list[Any]] = {}
        try:
            self._fast_walk(value, (), fields)
        except self._FastReplay:
            return None
        except RecursionError:
            return None
        return fields

    def _fast_walk(self, node, path, fields):
        if isinstance(node, dict):
            if len(path) > MAX_DEPTH:
                raise self._FastReplay()
            for key, child in node.items():
                if not isinstance(key, str) or len(key) > MAX_TOKEN:
                    raise self._FastReplay()
                child_path = path + (key,)
                if isinstance(child, (dict, list)) and child_path in self._FAST_WANTS:
                    # A non-scalar at a wanted path (e.g. a top-level error
                    # object) is terminal evidence for the machine; the walk
                    # only replicates scalar collection, so replay exactly.
                    raise self._FastReplay()
                self._fast_walk(child, child_path, fields)
        elif isinstance(node, list):
            if len(path) > MAX_DEPTH:
                raise self._FastReplay()
            for child in node:
                self._fast_walk(child, path + ("*",), fields)
        elif isinstance(node, str):
            if path in self._FAST_WANTS:
                # Kept strings must stay under MAX_TOKEN in their RAW
                # escaped form; only plain ASCII guarantees that bound.
                # Non-wanted strings are discarded by the machine with no
                # length rule, so they never need a guard.
                if (len(node) > 96 or not node.isascii()
                        or '"' in node or "\\" in node):
                    raise self._FastReplay()
                self._fast_scalar(node, path, fields)
        elif node is not None and not isinstance(node, bool):
            if len(repr(node)) > 64:
                # Long/odd atoms: the machine enforces its token limit on
                # the raw source text; replay decides exactly.
                raise self._FastReplay()
            self._fast_scalar(node, path, fields)
        else:
            # None / booleans are always representable atoms.
            self._fast_scalar(node, path, fields)

    def _fast_scalar(self, value, path, fields):
        if path in self._FAST_WANTS:
            values = fields.setdefault(path, [])
            if value not in values:
                if len(values) >= 8:
                    raise self._FastReplay()
                values.append(value)

    def _feed_chars(self, decoded):
        i = 0
        while i < len(decoded):
            # The observer only selects short terminal fields. Plain
            # content inside a JSON string cannot alter its state, so
            # skip it in C-level regex search rather than Python loops.
            if (self.line_mode == "data" and self.parser is not None
                    and self.parser.lex == "string"
                    and not self.parser.keep and not self.parser.escape
                    and not self.parser.unicode_remaining):
                match = _PLAIN_STRING_SCAN.search(decoded, i)
                if match is None:
                    break
                i = match.start()
            self._char(decoded[i])
            i += 1

    def finish(self, reason="eof"):
        if self.snapshot is not None:
            return dict(self.snapshot)
        if self._fast_segments is not None and (self._fast_segments or self._fast_tail):
            # A trailing event never reached its blank line; replay it so
            # partial-frame detection sees the exact machine state. The
            # replay follows feed()'s error semantics.
            try:
                self._fast_flush()
            except OverflowError:
                self._degrade("limited", "observer_state_limit")
            except Exception:
                self._degrade("degraded", "parser_error")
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
