"""Stateless Chat Completions input contract for the Codex tool bridge.

Caller tools execute outside Citadel. History is reconstructed from the caller's
complete transcript, not resumed from an app-server session or hidden tool state.
"""

from collections.abc import Mapping
import json
import re
from typing import Any


def _name(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("invalid function name")
    return value


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if not isinstance(part, Mapping) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                raise ValueError("only text content parts are supported")
            parts.append(part["text"])
        return "".join(parts)
    raise ValueError("invalid message content")


def dynamic_tools(request: Mapping[str, Any]) -> list[dict[str, Any]]:
    if any(request.get(key) for key in ("functions", "tool_calls", "tool_result_messages", "tool_result_items")):
        raise ValueError("legacy tool contracts are unsupported")
    choice = request.get("tool_choice", "auto")
    if choice not in (None, "auto", "none"):
        raise ValueError("forced tool choice is unsupported")
    raw = request.get("tools") or []
    if not isinstance(raw, list) or len(raw) > 128:
        raise ValueError("invalid tools")
    result = []
    names = set()
    for tool in raw:
        if not isinstance(tool, Mapping) or tool.get("type") != "function":
            raise ValueError("only function tools are supported")
        function = tool.get("function")
        if not isinstance(function, Mapping) or function.get("strict") not in (None, False):
            raise ValueError("strict tool contracts are unsupported")
        name = _name(function.get("name"))
        schema = function.get("parameters", {"type": "object", "properties": {}})
        description = function.get("description", "")
        if name in names or not isinstance(schema, Mapping) or schema.get("type") != "object" or not isinstance(description, str):
            raise ValueError("invalid function declaration")
        names.add(name)
        result.append({"type": "function", "name": name, "description": description, "inputSchema": dict(schema), "deferLoading": False})
    return [] if choice == "none" else result


def messages_input(request: Mapping[str, Any]) -> list[dict[str, str]]:
    raw_input = request.get("input")
    if isinstance(raw_input, str) and not request.get("messages"):
        return [{"type": "text", "text": raw_input}]
    if raw_input is not None:
        raise ValueError("use Chat Completions messages")
    raw = request.get("messages", [])
    if not isinstance(raw, (list, tuple)):
        raise ValueError("invalid messages")
    messages = []
    pending: set[str] = set()
    seen: set[str] = set()
    structured = bool(request.get("tools"))
    for message in raw:
        if not isinstance(message, Mapping) or message.get("role") not in {"system", "developer", "user", "assistant", "tool"}:
            raise ValueError("invalid role")
        role = message["role"]
        calls = message.get("tool_calls")
        content = message.get("content")
        normalized: dict[str, Any] = {"role": role, "content": None if role == "assistant" and calls and content is None else _text(content)}
        structured |= not isinstance(content, str)
        if pending and role != "tool":
            raise ValueError("missing tool results")
        if calls:
            structured = True
            if role != "assistant" or not isinstance(calls, list) or len(calls) > 128:
                raise ValueError("invalid tool calls")
            normalized["tool_calls"] = []
            for call in calls:
                if not isinstance(call, Mapping) or call.get("type") != "function":
                    raise ValueError("invalid tool call")
                call_id = call.get("id")
                function = call.get("function")
                if not isinstance(call_id, str) or not call_id or len(call_id) > 256 or call_id in seen or not isinstance(function, Mapping):
                    raise ValueError("invalid call identity")
                name = _name(function.get("name"))
                arguments = function.get("arguments")
                if not isinstance(arguments, str) or not isinstance(json.loads(arguments), dict):
                    raise ValueError("invalid tool arguments")
                seen.add(call_id)
                pending.add(call_id)
                normalized["tool_calls"].append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
        if role == "tool":
            structured = True
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise ValueError("unmatched tool result")
            pending.remove(call_id)
            normalized["tool_call_id"] = call_id
        messages.append(normalized)
    if pending:
        raise ValueError("missing tool results")
    # Preserve the legacy plain-text input contract for existing tool-free
    # callers. Tool histories use JSON so role/content delimiters cannot collide.
    text = json.dumps(messages, ensure_ascii=False, separators=(",", ":")) if structured else "\n".join(f"{m['role']}: {m['content']}" for m in messages)
    return [{"type": "text", "text": text}]
