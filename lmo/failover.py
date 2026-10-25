"""Pure route and request-capability evaluation for intelligent failover.

This module only constructs immutable plans, capability summaries, and static
compatibility decisions.  It never dispatches requests or owns runtime policy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from math import isfinite
from numbers import Real
import re
from types import MappingProxyType
from typing import Any

from .config import FailoverBackoff, FailoverCandidate, FailoverPolicy, ModelAlias


_API_KINDS = frozenset({"chat_completions", "responses"})
_GLM53_ALLOWED_ROLES = frozenset({"assistant", "system", "user"})
_GLM53_ALLOWED_SAMPLING_PARAMETERS = frozenset({
    "max_tokens",
    "stop",
    "temperature",
    "top_p",
})
_N_PARAMETER_STATES = frozenset({"absent", "one", "unsupported"})
_CHAT_CONTENT_STATES = frozenset({"string_only", "structured", "no_usable"})
_FAILURE_DOMAIN_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_COMPATIBILITY_REASONS = frozenset({
    "api_unsupported",
    "capability_unsupported",
    "compatible",
})
_CAPABILITY_PROFILE_NAMES = frozenset({"exact_passthrough", "glm53_flash"})

_KNOWN_ROLES = frozenset({
    "assistant",
    "developer",
    "function",
    "system",
    "tool",
    "user",
})
_CHAT_MESSAGE_ALLOWED_KEYS = frozenset({
    "audio",
    "content",
    "function_call",
    "name",
    "refusal",
    "role",
    "tool_call_id",
    "tool_calls",
})
_CHAT_CONTENT_PART_ALLOWED_KEYS = frozenset({
    "audio",
    "audio_url",
    "base64",
    "data",
    "file_id",
    "format",
    "image_url",
    "input_audio",
    "input_file",
    "input_image",
    "input_text",
    "input_video",
    "output_audio",
    "output_file",
    "output_image",
    "output_text",
    "output_video",
    "refusal",
    "text",
    "type",
    "url",
})
_TEXT_CONTENT_PART_TYPES = frozenset({"input_text", "output_text", "refusal", "text"})
_CONTENT_PART_TYPES = frozenset({
    "audio",
    "audio_url",
    "file",
    "image",
    "image_url",
    "input_audio",
    "input_file",
    "input_image",
    "input_text",
    "input_video",
    "output_audio",
    "output_file",
    "output_image",
    "output_text",
    "output_video",
    "refusal",
    "text",
    "video",
})
_RESPONSE_ITEM_TYPES = frozenset({
    "function",
    "item_reference",
    "message",
    "reasoning",
}) | _CONTENT_PART_TYPES
_FUNCTION_CALL_ITEM_TYPES = frozenset({
    "computer_call",
    "custom_tool_call",
    "file_search_call",
    "function_call",
    "mcp_call",
    "tool_call",
    "web_search_call",
})
_TOOL_RESULT_ITEM_TYPES = frozenset({
    "computer_call_output",
    "custom_tool_call_output",
    "function_call_output",
    "mcp_call_output",
    "tool_output",
    "tool_result",
})
_SAMPLING_PARAMETER_NAMES = frozenset({
    "best_of",
    "frequency_penalty",
    "length_penalty",
    "logit_bias",
    "max_completion_tokens",
    "max_output_tokens",
    "max_tokens",
    "min_p",
    "n",
    "presence_penalty",
    "repetition_penalty",
    "seed",
    "stop",
    "temperature",
    "top_k",
    "top_p",
    "typical_p",
})
_REASONING_PARAMETER_NAMES = frozenset({
    "enable_thinking",
    "include_reasoning",
    "max_reasoning_tokens",
    "reasoning",
    "reasoning_budget",
    "reasoning_effort",
    "reasoning_summary",
    "thinking",
    "thinking_budget",
    "thinking_level",
})
_LOG_PROBABILITY_NAMES = frozenset({"log_probs", "logprobs", "top_log_probs", "top_logprobs"})
_STATEFUL_REFERENCE_NAMES = frozenset({
    "conversation",
    "conversation_id",
    "parent_response_id",
    "previous_response",
    "previous_response_id",
    "response",
    "response_id",
    "thread",
    "thread_id",
})
_NONPORTABLE_TOP_LEVEL_KEYS = frozenset({
    "audio",
    "background",
    "include",
    "include_obfuscation",
    "max_tool_calls",
    "metadata",
    "prediction",
    "prompt_cache_key",
    "refusal",
    "safety_identifier",
    "service_tier",
    "store",
    "stream_options",
    "text",
    "truncation",
    "user",
    "verbosity",
    "web_search_options",
})
_RESPONSES_ONLY_TOP_LEVEL_KEYS = frozenset({
    "background",
    "conversation",
    "conversation_id",
    "include",
    "include_obfuscation",
    "input",
    "instructions",
    "max_output_tokens",
    "max_tool_calls",
    "parent_response_id",
    "previous_response",
    "previous_response_id",
    "prompt_cache_key",
    "reasoning",
    "response",
    "response_id",
    "safety_identifier",
    "text",
    "thread",
    "thread_id",
    "truncation",
})
_CHAT_ONLY_TOP_LEVEL_KEYS = frozenset({
    "audio",
    "best_of",
    "frequency_penalty",
    "function_call",
    "functions",
    "length_penalty",
    "log_probs",
    "logprobs",
    "logit_bias",
    "max_completion_tokens",
    "max_tokens",
    "messages",
    "min_p",
    "modalities",
    "n",
    "prediction",
    "presence_penalty",
    "response_format",
    "seed",
    "stop",
    "stream_options",
    "top_k",
    "top_log_probs",
    "top_logprobs",
    "typical_p",
})
_KNOWN_TOP_LEVEL_KEYS = frozenset({
    "audio",
    "background",
    "best_of",
    "conversation",
    "conversation_id",
    "enable_thinking",
    "frequency_penalty",
    "function_call",
    "functions",
    "include",
    "include_obfuscation",
    "include_reasoning",
    "input",
    "instructions",
    "length_penalty",
    "log_probs",
    "logit_bias",
    "logprobs",
    "max_completion_tokens",
    "max_output_tokens",
    "max_reasoning_tokens",
    "max_tokens",
    "max_tool_calls",
    "metadata",
    "min_p",
    "modalities",
    "model",
    "messages",
    "n",
    "parallel_tool_calls",
    "parent_response_id",
    "presence_penalty",
    "prediction",
    "previous_response",
    "previous_response_id",
    "prompt_cache_key",
    "reasoning",
    "reasoning_budget",
    "reasoning_effort",
    "reasoning_summary",
    "refusal",
    "response",
    "response_format",
    "response_id",
    "safety_identifier",
    "seed",
    "service_tier",
    "stop",
    "store",
    "stream",
    "stream_options",
    "temperature",
    "text",
    "thinking",
    "thinking_budget",
    "thinking_level",
    "tool_choice",
    "tools",
    "top_k",
    "top_log_probs",
    "top_logprobs",
    "top_p",
    "thread",
    "thread_id",
    "truncation",
    "user",
    "verbosity",
    "web_search_options",
})


class FailureReason(str, Enum):
    """Bounded, value-only reasons that may drive request-local failover."""

    UNKNOWN = "unknown"
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    RATE_LIMITED = "rate_limited"
    OVERLOAD = "overload"
    OVERLOADED = "overloaded"
    UPSTREAM_ERROR = "upstream_error"
    SERVER_ERROR = "server_error"
    CONNECTION_ERROR = "connection_error"
    AUTH = "auth"
    AUTHENTICATION = "authentication"
    INVALID_REQUEST = "invalid_request"
    CONTENT_FILTER = "content_filter"
    API_UNSUPPORTED = "api_unsupported"
    CAPABILITY_UNSUPPORTED = "capability_unsupported"
    SAFETY = "safety"
    AMBIGUOUS = "ambiguous"
    CLIENT_DISCONNECT = "client_disconnect"


class FailureScope(str, Enum):
    """The smallest bounded scope to which a typed failure applies."""

    REQUEST = "request"
    MODEL = "model"
    FAILURE_DOMAIN = "failure_domain"
    ACCOUNT = "account"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class FailureClass:
    """Immutable, privacy-safe classification supplied by the request owner.

    The planner consumes this value but never classifies exceptions.  Unknown,
    safety, ambiguous, and client-disconnect failures are fail-closed.
    """

    reason: FailureReason = FailureReason.UNKNOWN
    scope: FailureScope = FailureScope.NONE
    retryable: bool = False
    status_code: int | None = None
    retry_after_ms: int | None = None
    accepted_response: bool = False
    ambiguous: bool = False
    safety_denial: bool = False
    client_disconnect: bool = False

    def __post_init__(self) -> None:
        reason = self.reason
        if reason is None:
            reason = FailureReason.UNKNOWN
        elif not isinstance(reason, FailureReason):
            if not isinstance(reason, str):
                raise TypeError("reason must be a FailureReason")
            try:
                reason = FailureReason(reason)
            except ValueError:
                try:
                    reason = FailureReason[reason]
                except KeyError as error:
                    raise ValueError("reason is not a supported failure reason") from error
        object.__setattr__(self, "reason", reason)

        scope = self.scope
        if scope is None:
            scope = FailureScope.NONE
        elif not isinstance(scope, FailureScope):
            if not isinstance(scope, str):
                raise TypeError("scope must be a FailureScope")
            try:
                scope = FailureScope(scope)
            except ValueError:
                try:
                    scope = FailureScope[scope]
                except KeyError as error:
                    raise ValueError("scope is not a supported failure scope") from error
        object.__setattr__(self, "scope", scope)

        for field_name in (
            "retryable",
            "accepted_response",
            "ambiguous",
            "safety_denial",
            "client_disconnect",
        ):
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be a boolean")

        if self.status_code is not None and (
            isinstance(self.status_code, bool)
            or not isinstance(self.status_code, int)
        ):
            raise TypeError("status_code must be a non-boolean integer or None")
        if self.status_code is not None and not 100 <= self.status_code <= 599:
            raise ValueError("status_code must be between 100 and 599")

        if self.retry_after_ms is not None and (
            isinstance(self.retry_after_ms, bool)
            or not isinstance(self.retry_after_ms, int)
        ):
            raise TypeError("retry_after_ms must be a non-boolean integer or None")
        if self.retry_after_ms is not None and self.retry_after_ms < 0:
            raise ValueError("retry_after_ms must be non-negative")

        if (
            reason is FailureReason.UNKNOWN
            or reason is FailureReason.SAFETY
            or reason is FailureReason.AMBIGUOUS
            or reason is FailureReason.CLIENT_DISCONNECT
            or reason is FailureReason.CONTENT_FILTER
            or reason is FailureReason.AUTH
            or reason is FailureReason.AUTHENTICATION
            or reason is FailureReason.INVALID_REQUEST
            or self.safety_denial
            or self.ambiguous
            or self.client_disconnect
        ):
            object.__setattr__(self, "retryable", False)

    @property
    def failure_reason(self) -> FailureReason:
        return self.reason

    @property
    def failure_scope(self) -> FailureScope:
        return self.scope

    @property
    def safety(self) -> bool:
        """Compatibility alias for the canonical safety-denial flag."""

        return self.safety_denial

    @property
    def safe_to_retry(self) -> bool:
        return self.retryable and not (
            self.safety_denial or self.ambiguous or self.client_disconnect
        )

    @classmethod
    def from_status_code(
        cls,
        status_code: int,
        *,
        before_commit: bool = True,
        retry_after_ms: int | None = None,
    ) -> "FailureClass":
        """Build a bounded failure classification from a normalized upstream status.

        This planner-only classifier is intentionally constrained to the P2 spec
        and fail-closes unknown or unsupported outcomes.
        """

        if status_code in {429}:
            return cls(
                reason=FailureReason.RATE_LIMIT,
                scope=FailureScope.MODEL,
                retryable=bool(before_commit),
                status_code=status_code,
                retry_after_ms=retry_after_ms,
            )

        if status_code in {500}:
            return cls(
                reason=FailureReason.SERVER_ERROR,
                scope=FailureScope.MODEL,
                retryable=bool(before_commit),
                status_code=status_code,
                retry_after_ms=retry_after_ms,
            )

        if status_code in {502, 503, 504}:
            return cls(
                reason=FailureReason.UPSTREAM_ERROR,
                scope=FailureScope.FAILURE_DOMAIN,
                retryable=bool(before_commit),
                status_code=status_code,
                retry_after_ms=retry_after_ms,
            )

        if status_code in {401, 403}:
            return cls(
                reason=FailureReason.AUTH,
                scope=FailureScope.ACCOUNT,
                retryable=False,
                status_code=status_code,
                retry_after_ms=retry_after_ms,
            )

        if status_code == 408 or 400 <= status_code < 500:
            return cls(
                reason=FailureReason.INVALID_REQUEST,
                scope=FailureScope.REQUEST,
                retryable=False,
                status_code=status_code,
                retry_after_ms=retry_after_ms,
            )

        return cls(
            reason=FailureReason.UNKNOWN,
            scope=FailureScope.NONE,
            retryable=False,
            status_code=status_code,
            retry_after_ms=retry_after_ms,
        )


@dataclass(frozen=True, slots=True)
class CapabilityRequirements:
    """Immutable, value-only request capability requirements.

    The values are deliberately limited to API names, booleans, and sorted
    tuples of structural names.  Request text, arguments, schema bodies,
    metadata, credentials, and other request values never enter this object.
    """

    api_kind: str
    streaming: bool = False
    roles: tuple[str, ...] = ()
    content_part_types: tuple[str, ...] = ()
    tools: bool = False
    functions: bool = False
    tool_choice: bool = False
    tool_calls: bool = False
    tool_result_messages: bool = False
    tool_result_items: bool = False
    response_format: bool = False
    json_schema: bool = False
    multimodal: bool = False
    alternate_modalities: tuple[str, ...] = ()
    sampling_parameter_names: tuple[str, ...] = ()
    reasoning_parameter_names: tuple[str, ...] = ()
    log_probabilities: bool = False
    parallel_tool_calls: bool = False
    unknown_top_level_keys: tuple[str, ...] = ()
    stateful_reference_fields: tuple[str, ...] = ()
    nonportable_top_level_keys: tuple[str, ...] = ()
    malformed_fields: tuple[str, ...] = ()
    n_parameter_state: str = "absent"
    _chat_content_state: str = field(default="no_usable", repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.api_kind, str) or self.api_kind not in _API_KINDS:
            raise ValueError("api_kind must be 'chat_completions' or 'responses'")

        boolean_fields = (
            "streaming",
            "tools",
            "functions",
            "tool_choice",
            "tool_calls",
            "tool_result_messages",
            "tool_result_items",
            "response_format",
            "json_schema",
            "multimodal",
            "log_probabilities",
            "parallel_tool_calls",
        )
        for field_name in boolean_fields:
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be a boolean")

        tuple_fields = (
            "roles",
            "content_part_types",
            "alternate_modalities",
            "sampling_parameter_names",
            "reasoning_parameter_names",
            "unknown_top_level_keys",
            "stateful_reference_fields",
            "nonportable_top_level_keys",
            "malformed_fields",
        )
        for field_name in tuple_fields:
            values = getattr(self, field_name)
            if not isinstance(values, tuple) or not all(isinstance(value, str) for value in values):
                raise TypeError(f"{field_name} must be a tuple of strings")
            object.__setattr__(self, field_name, tuple(sorted(set(values))))

        if (
            not isinstance(self.n_parameter_state, str)
            or self.n_parameter_state not in _N_PARAMETER_STATES
        ):
            raise ValueError(
                "n_parameter_state must be 'absent', 'one', or 'unsupported'"
            )
        if (
            not isinstance(self._chat_content_state, str)
            or self._chat_content_state not in _CHAT_CONTENT_STATES
        ):
            raise ValueError("_chat_content_state is not supported")

    @property
    def vendor_specific_keys(self) -> tuple[str, ...]:
        """Alias for unknown top-level names, which are never assumed portable."""

        return self.unknown_top_level_keys

    @property
    def modalities(self) -> tuple[str, ...]:
        return self.alternate_modalities

    @property
    def sampling_parameters(self) -> tuple[str, ...]:
        return self.sampling_parameter_names

    @property
    def reasoning_parameters(self) -> tuple[str, ...]:
        return self.reasoning_parameter_names

    @property
    def logprobs(self) -> bool:
        return self.log_probabilities

    @property
    def n_state(self) -> str:
        return self.n_parameter_state

    @property
    def n_value_state(self) -> str:
        return self.n_parameter_state


@dataclass(frozen=True, slots=True)
class CompatibilityDecision:
    """Immutable, bounded result of a model-capability compatibility check."""

    eligible: bool
    compatible: bool
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.eligible, bool):
            raise TypeError("eligible must be a boolean")
        if not isinstance(self.compatible, bool):
            raise TypeError("compatible must be a boolean")
        if not isinstance(self.reason, str) or self.reason not in _COMPATIBILITY_REASONS:
            raise ValueError("reason is not a supported compatibility reason")
        if self.reason == "compatible" and not (self.eligible and self.compatible):
            raise ValueError("compatible reason requires eligible and compatible")
        if self.reason in {"api_unsupported", "capability_unsupported"} and (
            self.eligible or self.compatible
        ):
            raise ValueError("unsupported reason requires ineligible and incompatible")


def _nonempty(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (str, bytes, bytearray)):
        return bool(value)
    if isinstance(value, (Mapping, list, tuple)):
        return bool(value)
    return True


def _safe_role(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if value in _KNOWN_ROLES:
        return value
    return "other"


def _safe_content_part_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if value in _CONTENT_PART_TYPES:
        return value
    return "other"


def _safe_modality(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if value == "text":
        return None
    if value in {"audio", "file", "image", "video"}:
        return value
    return "other"


def _mark_malformed(malformed_fields: set[str] | None, field: str) -> None:
    if malformed_fields is not None:
        malformed_fields.add(field)


def _iter_mappings(value: Any) -> tuple[Mapping[str, Any], ...]:
    if isinstance(value, Mapping):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(item for item in value if isinstance(item, Mapping))
    return ()


def _scan_content_part(
    value: Mapping[str, Any],
    content_part_types: set[str],
    malformed_fields: set[str] | None,
    *,
    message_role: str | None = None,
) -> None:
    if message_role is not None:
        for key in value:
            if not isinstance(key, str) or key not in _CHAT_CONTENT_PART_ALLOWED_KEYS:
                _mark_malformed(malformed_fields, "unsupported_nested_message_keys")
                break

    if "type" not in value:
        _mark_malformed(malformed_fields, "content_part_types")
        return
    part_type = _safe_content_part_type(value.get("type"))
    if part_type is None:
        _mark_malformed(malformed_fields, "content_part_types")
        return
    content_part_types.add(part_type)
    if part_type == "other":
        _mark_malformed(malformed_fields, "content_part_types")
    if message_role == "assistant" and part_type == "audio":
        _mark_malformed(malformed_fields, "assistant_audio")
    if message_role == "assistant" and part_type == "refusal":
        _mark_malformed(malformed_fields, "assistant_refusal")


def _scan_content(
    value: Any,
    content_part_types: set[str],
    malformed_fields: set[str] | None = None,
    *,
    allow_none: bool = False,
    message_role: str | None = None,
) -> None:
    if isinstance(value, str):
        content_part_types.add("text")
        return
    if isinstance(value, Mapping):
        _scan_content_part(
            value,
            content_part_types,
            malformed_fields,
            message_role=message_role,
        )
        return
    if not isinstance(value, (list, tuple)):
        if value is None and allow_none:
            return
        _mark_malformed(malformed_fields, "content_part_types")
        return
    for part in value:
        if isinstance(part, str):
            content_part_types.add("text")
        elif isinstance(part, Mapping):
            _scan_content_part(
                part,
                content_part_types,
                malformed_fields,
                message_role=message_role,
            )
        else:
            _mark_malformed(malformed_fields, "content_part_types")


def _scan_tool_collection(
    value: Any,
    field: str,
    malformed_fields: set[str] | None,
) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        _mark_malformed(malformed_fields, field)
        return ()
    mappings: list[Mapping[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            _mark_malformed(malformed_fields, field)
            continue
        mappings.append(item)
    return tuple(mappings)


def _scan_chat_messages(
    messages: Any,
    roles: set[str],
    content_part_types: set[str],
    malformed_fields: set[str] | None = None,
) -> tuple[bool, bool, bool]:
    tool_calls = False
    tool_result_messages = False
    functions = False
    if not isinstance(messages, (list, tuple)):
        _mark_malformed(malformed_fields, "messages")
        return tool_calls, tool_result_messages, functions

    for message in messages:
        if not isinstance(message, Mapping):
            _mark_malformed(malformed_fields, "messages")
            continue

        if any(
            not isinstance(key, str) or key not in _CHAT_MESSAGE_ALLOWED_KEYS
            for key in message
        ):
            _mark_malformed(malformed_fields, "unsupported_nested_message_keys")

        role = _safe_role(message.get("role")) if "role" in message else None
        if "role" not in message or role is None or role == "other":
            _mark_malformed(malformed_fields, "roles")
        if role is not None:
            roles.add(role)
            if role in {"tool", "function"}:
                tool_result_messages = True

        if "tool_calls" in message:
            tool_call_items = _scan_tool_collection(
                message["tool_calls"], "tool_calls", malformed_fields
            )
            tool_calls = tool_calls or bool(tool_call_items)
        if "function_call" in message:
            function_call = message["function_call"]
            functions = functions or _nonempty(function_call)
            if _nonempty(function_call) and not isinstance(function_call, (str, Mapping)):
                _mark_malformed(malformed_fields, "function_call")
        if "content" in message:
            _scan_content(
                message["content"],
                content_part_types,
                malformed_fields,
                allow_none=role == "assistant" and tool_calls,
                message_role=role,
            )
        if "audio" in message:
            _mark_malformed(malformed_fields, "assistant_audio")
        if "refusal" in message:
            _mark_malformed(malformed_fields, "assistant_refusal")
        if "function_call" in message or "function" in message:
            functions = True
        if "tool_call_id" in message:
            tool_result_messages = True
            if not isinstance(message["tool_call_id"], str):
                _mark_malformed(malformed_fields, "tool_call_id")
    return tool_calls, tool_result_messages, functions


def _chat_message_content_state(messages: Any) -> str:
    if not isinstance(messages, (list, tuple)) or not messages:
        return "no_usable"

    saw_string_content = False
    saw_missing_content = False
    for message in messages:
        if not isinstance(message, Mapping):
            return "structured"
        if "content" not in message:
            saw_missing_content = True
        elif isinstance(message["content"], str):
            saw_string_content = True
        else:
            return "structured"

    if saw_missing_content:
        return "no_usable" if not saw_string_content else "structured"
    return "string_only" if saw_string_content else "no_usable"


def _scan_response_item(
    item: Mapping[str, Any],
    roles: set[str],
    content_part_types: set[str],
    malformed_fields: set[str] | None = None,
) -> tuple[bool, bool, bool]:
    item_type = item.get("type") if "type" in item else None
    if not isinstance(item_type, str) or item_type not in _RESPONSE_ITEM_TYPES | _FUNCTION_CALL_ITEM_TYPES | _TOOL_RESULT_ITEM_TYPES:
        _mark_malformed(malformed_fields, "item_types")

    role = _safe_role(item.get("role")) if "role" in item else None
    if item_type == "message" and ("role" not in item or role is None):
        _mark_malformed(malformed_fields, "roles")
    elif "role" in item and (role is None or role == "other"):
        _mark_malformed(malformed_fields, "roles")
    if role is not None:
        roles.add(role)

    tool_calls = (
        isinstance(item_type, str) and item_type in _FUNCTION_CALL_ITEM_TYPES
    )
    if "tool_calls" in item:
        tool_calls = tool_calls or bool(
            _scan_tool_collection(item["tool_calls"], "tool_calls", malformed_fields)
        )
    if isinstance(item_type, str):
        tool_result_items = item_type in _TOOL_RESULT_ITEM_TYPES
        functions = item_type in _FUNCTION_CALL_ITEM_TYPES or item_type == "function"
    else:
        tool_result_items = False
        functions = False

    if role in {"tool", "function"}:
        tool_result_items = True
    if isinstance(item_type, str) and item_type in _CONTENT_PART_TYPES:
        part_type = _safe_content_part_type(item_type)
        if part_type is not None:
            content_part_types.add(part_type)
    if "content" in item:
        _scan_content(item["content"], content_part_types, malformed_fields)
    return tool_calls, tool_result_items, functions


def _scan_responses_input(
    input_value: Any,
    roles: set[str],
    content_part_types: set[str],
    malformed_fields: set[str] | None = None,
) -> tuple[bool, bool, bool]:
    tool_calls = False
    tool_result_items = False
    functions = False
    if isinstance(input_value, str):
        content_part_types.add("text")
        return tool_calls, tool_result_items, functions
    if isinstance(input_value, (list, tuple)):
        for item in input_value:
            if isinstance(item, str):
                content_part_types.add("text")
            elif isinstance(item, Mapping):
                current = _scan_response_item(
                    item, roles, content_part_types, malformed_fields
                )
                tool_calls = tool_calls or current[0]
                tool_result_items = tool_result_items or current[1]
                functions = functions or current[2]
            else:
                _mark_malformed(malformed_fields, "input")
        return tool_calls, tool_result_items, functions
    _mark_malformed(malformed_fields, "input")
    return tool_calls, tool_result_items, functions


def _has_json_schema(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    if value.get("type") == "json_schema" or "json_schema" in value:
        return True
    for nested_key in ("format", "text", "response_format"):
        nested = value.get(nested_key)
        if isinstance(nested, Mapping) and _has_json_schema(nested):
            return True
    return False


def _modality_values(
    value: Any,
    malformed_fields: set[str] | None = None,
) -> tuple[str, ...]:
    raw_values: tuple[Any, ...]
    if isinstance(value, str):
        raw_values = (value,)
    elif isinstance(value, (list, tuple)):
        raw_values = tuple(value)
    else:
        _mark_malformed(malformed_fields, "modalities")
        raw_values = ()
    modalities: set[str] = set()
    for raw_value in raw_values:
        modality = _safe_modality(raw_value)
        if not isinstance(raw_value, str) or modality == "other":
            _mark_malformed(malformed_fields, "modalities")
        if modality is not None:
            modalities.add(modality)
    return tuple(sorted(modalities))


def _n_parameter_state(payload: Mapping[str, Any]) -> str:
    if "n" not in payload:
        return "absent"
    if type(payload["n"]) is int and payload["n"] == 1:
        return "one"
    return "unsupported"


def _mark_malformed_top_level_shapes(
    payload: Mapping[str, Any],
    malformed_fields: set[str],
) -> None:
    if any(not isinstance(key, str) for key in payload):
        malformed_fields.add("top_level_keys")

    for field in ("stream", "parallel_tool_calls", "store", "background"):
        if field in payload and payload[field] is not None and not isinstance(payload[field], bool):
            malformed_fields.add(field)

    for field in (
        "metadata",
        "prediction",
        "response_format",
        "stream_options",
        "text",
        "web_search_options",
    ):
        if field in payload and payload[field] is not None and not isinstance(payload[field], Mapping):
            malformed_fields.add(field)

    if "tools" in payload:
        _scan_tool_collection(payload["tools"], "tools", malformed_fields)
    if "functions" in payload:
        _scan_tool_collection(payload["functions"], "functions", malformed_fields)

    if "tool_choice" in payload:
        value = payload["tool_choice"]
        if value is not None and not isinstance(value, (str, Mapping)):
            malformed_fields.add("tool_choice")
    if "function_call" in payload:
        value = payload["function_call"]
        if value is not None and not isinstance(value, (str, Mapping)):
            malformed_fields.add("function_call")
    if "include" in payload:
        value = payload["include"]
        if value is not None and (
            not isinstance(value, (list, tuple))
            or not all(isinstance(item, str) for item in value)
        ):
            malformed_fields.add("include")
    for field in (
        "prompt_cache_key",
        "safety_identifier",
        "service_tier",
        "truncation",
        "user",
        "verbosity",
    ):
        if field in payload and payload[field] is not None and not isinstance(payload[field], str):
            malformed_fields.add(field)
    if "max_tool_calls" in payload:
        value = payload["max_tool_calls"]
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            malformed_fields.add("max_tool_calls")


def _nonportable_keys(
    api_kind: str,
    payload: Mapping[str, Any],
) -> tuple[str, ...]:
    present_keys = {key for key in payload if isinstance(key, str)}
    nonportable = {
        key for key in present_keys if key not in _KNOWN_TOP_LEVEL_KEYS
    }
    nonportable.update(present_keys & _NONPORTABLE_TOP_LEVEL_KEYS)
    if api_kind == "chat_completions":
        nonportable.update(present_keys & _RESPONSES_ONLY_TOP_LEVEL_KEYS)
    else:
        nonportable.update(present_keys & _CHAT_ONLY_TOP_LEVEL_KEYS)
    return tuple(sorted(nonportable))


def derive_capability_requirements(
    api_kind: str,
    payload: Mapping[str, Any],
) -> CapabilityRequirements:
    """Derive value-only capability requirements from one request payload."""

    _validate_api_kind(api_kind)
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")

    roles: set[str] = set()
    content_part_types: set[str] = set()
    malformed_fields: set[str] = set()
    _mark_malformed_top_level_shapes(payload, malformed_fields)

    tools_value = payload.get("tools")
    function_value = payload.get("functions") if api_kind == "chat_completions" else None
    legacy_function_call = payload.get("function_call") if api_kind == "chat_completions" else None
    tools = _nonempty(tools_value)
    functions = _nonempty(function_value) or _nonempty(legacy_function_call)
    tool_choice = _nonempty(payload.get("tool_choice")) or _nonempty(legacy_function_call)
    tool_calls = False
    tool_result_messages = False
    tool_result_items = False
    chat_content_state = "no_usable"

    chat_calls = chat_results = chat_functions = False
    response_calls = response_results = response_functions = False
    if api_kind == "chat_completions" and "messages" in payload:
        chat_calls, chat_results, chat_functions = _scan_chat_messages(
            payload["messages"],
            roles,
            content_part_types,
            malformed_fields,
        )
        chat_content_state = _chat_message_content_state(payload["messages"])
    elif api_kind == "responses" and "input" in payload:
        response_calls, response_results, response_functions = _scan_responses_input(
            payload["input"],
            roles,
            content_part_types,
            malformed_fields,
        )
    tool_calls = chat_calls or response_calls
    tool_result_messages = chat_results
    tool_result_items = response_results
    functions = functions or chat_functions or response_functions

    if isinstance(tools_value, (list, tuple)):
        functions = functions or any(
            isinstance(tool, Mapping)
            and (tool.get("type") == "function" or "function" in tool)
            for tool in tools_value
        )

    response_format_value = payload.get("response_format") if api_kind == "chat_completions" else None
    response_text = payload.get("text") if api_kind == "responses" else None
    response_format = (
        api_kind == "chat_completions" and "response_format" in payload
    )
    if isinstance(response_text, Mapping) and "format" in response_text:
        response_format = True
    json_schema = _has_json_schema(response_format_value) or _has_json_schema(response_text)

    alternate_modalities_set: set[str] = set()
    if "modalities" in payload:
        alternate_modalities_set.update(
            _modality_values(payload["modalities"], malformed_fields)
        )
    if "audio" in payload and _nonempty(payload.get("audio")):
        alternate_modalities_set.add("audio")
    alternate_modalities = tuple(sorted(alternate_modalities_set))
    streaming = payload.get("stream") is True
    sampling_parameter_names = tuple(
        sorted(key for key in _SAMPLING_PARAMETER_NAMES if key in payload)
    )
    reasoning_parameter_names = tuple(
        sorted(key for key in _REASONING_PARAMETER_NAMES if key in payload)
    )
    log_probabilities = any(
        _nonempty(payload.get(key)) for key in _LOG_PROBABILITY_NAMES if key in payload
    )
    parallel_tool_calls = payload.get("parallel_tool_calls") is True
    unknown_top_level_keys = tuple(
        sorted(
            key
            for key in payload
            if isinstance(key, str) and key not in _KNOWN_TOP_LEVEL_KEYS
        )
    )
    stateful_reference_fields = tuple(
        sorted(key for key in _STATEFUL_REFERENCE_NAMES if key in payload)
    )
    if api_kind == "responses" and "instructions" in payload:
        instructions = payload["instructions"]
        if isinstance(instructions, str):
            content_part_types.add("text")
        elif instructions is not None:
            malformed_fields.add("instructions")
    has_non_text_content = any(
        content_type not in _TEXT_CONTENT_PART_TYPES
        for content_type in content_part_types
    )
    multimodal = has_non_text_content or bool(alternate_modalities_set) or bool(malformed_fields)
    nonportable_top_level_keys = _nonportable_keys(api_kind, payload)
    n_parameter_state = _n_parameter_state(payload)

    return CapabilityRequirements(
        api_kind=api_kind,
        streaming=streaming,
        roles=tuple(sorted(roles)),
        content_part_types=tuple(sorted(content_part_types)),
        tools=tools,
        functions=functions,
        tool_choice=tool_choice,
        tool_calls=tool_calls,
        tool_result_messages=tool_result_messages,
        tool_result_items=tool_result_items,
        response_format=response_format,
        json_schema=json_schema,
        multimodal=multimodal,
        alternate_modalities=alternate_modalities,
        sampling_parameter_names=sampling_parameter_names,
        reasoning_parameter_names=reasoning_parameter_names,
        log_probabilities=log_probabilities,
        parallel_tool_calls=parallel_tool_calls,
        unknown_top_level_keys=unknown_top_level_keys,
        stateful_reference_fields=stateful_reference_fields,
        nonportable_top_level_keys=nonportable_top_level_keys,
        malformed_fields=tuple(sorted(malformed_fields)),
        n_parameter_state=n_parameter_state,
        _chat_content_state=chat_content_state,
    )


def evaluate_glm53_flash_compatibility(
    requirements: CapabilityRequirements,
) -> CompatibilityDecision:
    """Evaluate the exact portable capability subset of zai/glm-5.3-flash."""

    if not isinstance(requirements, CapabilityRequirements):
        raise TypeError("requirements must be CapabilityRequirements")

    if requirements.api_kind != "chat_completions":
        return CompatibilityDecision(False, False, "api_unsupported")

    if (
        not set(requirements.roles) <= _GLM53_ALLOWED_ROLES
        or requirements._chat_content_state != "string_only"
        or any(
            content_type not in _TEXT_CONTENT_PART_TYPES
            for content_type in requirements.content_part_types
        )
        or requirements.multimodal
        or requirements.alternate_modalities
        or requirements.tools
        or requirements.functions
        or requirements.tool_choice
        or requirements.tool_calls
        or requirements.tool_result_messages
        or requirements.tool_result_items
        or requirements.response_format
        or requirements.json_schema
        or requirements.log_probabilities
        or requirements.parallel_tool_calls
        or requirements.reasoning_parameter_names
        or requirements.stateful_reference_fields
        or requirements.nonportable_top_level_keys
        or requirements.unknown_top_level_keys
        or requirements.malformed_fields
    ):
        return CompatibilityDecision(False, False, "capability_unsupported")

    sampling_parameters = set(requirements.sampling_parameter_names)
    if (
        sampling_parameters - _GLM53_ALLOWED_SAMPLING_PARAMETERS - {"n"}
        or requirements.n_parameter_state == "unsupported"
    ):
        return CompatibilityDecision(False, False, "capability_unsupported")

    return CompatibilityDecision(True, True, "compatible")


def _freeze_candidate_capability_profiles(
    profiles: Mapping[str, str] | None,
) -> Mapping[str, str]:
    """Snapshot only known caller-declared capability profiles."""

    if profiles is None:
        return MappingProxyType({})
    if not isinstance(profiles, Mapping):
        raise TypeError("candidate_capability_profiles must be a mapping")

    known_profiles: dict[str, str] = {}
    for target, profile in profiles.items():
        if (
            isinstance(target, str)
            and target
            and isinstance(profile, str)
            and profile in _CAPABILITY_PROFILE_NAMES
        ):
            known_profiles[target] = profile
    return MappingProxyType(known_profiles)


def _freeze_failure_domains(
    failure_domains: Mapping[str, str] | None,
) -> Mapping[str, str]:
    """Snapshot caller-owned target-to-domain data without inferring domains."""

    if failure_domains is None:
        return MappingProxyType({})
    if not isinstance(failure_domains, Mapping):
        raise TypeError("failure_domains must be a mapping")

    snapshot: dict[str, str] = {}
    for target, domain in failure_domains.items():
        if not isinstance(target, str) or not target:
            raise TypeError("failure_domains keys must be non-empty strings")
        snapshot[target] = domain
    return MappingProxyType(snapshot)


def _validate_failure_domain(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or _FAILURE_DOMAIN_PATTERN.fullmatch(value) is None:
        raise ValueError(f"{field_name} must be a valid failure domain")
    return value


def _freeze_failed_domains(
    failed_domains: frozenset[str] | set[str] | None,
) -> frozenset[str]:
    if failed_domains is None:
        return frozenset()
    if isinstance(failed_domains, Mapping):
        failed_domains = set(failed_domains.keys())
    if isinstance(failed_domains, (str, bytes, bytearray)):
        raise TypeError("failed_domains must be a frozenset")
    snapshot = frozenset(failed_domains)
    for domain in snapshot:
        _validate_failure_domain(domain, "failed_domains")
    return snapshot


def classify_status_failure(
    status_code: int,
    *,
    before_commit: bool = True,
    retry_after_ms: int | None = None,
) -> FailureClass:
    """Build a planner-safe failure classification from status-like signals."""

    return FailureClass.from_status_code(
        status_code,
        before_commit=before_commit,
        retry_after_ms=retry_after_ms,
    )


def _candidate_failure_domain(
    target: str,
    failure_domains: Mapping[str, str],
) -> str:
    if target not in failure_domains:
        raise ValueError("eligible candidates require a failure domain")
    return _validate_failure_domain(
        failure_domains[target],
        "eligible candidate failure domain",
    )


def update_failed_domains(
    failed_domains: frozenset[str],
    attempted_domain: str | None,
    failure: FailureClass | None,
) -> frozenset[str]:
    """Return a request-local failed-domain snapshot after one attempt.

    Only an explicitly typed, retryable failure scoped to a failure domain can
    add the attempted domain.  Untyped values and safety-sensitive outcomes
    are deliberately treated as non-retryable.
    """

    snapshot = _freeze_failed_domains(failed_domains)
    if not isinstance(failure, FailureClass):
        return snapshot
    if (
        not failure.safe_to_retry
        or failure.scope is not FailureScope.FAILURE_DOMAIN
        or attempted_domain is None
    ):
        return snapshot
    domain = _validate_failure_domain(attempted_domain, "attempted failure domain")
    return snapshot | frozenset({domain})


class SkipReason(str, Enum):
    """Bounded reasons for a candidate that is not statically eligible."""

    UNKNOWN = "unknown"
    API_UNSUPPORTED = "api_unsupported"
    CAPABILITY_UNSUPPORTED = "capability_unsupported"
    SAME_FAILURE_DOMAIN = "same_failure_domain"
    NOT_READY = "not_ready"
    ROUTE_THROTTLED = "route_throttled"
    ROUTE_FAIRNESS_DENIED = "route_fairness_denied"
    ACCOUNT_CAPACITY_EXHAUSTED = "account_capacity_exhausted"
    ACCOUNT_UNAVAILABLE = "account_unavailable"
    DEADLINE_INSUFFICIENT = "deadline_insufficient"


@dataclass(frozen=True, slots=True)
class CandidateEvaluation:
    """The static evaluation of one configured fallback candidate."""

    target: str
    eligible: bool
    skip_reason: SkipReason | None = None
    declared_apis: tuple[str, ...] = ()
    capability_profile: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.target, str) or not self.target:
            raise ValueError("candidate evaluation target must be a non-empty string")
        if not isinstance(self.eligible, bool):
            raise TypeError("candidate evaluation eligible must be a boolean")

        declared_apis = tuple(self.declared_apis)
        if any(api not in _API_KINDS for api in declared_apis):
            raise ValueError("candidate evaluation declared_apis contains an unknown API")
        if len(set(declared_apis)) != len(declared_apis):
            raise ValueError("candidate evaluation declared_apis must not contain duplicates")
        object.__setattr__(self, "declared_apis", declared_apis)

        if (
            self.capability_profile is not None
            and (
                not isinstance(self.capability_profile, str)
                or self.capability_profile not in _CAPABILITY_PROFILE_NAMES
            )
        ):
            raise ValueError("candidate evaluation capability_profile is not supported")

        if self.skip_reason is not None and not isinstance(self.skip_reason, SkipReason):
            try:
                object.__setattr__(self, "skip_reason", SkipReason(self.skip_reason))
            except (TypeError, ValueError) as error:
                raise ValueError("candidate evaluation skip_reason is not supported") from error
        if self.eligible and self.skip_reason is not None:
            raise ValueError("eligible candidate evaluations cannot have a skip reason")
        if not self.eligible and self.skip_reason is None:
            raise ValueError("ineligible candidate evaluations require a skip reason")

    @property
    def reason(self) -> SkipReason | None:
        return self.skip_reason

    @property
    def apis(self) -> tuple[str, ...]:
        return self.declared_apis

    @property
    def profile(self) -> str | None:
        return self.capability_profile

    @property
    def skipped(self) -> bool:
        return not self.eligible


@dataclass(frozen=True, slots=True)
class CandidatePlan:
    """An immutable, request-local route plan.

    ``deadline_at_monotonic`` is present only for an explicit failover policy;
    legacy routes have no planner-owned deadline.  The planner never obtains a
    clock value itself.  Explicit routes retain only normalized requirements
    and the bounded, immutable capability-profile snapshot.
    """

    trace_id: str
    requested_model: str
    primary_target: str
    candidate_evaluations: tuple[CandidateEvaluation, ...]
    max_attempts: int
    deadline_at_monotonic: float | None
    backoff_policy: FailoverBackoff
    ambiguous_replay_mode: str
    failover_mode: str | None = None
    capability_requirements: CapabilityRequirements | None = None
    candidate_capability_profiles: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    failure_domains: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    failed_domains: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for field_name in ("trace_id", "requested_model", "primary_target"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{field_name} must be a non-empty string")

        evaluations = tuple(self.candidate_evaluations)
        if not all(isinstance(evaluation, CandidateEvaluation) for evaluation in evaluations):
            raise TypeError("candidate_evaluations must contain CandidateEvaluation values")
        object.__setattr__(self, "candidate_evaluations", evaluations)

        if (
            self.capability_requirements is not None
            and not isinstance(self.capability_requirements, CapabilityRequirements)
        ):
            raise TypeError("capability_requirements must be CapabilityRequirements or None")
        object.__setattr__(
            self,
            "candidate_capability_profiles",
            _freeze_candidate_capability_profiles(self.candidate_capability_profiles),
        )
        object.__setattr__(
            self,
            "failure_domains",
            _freeze_failure_domains(self.failure_domains),
        )
        object.__setattr__(
            self,
            "failed_domains",
            _freeze_failed_domains(self.failed_domains),
        )

        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= 3
        ):
            raise ValueError("max_attempts must be an integer between 1 and 3")
        if self.deadline_at_monotonic is not None and (
            isinstance(self.deadline_at_monotonic, bool)
            or not isinstance(self.deadline_at_monotonic, Real)
            or not isfinite(float(self.deadline_at_monotonic))
        ):
            raise ValueError("deadline_at_monotonic must be a finite number or None")
        if not isinstance(self.backoff_policy, FailoverBackoff):
            raise TypeError("backoff_policy must be a FailoverBackoff")
        if self.ambiguous_replay_mode not in {"never", "require_idempotency_key"}:
            raise ValueError("ambiguous_replay_mode is not supported")
        if self.failover_mode not in {None, "legacy", "observe", "active"}:
            raise ValueError("failover_mode is not supported")

        mode = self.failover_mode or "legacy"
        if mode == "legacy":
            if evaluations:
                raise ValueError("legacy plans cannot contain candidate evaluations")
            if self.deadline_at_monotonic is not None:
                raise ValueError("legacy plans cannot have a failover deadline")
        elif self.deadline_at_monotonic is None:
            raise ValueError(f"{mode} plans require a failover deadline")

        if mode in {"observe", "active"}:
            for evaluation in evaluations:
                if evaluation.eligible and (
                    self.capability_requirements is None
                    or evaluation.capability_profile is None
                    or self.candidate_capability_profiles.get(evaluation.target)
                    != evaluation.capability_profile
                ):
                    raise ValueError(
                        "explicit eligible candidates require capability requirements "
                        "and a declared capability profile"
                    )

    @property
    def ordered_route_candidates(self) -> tuple[CandidateEvaluation, ...]:
        return self.candidate_evaluations

    @property
    def route_candidates(self) -> tuple[CandidateEvaluation, ...]:
        return self.candidate_evaluations

    @property
    def backoff(self) -> FailoverBackoff:
        return self.backoff_policy

    @property
    def ambiguous_replay(self) -> str:
        return self.ambiguous_replay_mode

    @property
    def capability_profiles(self) -> Mapping[str, str]:
        return self.candidate_capability_profiles

    @property
    def target_failure_domains(self) -> Mapping[str, str]:
        return self.failure_domains

    @property
    def failed_failure_domains(self) -> frozenset[str]:
        return self.failed_domains

    @property
    def mode(self) -> str:
        return self.failover_mode or "legacy"

    @property
    def dispatchable_targets(self) -> tuple[str, ...]:
        """Return targets that may be dispatched by this plan's mode.

        This is only a route-plan projection.  It performs no readiness,
        circuit, failure, or request-capability checks.
        """

        if self.failover_mode in {None, "legacy", "observe"}:
            return (self.primary_target,)
        eligible = tuple(
            evaluation.target
            for evaluation in self.candidate_evaluations
            if evaluation.eligible
        )
        return (self.primary_target, *eligible[: self.max_attempts - 1])

    def get_dispatchable_targets(self) -> tuple[str, ...]:
        return self.dispatchable_targets


def _validate_api_kind(api_kind: str) -> None:
    if not isinstance(api_kind, str) or api_kind not in _API_KINDS:
        raise ValueError(
            "api_kind must be 'chat_completions' or 'responses'"
        )


def _validate_now(now_monotonic: Real) -> None:
    if isinstance(now_monotonic, bool) or not isinstance(now_monotonic, Real):
        raise TypeError("now_monotonic must be a number")
    if not isfinite(float(now_monotonic)):
        raise ValueError("now_monotonic must be finite")


def _legacy_plan(
    requested_model: str,
    primary_target: str,
    trace_id: str,
) -> CandidatePlan:
    return CandidatePlan(
        trace_id=trace_id,
        requested_model=requested_model,
        primary_target=primary_target,
        candidate_evaluations=(),
        max_attempts=1,
        deadline_at_monotonic=None,
        backoff_policy=FailoverBackoff(),
        ambiguous_replay_mode="never",
        failover_mode="legacy",
    )


def _policy_plan(
    requested_model: str,
    alias: ModelAlias,
    policy: FailoverPolicy,
    api_kind: str,
    trace_id: str,
    now_monotonic: Real,
    capability_requirements: CapabilityRequirements | None,
    candidate_capability_profiles: Mapping[str, str],
    failure_domains: Mapping[str, str] | None,
    failed_domains: frozenset[str],
) -> CandidatePlan:
    evaluations = []
    for candidate in policy.candidates:
        declared_apis = tuple(candidate.apis)
        decision, profile = _evaluate_candidate_capability(
            candidate,
            api_kind,
            capability_requirements,
            candidate_capability_profiles,
        )
        eligible = decision.eligible and decision.compatible
        skip_reason = None
        if not eligible:
            skip_reason = SkipReason(decision.reason)
        else:
            if failure_domains is None:
                raise ValueError("eligible candidates require failure_domains")
            domain = _candidate_failure_domain(candidate.target, failure_domains)
            if domain in failed_domains:
                eligible = False
                skip_reason = SkipReason.SAME_FAILURE_DOMAIN

        evaluations.append(
            CandidateEvaluation(
                target=candidate.target,
                eligible=eligible,
                skip_reason=skip_reason,
                declared_apis=declared_apis,
                capability_profile=profile,
            )
        )

    return CandidatePlan(
        trace_id=trace_id,
        requested_model=requested_model,
        primary_target=alias.target,
        candidate_evaluations=tuple(evaluations),
        max_attempts=policy.max_attempts,
        deadline_at_monotonic=float(now_monotonic) + policy.overall_deadline_ms / 1000,
        backoff_policy=policy.backoff,
        ambiguous_replay_mode=policy.ambiguous_replay,
        failover_mode=policy.mode,
        capability_requirements=capability_requirements,
        candidate_capability_profiles=candidate_capability_profiles,
        failure_domains=failure_domains or MappingProxyType({}),
        failed_domains=failed_domains,
    )


def _evaluate_candidate_capability(
    candidate: FailoverCandidate,
    api_kind: str,
    capability_requirements: CapabilityRequirements | None,
    candidate_capability_profiles: Mapping[str, str],
) -> tuple[CompatibilityDecision, str | None]:
    """Evaluate one candidate in API, manifest, then capability order."""

    if api_kind not in candidate.apis:
        return CompatibilityDecision(False, False, "api_unsupported"), None

    profile = candidate_capability_profiles.get(candidate.target)
    if (
        capability_requirements is None
        or capability_requirements.api_kind != api_kind
        or profile is None
    ):
        return CompatibilityDecision(False, False, "capability_unsupported"), None
    if profile == "exact_passthrough":
        return CompatibilityDecision(True, True, "compatible"), profile
    if profile == "glm53_flash":
        return evaluate_glm53_flash_compatibility(capability_requirements), profile
    return CompatibilityDecision(False, False, "capability_unsupported"), None


def plan_route(
    requested_model: str,
    aliases: Mapping[str, ModelAlias],
    api_kind: str,
    trace_id: str,
    now_monotonic: Real,
    capability_requirements: CapabilityRequirements | None = None,
    candidate_capability_profiles: Mapping[str, str] | None = None,
    failure_domains: Mapping[str, str] | None = None,
    failed_domains: frozenset[str] | None = None,
) -> CandidatePlan:
    """Build a pure route plan from parsed aliases and injected inputs.

    Explicit policies evaluate candidates against caller-supplied normalized
    requirements and capability profiles.  Legacy routes bypass both inputs.
    """

    if not isinstance(requested_model, str) or not requested_model:
        raise ValueError("requested_model must be a non-empty string")
    if not isinstance(trace_id, str) or not trace_id:
        raise ValueError("trace_id must be a non-empty string")
    if not isinstance(aliases, Mapping):
        raise TypeError("aliases must be a mapping of parsed ModelAlias values")
    _validate_api_kind(api_kind)
    _validate_now(now_monotonic)

    alias: Any = aliases.get(requested_model)
    if alias is None:
        return _legacy_plan(requested_model, requested_model, trace_id)
    if not isinstance(alias, ModelAlias):
        raise TypeError("aliases must contain parsed ModelAlias values")
    if alias.failover is None or alias.fail_closed:
        return _legacy_plan(requested_model, alias.target, trace_id)
    if (
        capability_requirements is not None
        and not isinstance(capability_requirements, CapabilityRequirements)
    ):
        raise TypeError("capability_requirements must be CapabilityRequirements or None")
    frozen_profiles = _freeze_candidate_capability_profiles(candidate_capability_profiles)
    frozen_failure_domains = (
        None
        if failure_domains is None
        else _freeze_failure_domains(failure_domains)
    )
    frozen_failed_domains = _freeze_failed_domains(failed_domains)
    return _policy_plan(
        requested_model,
        alias,
        alias.failover,
        api_kind,
        trace_id,
        now_monotonic,
        capability_requirements,
        frozen_profiles,
        frozen_failure_domains,
        frozen_failed_domains,
    )


class RoutePlanner:
    """Named facade for the pure :func:`plan_route` entry point."""

    @staticmethod
    def plan(
        requested_model: str,
        aliases: Mapping[str, ModelAlias],
        api_kind: str,
        trace_id: str,
        now_monotonic: Real,
        capability_requirements: CapabilityRequirements | None = None,
        candidate_capability_profiles: Mapping[str, str] | None = None,
        failure_domains: Mapping[str, str] | None = None,
        failed_domains: frozenset[str] | None = None,
    ) -> CandidatePlan:
        return plan_route(
            requested_model,
            aliases,
            api_kind,
            trace_id,
            now_monotonic,
            capability_requirements,
            candidate_capability_profiles,
            failure_domains,
            failed_domains,
        )

    build = plan


__all__ = [
    "CandidateEvaluation",
    "CandidatePlan",
    "CapabilityRequirements",
    "CompatibilityDecision",
    "FailureClass",
    "FailureReason",
    "FailureScope",
    "RoutePlanner",
    "SkipReason",
    "derive_capability_requirements",
    "evaluate_glm53_flash_compatibility",
    "classify_status_failure",
    "plan_route",
    "update_failed_domains",
]
