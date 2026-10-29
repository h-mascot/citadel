"""Incremental SSE JSON selection without retaining content events or lines."""
from __future__ import annotations

import codecs
import json
import re
from typing import Any, Callable

# First char that changes parser state inside a plain (non-captured) JSON
# string: closing quote, escape introducer, or a forbidden control char.
# Everything before it is content with no state transition, so feed() skips
# it in bulk instead of paying one Python iteration per character (V07).
_PLAIN_STRING_SCAN = re.compile(r'["\x5c\x00-\x1f]')
_LINE_TERM = re.compile(r'\r\n|\r|\n')
# V07 clean-skip scans (see _fast_scan_clean): a payload without a backslash
# provably serialises every key/string literally, so the absence of these
# literals proves no wanted path (or 'type') can occur, and the absence of a
# long atom proves the walk's repr/MAX_KEY guards cannot fire.
_USAGE_WANT_SCAN = re.compile(r'"(?:usage|usageMetadata|type)"')
_LONG_ATOM_SCAN = re.compile(r'"[^"\x5c]{62,}|\d{63,}')


class UsageSSEParser:
    """Retain only bounded usage objects and the root event type.

    JSON content strings are scanned once and discarded as they arrive. The
    deliberately conservative selected-data ceiling leaves room for decoded
    usage dictionaries, lexical state, and framing under the 64 KiB budget.
    """

    MAX_SELECTED = 2048
    MAX_DEPTH = 32
    MAX_KEY = 128
    PATHS = {('usage',), ('message', 'usage'), ('response', 'usage'), ('usageMetadata',)}

    def __init__(self, callback: Callable[[dict[str, Any]], None]):
        self.callback = callback
        self.status, self.reason = 'complete', None
        self._decoder = codecs.getincrementaldecoder('utf-8')()
        self._prefix = ''
        self._line_data = False
        self._line_event = False
        self._event_name = bytearray()
        self._line_started = False
        self._skip_space = False
        self._cr = False
        self._reset_event()
        # Event-level fast path state (survives event resets; see feed()).
        # _fast_segments None means "replay mode": buffered text is routed
        # through the per-character machine until the next event boundary.
        self._fast_segments: list[tuple[str, str]] | None = []
        self._fast_payloads: list[str] = []
        self._fast_tail: list[str] = []
        self._fast_needs_replay = False

    def _reset_event(self) -> None:
        self._stack: list[dict[str, Any]] = []
        self._root_done = False
        self._done_prefix: str | None = ''
        self._json_started = False
        self._bad = False
        self._has_data = False
        self._string = False
        self._escape = False
        self._unicode = 0
        self._token = bytearray()
        self._token_kind = ''
        self._primitive = False
        self._scalar_path: tuple[str, ...] | None = None
        self._capture: bytearray | None = None
        self._capture_path: tuple[str, ...] | None = None
        self._capture_depth = 0
        self._selected_size = 0
        self._selected: dict[str, Any] = {}

    @property
    def retained_bytes(self) -> int:
        """Conservative bound on retained observer state, excluding callback ownership."""
        fast = 0
        if self._fast_segments is not None:
            fast = (sum(len(line) + len(term) for line, term in self._fast_segments)
                    + sum(len(p) for p in self._fast_tail))
        return 4096 + len(self._token) + (len(self._capture) if self._capture is not None else 0) + self._selected_size * 12 + len(self._stack) * 512 + fast

    def _fail(self, reason: str, limited: bool = False) -> None:
        self.status, self.reason = ('limited' if limited else 'error'), reason
        self._bad = True
        self._capture = None
        self._selected.clear()
        self._stack.clear()
        self._token.clear()

    def feed(self, data: bytes) -> None:
        try:
            text = self._decoder.decode(data)
        except UnicodeDecodeError:
            self._fail('invalid_utf8')
            self._decoder.reset()
            return
        if self._fast_segments is not None:
            self._fast_feed(text)
            return
        self._feed_chars(text)

    # ------------------------------------------------------------------
    # Event-level fast path (V07): most SSE events are content chunks that
    # select nothing. Buffering each event's lines and validating it with
    # C-level json.loads plus a strict guard walk is ~10x cheaper than the
    # per-character machine. The fast path COMMITS only when it can prove
    # the machine would produce no observable effect; any doubt replays the
    # buffered text through the original machine below, so behaviour is
    # byte-identical.
    # ------------------------------------------------------------------
    _FAST_MAX_EVENT = 2048

    def _fast_armed(self) -> bool:
        return (self._fast_segments is not None and not self._bad
                and self.status == 'complete')

    def _fast_feed(self, text: str) -> None:
        """Buffer text while the fast path holds; fully self-consuming."""
        assert self._fast_segments is not None
        # Linear buffer: one pending string plus a scan position instead
        # of re-joining and re-scanning the tail per line (V07 hot path).
        # Consume lines BEFORE the oversize check: a bulk feed (>2 KiB of
        # well-framed events) must stream through the fast path, not
        # replay per-character. Only a single over-long line — or a
        # terminator-less pending tail that outgrows the cap — falls back.
        buf = self._fast_tail[0] + text if self._fast_tail else text
        pos = 0
        while True:
            m = _LINE_TERM.search(buf, pos)
            if m is None:
                self._fast_tail = [buf[pos:]]
                if len(buf) - pos > self._FAST_MAX_EVENT:
                    self._fast_replay()
                return
            line, term = buf[pos:m.start()], m.group()
            if len(line) > self._FAST_MAX_EVENT:
                self._fast_tail = [buf[pos:]]
                self._fast_replay()
                return
            pos = m.end()
            if line == '':
                # Blank line: the buffered event is complete.
                self._fast_tail = [buf[pos:]]
                self._fast_commit()
                if self._fast_segments is None:
                    # Replay consumed the event; feed the remainder in
                    # char mode and stay there until the next event end.
                    rest = self._fast_tail[0] if self._fast_tail else ''
                    self._fast_tail = []
                    if rest:
                        self._feed_chars(rest)
                    return
                continue
            self._fast_segments.append((line, term))
            if not line.startswith('data:'):
                # event:/garbage lines cannot be interpreted fast.
                self._fast_needs_replay = True
            else:
                self._fast_payloads.append(line[5:])

    def _fast_commit(self) -> None:
        segments = self._fast_segments if self._fast_segments is not None else []
        payloads = self._fast_payloads
        needs_replay = self._fast_needs_replay
        self._fast_segments, self._fast_payloads = [], []
        self._fast_needs_replay = False
        if (needs_replay or not self._fast_armed() or not segments
                or not payloads):
            self._fast_replay_all(segments)
            return
        payload = '\n'.join(payloads)
        if self._fast_scan_clean(payload):
            # Provably no observable effect: reset exactly like _end_line.
            self._reset_event()
            self._fast_segments = []
            return
        self._fast_replay_all(segments)

    def _fast_rearm(self) -> None:
        """Re-arm the fast path at an event boundary after a fallback."""
        if (self._fast_segments is None and self.status == 'complete'
                and not self._bad):
            self._fast_segments = []
            self._fast_payloads = []
            # Keep any tail bytes that belong to the next event.
            self._fast_needs_replay = False

    def _fast_replay_all(self, segments: list[tuple[str, str]]) -> None:
        text = ''.join(line + term for line, term in segments)
        self._fast_segments = None
        self._fast_payloads = []
        self._fast_needs_replay = False
        # _fast_tail intentionally preserved: _fast_feed still owns the
        # bytes that follow this event's blank line.
        if text:
            self._feed_chars(text)
        # The blank terminator still has to run through the machine.
        self._feed_chars('\n')

    def _fast_replay(self) -> None:
        # Flush mode switch without an event end; used on oversize buffers.
        buf = ''.join(self._fast_tail)
        segments = self._fast_segments
        self._fast_segments = None
        self._fast_payloads = []
        self._fast_tail = []
        text = ''.join(line + term for line, term in segments) + buf
        if text:
            self._feed_chars(text)

    def _fast_scan_clean(self, payload: str) -> bool:
        """True when the machine would observe nothing for this event."""
        if not payload:
            return False
        try:
            value = json.loads(payload)
        except ValueError:
            return False
        # V07 clean-skip: for a parsed document, no wanted literal (no path
        # collision, no 'type' key), no long atom (repr/MAX_KEY guards
        # cannot fire), and bounded container count (depth guard cannot
        # fire) prove the walk below returns True without walking it.
        # Invalid JSON still replays above.
        if ('\\' not in payload
                and _USAGE_WANT_SCAN.search(payload) is None
                and _LONG_ATOM_SCAN.search(payload) is None
                and payload.count('{') + payload.count('[') <= self.MAX_DEPTH):
            return True
        stack: list[tuple[Any, tuple[str, ...], Any]] = [(value, (), None)]
        while stack:
            node, path, key = stack.pop()
            if isinstance(node, dict):
                if len(path) > self.MAX_DEPTH:
                    return False
                for k, v in node.items():
                    if not isinstance(k, str) or len(k) > self.MAX_KEY:
                        return False
                    child = path + (k,)
                    if child in self.PATHS or child == ('type',):
                        return False
                    stack.append((v, child, k))
            elif isinstance(node, list):
                if len(path) > self.MAX_DEPTH:
                    return False
                for v in node:
                    stack.append((v, path + ('*',), None))
            elif node is not None and not isinstance(node, bool):
                text = repr(node)
                if len(text) > 64:
                    return False
        return True

    def _feed_chars(self, text: str) -> None:
        i, n = 0, len(text)
        while i < n:
            # Bulk fast path: inside a data-line JSON string that is not
            # being captured, plain content chars have no state transition.
            # (Captured strings must flow through _json_char so the
            # selection-size limit keeps firing per character.)
            if (self._line_data and not self._skip_space and self._string
                    and not self._token_kind and not self._escape
                    and not self._unicode and not self._bad
                    and self._capture is None):
                m = _PLAIN_STRING_SCAN.search(text, i)
                if m is None:
                    break
                if m.start() > i:
                    i = m.start()
                    continue
            char = text[i]
            i += 1
            if self._cr:
                self._cr = False
                if char == '\n':
                    continue
            if char in '\r\n':
                self._end_line()
                self._cr = char == '\r'
            else:
                self._line_started = True
                if self._line_data:
                    if self._skip_space:
                        self._skip_space = False
                        if char == ' ':
                            continue
                    self._json_char(char)
                elif self._line_event:
                    self._event_name.extend(char.encode('utf-8'))
                    if len(self._event_name) > self.MAX_KEY:
                        self._fail('sse_event_name_limit', True)
                        self._line_event = False
                        self._event_name.clear()
                elif len(self._prefix) < 6:
                    self._prefix += char
                    if self._prefix == 'data:':
                        self._line_data = True
                        self._skip_space = True
                        self._has_data = True
                    elif self._prefix == 'event:':
                        self._line_event = True
                    elif not any(name.startswith(self._prefix) for name in ('data:', 'event:')):
                        self._prefix = '------'

    def _end_line(self) -> None:
        if not self._line_started:
            if self._has_data:
                if not self._bad and self._root_done and not self._stack and not self._string:
                    if self._selected:
                        try:
                            self.callback(self._selected)
                        except Exception:
                            self.status, self.reason = 'error', 'usage_callback_error'
                elif not self._bad and self._json_started:
                    self.status, self.reason = 'error', 'malformed_usage_event'
            self._reset_event()
            self._fast_rearm()
        elif self._line_data:
            self._json_char('\n')
        elif self._line_event and not self._bad:
            self._selected.setdefault('type', self._event_name.decode().strip())
        self._event_name.clear()
        self._line_event = False
        self._prefix = ''
        self._line_data = False
        self._line_started = False
        self._skip_space = False

    def finish(self) -> None:
        try:
            self._decoder.decode(b'', final=True)
        except UnicodeDecodeError:
            self._fail('invalid_utf8')
        if self._fast_segments is not None and (self._fast_segments or self._fast_tail):
            # Flush a trailing event that never reached its blank line so
            # the machine (and this check) see the exact original bytes.
            text = (''.join(line + term for line, term in self._fast_segments)
                    + ''.join(self._fast_tail))
            self._fast_segments = None
            self._fast_payloads = []
            self._fast_tail = []
            self._fast_needs_replay = False
            self._feed_chars(text)
        if self._has_data and not self._bad:
            self.status, self.reason = 'error', 'unfinished_sse_event'

    def _value_path(self) -> tuple[str, ...]:
        if not self._stack:
            return ()
        frame = self._stack[-1]
        return frame['path'] + (frame['key'] if frame['kind'] == '{' else '*',)

    def _value_done(self) -> None:
        if self._stack:
            self._stack[-1]['state'] = 'comma'
        else:
            self._root_done = True

    def _save_capture(self) -> None:
        raw, path = self._capture, self._capture_path
        self._capture = None
        if raw is None or path is None:
            return
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            self._fail('malformed_usage_event')
            return
        if not isinstance(value, dict):
            self._fail('unrecognized_usage_schema')
            return
        self._selected_size += len(raw)
        self._save_value(path, value)

    def _save_value(self, path: tuple[str, ...], value: Any) -> None:
        target = self._selected
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = value

    def _json_char(self, char: str) -> None:
        if self._bad:
            return
        if self._done_prefix is not None:
            if not self._done_prefix and char.isspace():
                return
            self._json_started = True
            candidate = self._done_prefix + char
            if '[DONE]'.startswith(candidate):
                self._done_prefix = candidate
                if candidate == '[DONE]':
                    self._root_done = True
                    self._done_prefix = None
                return
            self._done_prefix = None
            for prefix_char in candidate:
                self._json_char(prefix_char)
            return
        if self._capture is not None:
            self._capture.extend(char.encode('utf-8'))
            if self._selected_size + len(self._capture) > self.MAX_SELECTED:
                self._fail('usage_selection_limit', True)
                return
        if self._string:
            if self._token_kind:
                self._token.extend(char.encode('utf-8'))
                limit = self.MAX_SELECTED - self._selected_size if self._token_kind == 'selected' else self.MAX_KEY
                if len(self._token) > limit:
                    self._fail('json_key_or_type_limit', True)
                    return
            if self._unicode:
                if char not in '0123456789abcdefABCDEF':
                    self._fail('malformed_usage_event')
                    return
                self._unicode -= 1
            elif self._escape:
                self._escape = False
                if char == 'u':
                    self._unicode = 4
                elif char not in '"\\/bfnrt':
                    self._fail('malformed_usage_event')
            elif char == '\\':
                self._escape = True
            elif char == '"':
                self._string = False
                if self._token_kind:
                    value = json.loads(self._token)
                    if self._token_kind == 'key':
                        self._stack[-1].update(key=value, state='colon')
                    else:
                        if self._token_kind == 'selected':
                            self._selected_size += len(self._token)
                            self._save_value(self._scalar_path, value)
                            self._scalar_path = None
                        else:
                            self._selected['type'] = value
                        self._value_done()
                    self._token.clear()
                    self._token_kind = ''
                else:
                    self._value_done()
            elif ord(char) < 32:
                self._fail('malformed_usage_event')
            return
        if self._primitive:
            if char not in ',]} \t\r\n':
                self._token.extend(char.encode('utf-8'))
                if len(self._token) > 64:
                    self._fail('json_scalar_limit', True)
                return
            try:
                value = json.loads(self._token)
                if self._scalar_path is not None:
                    self._selected_size += len(self._token)
                    self._save_value(self._scalar_path, value)
                    self._scalar_path = None
            except ValueError:
                self._fail('malformed_usage_event')
                return
            self._primitive = False
            self._token.clear()
            self._value_done()
        if char.isspace():
            return
        frame = self._stack[-1] if self._stack else None
        state = frame['state'] if frame else 'done' if self._root_done else 'value'
        if state in {'key', 'key_required'}:
            if char == '}' and state == 'key':
                self._close(char)
            elif char == '"':
                self._string, self._token_kind = True, 'key'
                self._token = bytearray(b'"')
            else:
                self._fail('malformed_usage_event')
        elif state == 'colon':
            if char == ':':
                frame['state'] = 'value'
            else:
                self._fail('malformed_usage_event')
        elif state == 'comma':
            if char == ',':
                frame['state'] = 'key_required' if frame['kind'] == '{' else 'value_required'
            else:
                self._close(char)
        elif state in {'value', 'value_required'}:
            if char == ']' and frame and frame['kind'] == '[' and state == 'value':
                self._close(char)
                return
            path = self._value_path()
            if char in '{[':
                if len(self._stack) >= self.MAX_DEPTH:
                    self._fail('json_depth_limit', True)
                    return
                if path in self.PATHS:
                    if char != '{':
                        self._fail('unrecognized_usage_schema')
                        return
                    self._capture = bytearray(b'{')
                    self._capture_path, self._capture_depth = path, len(self._stack)
                self._stack.append({'kind': char, 'state': 'key' if char == '{' else 'value', 'path': path, 'key': ''})
            elif char == '"':
                self._string = True
                if path in self.PATHS:
                    self._scalar_path = path
                    self._token_kind, self._token = 'selected', bytearray(b'"')
                elif path == ('type',):
                    self._token_kind, self._token = 'type', bytearray(b'"')
            elif char in '-0123456789tfn':
                self._scalar_path = path if path in self.PATHS else None
                self._primitive, self._token = True, bytearray(char.encode())
            else:
                self._fail('malformed_usage_event')
        else:
            self._fail('malformed_usage_event')

    def _close(self, char: str) -> None:
        if not self._stack or char != ('}' if self._stack[-1]['kind'] == '{' else ']'):
            self._fail('malformed_usage_event')
            return
        self._stack.pop()
        if self._capture is not None and len(self._stack) == self._capture_depth:
            self._save_capture()
        self._value_done()
