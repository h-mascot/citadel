"""Provider-neutral Codex app-server adapter.

This module speaks only through an injected protocol transport.  It does not
own OAuth, read auth homes, construct API-key headers, or retry an accepted
turn.  Production transport/version details remain the official app-server's
responsibility.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import json
import inspect
import logging
import math
import os
import re
import selectors
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .codex_chat import dynamic_tools, messages_input


LOGGER = logging.getLogger(__name__)


def _redact_error_message(error: BaseException, limit: int = 300) -> str:
    # Exception text can include ordinary prompt/output text, not just secrets.
    # Logs retain only typed diagnostics, never arbitrary exception messages.
    return type(error).__name__[:64]


def _diagnostic_token(value: Any, limit: int = 80) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./:-]{1," + str(limit) + r"}", value) else "unknown"


def _structured_code(value: Any) -> str | int:
    if not isinstance(value, Mapping):
        return "unknown"
    for candidate in (value, value.get("data"), value.get("error")):
        if not isinstance(candidate, Mapping):
            continue
        for key in ("codexErrorInfo", "errorType", "code", "httpStatusCode", "statusCode"):
            code = candidate.get(key)
            if isinstance(code, Mapping):
                code = next(iter(code), None)
            if type(code) is int and -32768 <= code <= 599:
                return code
            if isinstance(code, str) and code in (_USAGE_LIMIT_ERROR_INFO | _RATE_LIMIT_ERROR_INFO | _AUTH_ERROR_CODES | {"contextWindowExceeded"}):
                return code
    return "unknown"


def _errlog_ts() -> str:
    import datetime as _dt
    return _dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


class CodexProviderError(RuntimeError):
    code = "codex_provider_error"

    def __init__(
        self,
        message: str = "provider operation failed",
        *,
        accepted: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message if message in {"provider operation failed", "ambiguous provider failure"} else self.code)
        self.detail = message  # errlog2: diagnostic only; str() unchanged
        self.accepted = accepted
        self.output_seen = False
        self.structured_code: str | int = {
            "app-server response frame too large": "frame_too_large",
            "app-server response timed out": "read_timeout",
            "app-server write timed out": "write_timeout",
            "app-server notification queue overflow": "notification_count_limit",
            "app-server notification byte budget exceeded": "notification_byte_limit",
            "app-server response malformed": "malformed_frame",
            "app-server notification malformed": "malformed_frame",
            "app-server response id mismatch": "response_id_mismatch",
        }.get(message, self.code)
        self.diagnostics: dict[str, Any] = {}
        self.status_code = status_code if type(status_code) is int and 100 <= status_code <= 599 else None


class UnsupportedCapability(CodexProviderError):
    code = "unsupported_capability"


class InputFrameTooLarge(UnsupportedCapability):
    code = "codex_input_too_large"


class InputTextTooLong(UnsupportedCapability):
    """Pinned CLI rejected the aggregate turn text before acceptance."""

    code = "codex_input_too_long"
    MAX_CHARACTERS = 1_048_576
    RPC_MESSAGE = f"Input exceeds the maximum length of {MAX_CHARACTERS} characters."


class ToolExecutionError(UnsupportedCapability):
    """A tool/function event crossed the Codex no-nested-tools boundary."""

    code = "tool_output_seen"

    def __init__(self) -> None:
        super().__init__("Codex tool output is not replayable", accepted=True)


class IrreversibleProviderFailure(ToolExecutionError):
    code = "irreversible_action"


class ProtocolError(CodexProviderError):
    code = "protocol_error"


@contextmanager
def _lock_until(lock: Any, deadline: float | None):
    """Acquire a protocol lock without exceeding an admission deadline."""
    if deadline is None:
        with lock:
            yield
        return
    remaining = float(deadline) - time.monotonic()
    if not lock.acquire(timeout=max(0.0, remaining)):
        raise ProtocolError("provider operation timed out")
    try:
        yield
    finally:
        lock.release()


class RateLimitedProviderFailure(CodexProviderError):
    """A structured pre-output upstream rate/overload failure."""

    code = "rate_limited"

    def __init__(self, *, status_code: int | None = None) -> None:
        super().__init__(status_code=status_code)


class UsageLimitProviderFailure(CodexProviderError):
    """A structured pre-output account quota failure."""

    code = "usage_limit"

    def __init__(self, *, status_code: int | None = None) -> None:
        super().__init__(status_code=status_code)


class TerminalProviderFailure(CodexProviderError):
    """A turn ended without a validated successful terminal status."""

    code = "turn_failed"

    def __init__(self) -> None:
        super().__init__(accepted=True)


class AuthenticationProviderFailure(CodexProviderError):
    """An explicit upstream authentication denial; requires operator recovery."""

    code = "authentication_error"


class AmbiguousProviderFailure(CodexProviderError):
    code = "ambiguous_provider_failure"

    def __init__(self, message: str = "ambiguous provider failure") -> None:
        super().__init__(message, accepted=True)


ToolOutputError = ToolExecutionError


_USAGE_LIMIT_ERROR_INFO = frozenset({"usageLimitExceeded", "sessionBudgetExceeded"})
_RATE_LIMIT_ERROR_INFO = frozenset({"serverOverloaded", "responseTooManyFailedAttempts"})
_AUTH_ERROR_CODES = frozenset({"unauthorized", "invalid_grant", "forbidden", "auth_revoked", "authentication_revoked", "token_revoked"})
_STRUCTURED_ERROR_INFO_KEYS = frozenset({"codexErrorInfo", "errorType"})


def _safe_status_code(value: Any) -> int | None:
    if type(value) is int and 100 <= value <= 599:
        return value
    return None


_NOT_INITIALIZED_ERROR_CODE = -32600

# A "Not initialized" JSON-RPC error means the transport is talking to a child
# that never received the handshake. Only these request types are safe to
# replay after re-initializing; `turn/start` in particular is never retried.
_IDEMPOTENT_BEFORE_TURN_METHODS = frozenset(
    {
        "account/read",
        "account/rateLimits/read",
        "model/list",
        "thread/start",
    }
)


def _is_idempotent_before_turn(method: Any) -> bool:
    if not isinstance(method, str):
        return False
    if method.startswith("turn/"):
        return False
    return method in _IDEMPOTENT_BEFORE_TURN_METHODS


def _is_not_initialized_error(value: Any) -> bool:
    """Detect the JSON-RPC "Not initialized" rejection without leaking detail."""
    if not isinstance(value, Mapping):
        return False
    candidates: list[Mapping[str, Any]] = [value]
    nested = value.get("error")
    if isinstance(nested, Mapping):
        candidates.append(nested)
    for candidate in candidates:
        # -32600 alone is generic "Invalid Request"; require both the code and
        # Codex's exact handshake-rejection message before treating it as a
        # pre-execution rejection that is safe to recover from.
        code = candidate.get("code")
        message = candidate.get("message")
        if (
            type(code) is int
            and code == _NOT_INITIALIZED_ERROR_CODE
            and isinstance(message, str)
            and message.strip().lower() == "not initialized"
        ):
            return True
    return False


class _NotInitializedFailure(CodexProviderError):
    """Internal marker for a structured "Not initialized" request rejection."""


def _classify_structured_failure(value: Any) -> CodexProviderError | None:
    """Classify only official, bounded error fields; never inspect messages."""
    if not isinstance(value, Mapping):
        return None

    candidates: list[Mapping[str, Any]] = [value]
    data = value.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
        nested = data.get("error")
        if isinstance(nested, Mapping):
            candidates.append(nested)
    nested = value.get("error")
    if isinstance(nested, Mapping):
        candidates.append(nested)

    for candidate in candidates:
        status_code = _safe_status_code(candidate.get("httpStatusCode"))
        if status_code is None:
            status_code = _safe_status_code(candidate.get("statusCode"))
        if status_code is None and type(candidate.get("code")) is int and candidate.get("code") in {401, 403, 429}:
            status_code = candidate["code"]
        code = candidate.get("code")
        if (isinstance(code, str) and code in _AUTH_ERROR_CODES) or status_code in {401, 403}:
            return AuthenticationProviderFailure(status_code=status_code)

        for key in _STRUCTURED_ERROR_INFO_KEYS:
            info = candidate.get(key)
            if isinstance(info, str):
                if info in _AUTH_ERROR_CODES:
                    return AuthenticationProviderFailure(status_code=status_code)
                if info in _USAGE_LIMIT_ERROR_INFO:
                    return UsageLimitProviderFailure(status_code=status_code)
                if info in _RATE_LIMIT_ERROR_INFO:
                    return RateLimitedProviderFailure(status_code=status_code)
            elif isinstance(info, Mapping):
                # Official CodexErrorInfo object variants are discriminated by
                # one of these exact keys and may contain httpStatusCode.
                for info_key in _USAGE_LIMIT_ERROR_INFO:
                    if info_key in info:
                        nested_status = _safe_status_code(info[info_key].get("httpStatusCode")) if isinstance(info[info_key], Mapping) else None
                        return UsageLimitProviderFailure(status_code=nested_status or status_code)
                for info_key in _RATE_LIMIT_ERROR_INFO:
                    if info_key in info:
                        nested_status = _safe_status_code(info[info_key].get("httpStatusCode")) if isinstance(info[info_key], Mapping) else None
                        return RateLimitedProviderFailure(status_code=nested_status or status_code)

        if status_code == 429:
            return RateLimitedProviderFailure(status_code=status_code)
    return None


def _classify_turn_failure(event: Mapping[str, Any]) -> CodexProviderError | None:
    params = _nested_params(event)
    turn = params.get("turn")
    candidates = [turn, params] if isinstance(turn, Mapping) else [params]
    for candidate in candidates:
        error = candidate.get("error")
        failure = _classify_structured_failure(error)
        if failure is not None:
            failure.structured_code = _structured_code(error)
            return failure
        if error or candidate.get("codexErrorInfo") is not None:
            failure = TerminalProviderFailure()
            failure.structured_code = _structured_code(error or candidate)
            return failure
    if _StreamingResponse._is_terminal(event):
        # Legacy injected events contain no turn record. Official records must
        # explicitly complete; failed/interrupted/unknown statuses never stop.
        if isinstance(turn, Mapping):
            if turn.get("status") != "completed":
                return TerminalProviderFailure()
        elif "status" in params and params["status"] != "completed":
            return TerminalProviderFailure()
    return None


@dataclass(frozen=True, slots=True)
class ProviderState:
    authenticated: bool
    entitled_models: tuple[str, ...] = ()
    remaining_fraction: float | None = None
    reset_at: float | None = None


class CodexSubprocessTransport:
    """Small, protocol-only transport for an isolated Codex app-server.

    The app-server speaks one JSON object per line on stdio. This transport
    owns no authentication state: OAuth storage remains on the app-server
    side. Requests are serialized because this adapter's wire is
    request/response rather than multiplexed.
    """

    INHERITED_ENV_ALLOWLIST = frozenset({"PATH", "LANG", "LC_ALL", "LC_CTYPE"})
    ENV_ALLOWLIST = INHERITED_ENV_ALLOWLIST | {"CODEX_HOME"}
    MAX_PENDING_NOTIFICATIONS = 256
    MAX_PENDING_NOTIFICATION_BYTES = 8 * 1024 * 1024
    containment_verified = False
    MAX_ARG_COUNT = 16
    MAX_ARG_LENGTH = 512
    MAX_ENV_KEY_LENGTH = 64
    MAX_ENV_VALUE_LENGTH = 512
    # PATH is a list of bounded directory names rather than an opaque value.
    # Keep its dedicated limit large enough for a normal developer machine,
    # while refusing to pass arbitrarily large inherited environment data to
    # the app-server.
    MAX_PATH_INPUT_LENGTH = 16 * 1024
    MAX_PATH_LENGTH = 4 * 1024
    MAX_PATH_ENTRIES = 64
    MAX_PATH_ENTRY_LENGTH = 512
    MAX_FRAME_BYTES = 4 * 1024 * 1024
    FRAME_ENVELOPE_RESERVE = 1024

    _client_tool_names: frozenset[str] = frozenset()
    _client_tool_thread: str | None = None

    def set_client_tools(self, thread_id: str, names: Iterable[str]) -> None:
        self._client_tool_thread = thread_id
        self._client_tool_names = frozenset(names)

    def _is_client_tool_message(self, message: Mapping[str, Any]) -> bool:
        params = message.get("params")
        if not isinstance(params, Mapping) or params.get("threadId") != self._client_tool_thread:
            return False
        if message.get("method") == "item/tool/call" and "id" in message:
            item = params
        elif message.get("method") == "item/started" and "id" not in message:
            item = params.get("item")
            if not isinstance(item, Mapping) or item.get("type") != "dynamicToolCall":
                return False
        else:
            return False
        return item.get("tool") in self._client_tool_names and item.get("namespace") is None

    def __init__(
        self,
        argv: Iterable[str],
        *,
        cwd: Any = None,
        env: Mapping[str, str] | None = None,
        enabled: bool = False,
        allowed_executables: Iterable[str] = (),
        allowed_argv: Iterable[Iterable[str]] | None = None,
        argv_allowlist: Iterable[Iterable[str]] | None = None,
        response_timeout: float = 5.0,
        turn_timeout: float = 300.0,
        # Codex echoes the full input in userMessage notifications.
        max_frame_bytes: int = 4_194_304,
        auth_home: Any = None,
    ) -> None:
        values = tuple(argv)
        self._validate_argv_shape(values)
        if not isinstance(enabled, bool):
            raise ValueError("app-server enabled must be a boolean")
        if allowed_argv is not None and argv_allowlist is not None:
            raise ValueError("provide only one app-server argv allowlist")
        raw_argv_allowlist = allowed_argv if allowed_argv is not None else argv_allowlist
        self.argv = values
        self.cwd = cwd
        if cwd is not None and (not isinstance(cwd, (str, os.PathLike)) or not os.fspath(cwd)):
            raise ValueError("app-server cwd must be an absolute path")
        if cwd is not None and not os.path.isabs(os.fspath(cwd)):
            raise ValueError("app-server cwd must be an absolute path")
        self.enabled = enabled
        self.response_timeout = self._bounded_timeout(response_timeout)
        self.turn_timeout = self._bounded_turn_timeout(turn_timeout)
        self.max_frame_bytes = self._bounded_frame_size(max_frame_bytes)
        self.auth_home = self._validate_auth_home(auth_home) if auth_home is not None else None
        if enabled and self.auth_home is None:
            raise ValueError("enabled app-server transport requires auth_home")
        additions = dict(env or {})
        if self.auth_home is not None:
            if "CODEX_HOME" in additions and os.path.realpath(additions["CODEX_HOME"]) != self.auth_home:
                raise ValueError("app-server CODEX_HOME does not match auth_home")
            additions["CODEX_HOME"] = self.auth_home
        self.env = self._build_env(additions)
        self._allowed_executables: frozenset[str] = frozenset()
        self._allowed_argv: frozenset[tuple[str, ...]] = frozenset()
        self._executable_signatures: dict[str, tuple[int, int, int]] = {}
        if enabled:
            self._allowed_executables = self._canonical_allowlist(allowed_executables)
            if not self._allowed_executables:
                raise ValueError("enabled app-server transport requires an executable allowlist")
            if raw_argv_allowlist is None:
                raise ValueError("enabled app-server transport requires an argv allowlist")
            self._allowed_argv = frozenset(
                self._canonical_argv(entry) for entry in raw_argv_allowlist
            )
            if not self._allowed_argv:
                raise ValueError("enabled app-server transport requires an argv allowlist")
            if any(entry[0] not in self._allowed_executables for entry in self._allowed_argv):
                raise ValueError("app-server argv executable is not allowlisted")
            for executable in self._allowed_executables:
                self._executable_signatures[executable] = self._signature(executable)
        self._diagnostic_context: dict[str, Any] = {}
        self._diagnostic_method = "unknown"
        self._diagnostic_phase = "idle"
        self._last_frame_bytes = 0
        self._max_observed_frame_bytes = 0
        self._process: subprocess.Popen[bytes] | None = None
        self._recovery_generation = 0
        self._read_buffer = bytearray()
        self._next_id = 0
        self._last_response_id = 0
        self._lock = threading.RLock()
        self._notifications: deque[Mapping[str, Any]] = deque(maxlen=self.MAX_PENDING_NOTIFICATIONS)
        self._request_written_bytes = 0
        self._notification_bytes = 0
        self._notification_thread: str | None = None
        self._notification_turn: str | None = None

    def set_diagnostic_context(self, trace_id: str, account_hash: str) -> None:
        self._diagnostic_context = {
            "trace_id": _diagnostic_token(trace_id, 128),
            "account_hash": account_hash if re.fullmatch(r"h:[0-9a-f]{16}", account_hash or "") else "unknown",
        }
        self._last_frame_bytes = self._max_observed_frame_bytes = 0

    def diagnostic_fields(self) -> dict[str, Any]:
        return {
            "trace_id": self._diagnostic_context.get("trace_id", "unknown"),
            "account_hash": self._diagnostic_context.get("account_hash", "unknown"),
            "method": _diagnostic_token(self._diagnostic_method),
            "phase": self._diagnostic_phase,
            "frame_bytes": self._max_observed_frame_bytes,
            "last_frame_bytes": self._last_frame_bytes,
            "queue_depth": len(self._notifications),
            "queue_bytes": self._notification_bytes,
        }

    def _record_failure(self, error: CodexProviderError) -> None:
        error.diagnostics = {**self.diagnostic_fields(), "structured_code": error.structured_code,
                             "accepted": error.accepted, "output_seen": error.output_seen}
        LOGGER.warning("codex_transport_failure %s", json.dumps(error.diagnostics, sort_keys=True))

    def _record_frame_size(self, size: int) -> None:
        self._last_frame_bytes = size
        self._max_observed_frame_bytes = max(self._max_observed_frame_bytes, size)

    @staticmethod
    def _validate_auth_home(value: Any) -> str:
        if not isinstance(value, (str, os.PathLike)) or not os.path.isabs(os.fspath(value)):
            raise ValueError("app-server auth_home must be an absolute directory")
        path = os.path.realpath(os.fspath(value))
        if not os.path.isdir(path):
            raise ValueError("app-server auth_home must be an existing directory")
        return path

    @classmethod
    def _validate_argv_shape(cls, values: tuple[str, ...]) -> None:
        if not 1 <= len(values) <= cls.MAX_ARG_COUNT:
            raise ValueError("app-server argv has an invalid shape")
        for value in values:
            if (
                not isinstance(value, str)
                or not value
                or len(value) > cls.MAX_ARG_LENGTH
                or "\x00" in value
                or "\n" in value
                or "\r" in value
            ):
                raise ValueError("app-server argv has an invalid shape")

    @classmethod
    def _bounded_timeout(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("app-server response_timeout must be numeric")
        value = float(value)
        if not math.isfinite(value) or not 0.05 <= value <= 60.0:
            raise ValueError("app-server response_timeout is out of bounds")
        return value

    @classmethod
    def _bounded_turn_timeout(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("app-server turn_timeout must be numeric")
        value = float(value)
        if not math.isfinite(value) or not 1.0 <= value <= 86_400.0:
            raise ValueError("app-server turn_timeout is out of bounds")
        return value

    @classmethod
    def _bounded_frame_size(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("app-server max_frame_bytes must be an integer")
        if not 64 <= value <= cls.MAX_FRAME_BYTES:
            raise ValueError("app-server max_frame_bytes is out of bounds")
        return value

    @classmethod
    def _build_env(cls, additions: Mapping[str, str] | None) -> dict[str, str]:
        if additions is not None and not isinstance(additions, Mapping):
            raise ValueError("app-server env must be a mapping")
        result: dict[str, str] = {}
        for key in cls.INHERITED_ENV_ALLOWLIST:
            value = os.environ.get(key)
            if value is None and key == "PATH":
                value = os.defpath
            if value is not None:
                result[key] = cls._normalize_path(value) if key == "PATH" else cls._validate_env_value(key, value)
        for key, value in (additions or {}).items():
            if not isinstance(key, str) or key not in cls.ENV_ALLOWLIST:
                raise ValueError("app-server env key is not allowlisted")
            result[key] = cls._normalize_path(value) if key == "PATH" else cls._validate_env_value(key, value)
        if "PATH" not in result:
            result["PATH"] = cls._normalize_path(os.defpath)
        return result

    @classmethod
    def _normalize_path(cls, value: Any) -> str:
        """Return a bounded, absolute-entry-only PATH for the child process.

        PATH is the only inherited value that is routinely longer than the
        generic environment bound.  It is still treated as untrusted input:
        relative entries are discarded (so the child cannot resolve tools
        from its cwd), duplicate entries are removed, and both the entry and
        aggregate sizes are bounded.  The system default path is retained as
        a fallback so a malformed or overlong host PATH never prevents a
        safe app-server launch.
        """
        if not isinstance(value, str) or "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError("app-server env value for 'PATH' is invalid")

        candidates: list[str] = []
        seen: set[str] = set()

        def add_entry(entry: str) -> None:
            if (
                not entry
                or not os.path.isabs(entry)
                or len(entry) > cls.MAX_PATH_ENTRY_LENGTH
            ):
                return
            normalized = os.path.normpath(entry)
            if normalized in seen or len(candidates) >= cls.MAX_PATH_ENTRIES:
                return
            candidate_length = len(normalized) if not candidates else len(normalized) + 1
            if len(os.pathsep.join(candidates)) + candidate_length > cls.MAX_PATH_LENGTH:
                return
            seen.add(normalized)
            candidates.append(normalized)

        # A very large inherited string is not split or copied into the child;
        # use the bounded system default and then apply the same normalization.
        source = value if len(value) <= cls.MAX_PATH_INPUT_LENGTH else os.defpath
        for entry in source.split(os.pathsep):
            add_entry(entry)
        for entry in os.defpath.split(os.pathsep):
            add_entry(entry)
        return os.pathsep.join(candidates) or os.defpath

    @classmethod
    def _validate_env_value(cls, key: str, value: Any) -> str:
        if (
            not isinstance(value, str)
            or len(key) > cls.MAX_ENV_KEY_LENGTH
            or len(value) > cls.MAX_ENV_VALUE_LENGTH
            or "\x00" in value
            or "\n" in value
            or "\r" in value
        ):
            raise ValueError(f"app-server env value for {key!r} is invalid")
        return value

    @staticmethod
    def _signature(path: str) -> tuple[int, int, int]:
        try:
            stat = os.stat(path)
        except OSError:
            raise ValueError("app-server executable is unavailable") from None
        return (int(stat.st_dev), int(stat.st_ino), int(stat.st_mode))

    @classmethod
    def _canonical_executable(cls, value: Any) -> str:
        if not isinstance(value, str) or not os.path.isabs(value):
            raise ValueError("app-server executable must be an absolute path")
        try:
            path = os.path.realpath(value)
            if not os.path.isfile(path) or not os.access(path, os.X_OK):
                raise ValueError("app-server executable is unavailable")
        except (OSError, ValueError):
            raise ValueError("app-server executable is unavailable") from None
        return path

    @classmethod
    def _canonical_allowlist(cls, values: Iterable[str]) -> frozenset[str]:
        try:
            entries = tuple(values)
        except TypeError:
            raise ValueError("app-server executable allowlist is invalid") from None
        return frozenset(cls._canonical_executable(value) for value in entries)

    @classmethod
    def _canonical_argv(cls, values: Iterable[str]) -> tuple[str, ...]:
        entry = tuple(values)
        cls._validate_argv_shape(entry)
        return (cls._canonical_executable(entry[0]), *entry[1:])

    def _validated_launch_argv(self) -> tuple[str, ...]:
        if not self.enabled:
            raise ProtocolError("app-server transport disabled")
        try:
            candidate = self._canonical_argv(self.argv)
        except (TypeError, ValueError) as _original_error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "app-server executable is not allowlisted", type(_original_error).__name__, _redact_error_message(_original_error))
            raise ProtocolError("app-server executable is not allowlisted") from None
        if candidate[0] not in self._allowed_executables or candidate not in self._allowed_argv:
            raise ProtocolError("app-server executable or argv is not allowlisted")
        try:
            if self._signature(candidate[0]) != self._executable_signatures[candidate[0]]:
                raise ProtocolError("app-server executable changed")
        except (KeyError, ValueError) as _original_error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "app-server executable changed", type(_original_error).__name__, _redact_error_message(_original_error))
            raise ProtocolError("app-server executable changed") from None
        return candidate

    @staticmethod
    def _source_boundary() -> Path:
        source_path = Path(__file__).resolve()
        for candidate in (source_path.parent, *source_path.parents):
            if (candidate / ".git").exists():
                return candidate
        return source_path.parent.parent

    @classmethod
    def _validated_launch_cwd(cls, value: Any) -> str | None:
        if value is None:
            return None
        try:
            raw = os.fspath(value)
            if not isinstance(raw, str) or not os.path.isabs(raw) or "\x00" in raw:
                raise ValueError
            lexical = Path(os.path.abspath(raw))
            resolved = Path(os.path.realpath(os.fspath(lexical)))
            boundary = cls._source_boundary()
            if cls._is_within(lexical, boundary) or cls._is_within(resolved, boundary):
                raise ValueError
            if not resolved.is_dir():
                raise ValueError
        except (OSError, RuntimeError, TypeError, ValueError) as _original_error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "app-server cwd is unavailable", type(_original_error).__name__, _redact_error_message(_original_error))
            raise ProtocolError("app-server cwd is unavailable") from None
        # Passing the canonical directory prevents a symlink retarget between
        # validation and Popen from changing the process working directory.
        return os.fspath(resolved)

    @staticmethod
    def _is_within(path: Path, boundary: Path) -> bool:
        try:
            path.relative_to(boundary)
        except ValueError:
            return False
        return True

    def _ensure_process(self) -> subprocess.Popen[bytes]:
        process = self._process
        if process is not None and process.poll() is None:
            return process
        if process is not None:
            self._close_process()
        argv = self._validated_launch_argv()
        cwd = self._validated_launch_cwd(self.cwd)
        stderr_target: Any = subprocess.DEVNULL
        stderr_handle = None
        try:
            log_dir = Path(os.path.expanduser("~/.citadel/logs"))
            log_dir.mkdir(parents=True, exist_ok=True)
            stderr_handle = open(log_dir / "codex-app-server.err.log", "ab", buffering=0)
            stderr_target = stderr_handle
        except Exception as error:
            LOGGER.warning("Codex app-server stderr log unavailable: error_type=%s error=%s",
                           type(error).__name__, _redact_error_message(error))
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=dict(self.env),
                stdin=subprocess.PIPE,
                bufsize=0,
                stdout=subprocess.PIPE,
                stderr=stderr_target,
                shell=False,
                # Own process group so the real codex binary under the node
                # wrapper can be signalled as a unit and never orphaned.
                start_new_session=True,
            )
        except Exception as error:
            LOGGER.warning("Codex app-server spawn failed: error_type=%s error=%s",
                           type(error).__name__, _redact_error_message(error))
            raise ProtocolError("app-server process unavailable") from None
        finally:
            # The child holds its own dup of the fd; close the parent's copy
            # immediately so respawns never leak a log handle.
            if stderr_handle is not None:
                try:
                    stderr_handle.close()
                except Exception:
                    pass
        self._process = process
        # start_new_session=True makes the child its own group leader; record
        # the group now so cleanup still reaches descendants after the wrapper
        # itself has exited.
        self._process_pgid = getattr(process, "pid", None)
        return process

    def _read_frame(self, process: subprocess.Popen[bytes], *, deadline: float | None = None) -> bytes:
        if process.stdout is None:
            raise ProtocolError("app-server pipes unavailable")
        selector = selectors.DefaultSelector()
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            deadline = deadline if deadline is not None else time.monotonic() + self.response_timeout
            while True:
                if time.monotonic() >= deadline:
                    raise ProtocolError("app-server response timed out")
                newline = self._read_buffer.find(b"\n")
                if newline >= 0:
                    frame = bytes(self._read_buffer[:newline])
                    del self._read_buffer[: newline + 1]
                    frame = frame[:-1] if frame.endswith(b"\r") else frame
                    self._record_frame_size(len(frame))
                    if len(frame) > self.max_frame_bytes:
                        raise ProtocolError("app-server response frame too large")
                    return frame
                if len(self._read_buffer) > self.max_frame_bytes:
                    if not (len(self._read_buffer) == self.max_frame_bytes + 1 and self._read_buffer.endswith(b"\r")):
                        self._record_frame_size(len(self._read_buffer))
                        raise ProtocolError("app-server response frame too large")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProtocolError("app-server response timed out")
                if not selector.select(remaining):
                    raise ProtocolError("app-server response timed out")
                chunk_size = min(4096, self.max_frame_bytes + 2 - len(self._read_buffer))
                try:
                    chunk = os.read(process.stdout.fileno(), chunk_size)
                except Exception as _original_error:
                    LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "app-server response read failed", type(_original_error).__name__, _redact_error_message(_original_error))
                    raise ProtocolError("app-server response read failed") from None
                if not chunk:
                    raise ProtocolError("app-server response unavailable")
                self._read_buffer.extend(chunk)
        finally:
            selector.close()

    def _write_frame(self, process: subprocess.Popen[bytes], data: bytes, *, deadline: float) -> None:
        """Write to the owned pipe without blocking past this RPC's deadline."""
        if process.stdin is None:
            raise ProtocolError("app-server pipes unavailable")
        fd = process.stdin.fileno()
        os.set_blocking(fd, False)
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_WRITE)
            pending = memoryview(data)
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ProtocolError("app-server write timed out")
                try:
                    written = os.write(fd, pending[:65536])
                except BlockingIOError:
                    continue
                if written <= 0:
                    raise ProtocolError("app-server write unavailable")
                self._request_written_bytes += written
                pending = pending[written:]

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> Mapping[str, Any]:
        if not isinstance(method, str) or not method:
            raise ValueError("app-server method is required")
        request_deadline = None if deadline is None else float(deadline)
        with _lock_until(self._lock, request_deadline):
            if request_deadline is not None and time.monotonic() >= request_deadline:
                raise ProtocolError("app-server response timed out")
            process = self._ensure_process()
            if process.stdin is None or process.stdout is None:
                self._close_process(deadline=request_deadline)
                raise ProtocolError("app-server pipes unavailable")
            self._next_id += 1
            request_id = self._next_id
            request = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                request["params"] = dict(params)
            # Thread startup can exceed the normal RPC budget while the app server provisions it.
            response_timeout = 30.0 if method == "thread/start" else self.response_timeout
            response_deadline = min(
                time.monotonic() + response_timeout,
                request_deadline,
            ) if request_deadline is not None else time.monotonic() + response_timeout
            if method == "turn/start":
                self._retire_notifications()
                self._notification_thread = (params or {}).get("threadId")
            self._request_written_bytes = 0
            self._diagnostic_method = method
            self._diagnostic_phase = "rpc_write"
            try:
                encoded = (json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8")
                self._write_frame(process, encoded, deadline=response_deadline)
                self._diagnostic_phase = "rpc_read"
                while True:
                    frame = self._read_frame(process, deadline=response_deadline)
                    response = json.loads(frame.decode("utf-8"))
                    if not isinstance(response, Mapping):
                        raise ProtocolError("app-server response unavailable")
                    incoming_method = response.get("method")
                    if isinstance(incoming_method, str) and incoming_method:
                        if self._is_client_tool_message(response):
                            self._queue_notification(response)
                            continue
                        if self._is_unsafe_message(response):
                            raise ToolExecutionError()
                        if "id" in response:
                            self._deny_server_request(process, response.get("id"), deadline=response_deadline)
                        else:
                            self._queue_notification(response)
                        continue
                    break
            except ProtocolError as error:
                error.accepted = method == "turn/start" and self._request_written_bytes > 0
                self._record_failure(error)
                self._close_process(deadline=response_deadline)
                raise
            except CodexProviderError as error:
                self._record_failure(error)
                self._close_process(deadline=response_deadline)
                raise
            except Exception:
                error = ProtocolError("app-server response malformed", accepted=method == "turn/start" and self._request_written_bytes > 0)
                self._record_failure(error)
                self._close_process(deadline=response_deadline)
                raise error from None
            response_id = response.get("id")
            if type(response_id) is not int or response_id != request_id or response_id <= self._last_response_id:
                error = ProtocolError("app-server response id mismatch", accepted=method == "turn/start")
                self._record_failure(error)
                self._close_process(deadline=response_deadline)
                raise error
            self._last_response_id = response_id
            # Accept both the compact adapter shape and JSON-RPC's
            # {"id": n, "result": {...}} envelope.
            result = response.get("result")
            if method == "turn/start":
                turn = (result if isinstance(result, Mapping) else response).get("turn")
                turn_id = turn.get("id") if isinstance(turn, Mapping) else None
                if "error" in response or not isinstance(turn_id, str) or not turn_id:
                    self._retire_notifications()
                else:
                    self._notification_turn = turn_id
                    pending = self.drain_notifications()
                    for message in pending:
                        self._queue_notification(message)
            if isinstance(result, Mapping) and "error" not in response:
                return result
            return response

    @staticmethod
    def _is_unsafe_message(message: Mapping[str, Any]) -> bool:
        normalized = re.sub(r"[^a-z0-9]", "", str(message.get("method", "")).lower())
        if any(marker in normalized for marker in (
            "approval", "toolcall", "tooloutput", "functioncall", "commandexecution",
            "execcommand", "filechange", "patchapply", "computercall",
        )):
            return True
        params = message.get("params")
        item = params.get("item") if isinstance(params, Mapping) else None
        item_type = re.sub(r"[^a-z0-9]", "", str(item.get("type", "")).lower()) if isinstance(item, Mapping) else ""
        return item_type in {
            "commandexecution", "filechange", "mcptoolcall", "dynamictoolcall",
            "websearch", "computertoolcall", "imagengeneration", "collabtoolcall",
        }

    def _queue_notification(self, message: Mapping[str, Any]) -> None:
        # Metadata is read explicitly by the pool. Global state notifications
        # and events for retired threads/turns have no live consumer here.
        params = message.get("params")
        if not self._notification_thread or not isinstance(params, Mapping):
            return
        if params.get("threadId") != self._notification_thread:
            return
        turn = params.get("turn")
        turn_id = params.get("turnId", turn.get("id") if isinstance(turn, Mapping) else None)
        if not isinstance(turn_id, str) or not turn_id:
            return
        if self._notification_turn is not None and turn_id != self._notification_turn:
            return
        size = self._notification_size(message)
        if len(self._notifications) >= self.MAX_PENDING_NOTIFICATIONS:
            raise ProtocolError("app-server notification queue overflow")
        if self._notification_bytes + size > self.MAX_PENDING_NOTIFICATION_BYTES:
            raise ProtocolError("app-server notification byte budget exceeded")
        self._notifications.append(dict(message))
        self._notification_bytes += size

    @staticmethod
    def _notification_size(message: Mapping[str, Any]) -> int:
        return len(json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    def _retire_notifications(self) -> None:
        self._notifications.clear()
        self._notification_bytes = 0
        self._notification_thread = None
        self._notification_turn = None

    def _deny_server_request(self, process: subprocess.Popen[bytes], request_id: Any, *, deadline: float) -> None:
        if process.stdin is None:
            raise ProtocolError("app-server pipes unavailable")
        denial = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "server requests are disabled"},
        }
        self._write_frame(process, (json.dumps(denial, separators=(",", ":")) + "\n").encode("utf-8"), deadline=deadline)

    def drain_notifications(self) -> tuple[Mapping[str, Any], ...]:
        with self._lock:
            notifications = tuple(self._notifications)
            self._notifications.clear()
            self._notification_bytes = 0
            return notifications

    @staticmethod
    def _notification_matches(message: Mapping[str, Any], thread_id: str, turn_id: str) -> bool:
        params = message.get("params")
        if not isinstance(params, Mapping) or params.get("threadId") != thread_id:
            return False
        candidate_turn = params.get("turnId")
        turn = params.get("turn")
        if candidate_turn is None and isinstance(turn, Mapping):
            candidate_turn = turn.get("id")
        return candidate_turn == turn_id

    def iter_turn_events(self, thread_id: str, turn_id: str, *, deadline: float | None = None) -> Iterator[Mapping[str, Any]]:
        """Yield only this serialized turn's events; retire ownership on close."""
        deadline = deadline if deadline is not None else time.monotonic() + self.turn_timeout
        with _lock_until(self._lock, deadline):
            self._notification_thread = thread_id
            self._notification_turn = turn_id
            self._diagnostic_method = "turn/events"
            self._diagnostic_phase = "generation"
            try:
                if time.monotonic() >= deadline:
                    error = ProtocolError("app-server response timed out", accepted=True)
                    self._record_failure(error)
                    self._close_process(deadline=deadline)
                    raise error
                process = self._ensure_process()
                while True:
                    if time.monotonic() >= deadline:
                        error = ProtocolError("app-server response timed out", accepted=True)
                        self._record_failure(error)
                        self._close_process(deadline=deadline)
                        raise error
                    if self._notifications:
                        message = self._notifications.popleft()
                        self._notification_bytes = max(0, self._notification_bytes - self._notification_size(message))
                    else:
                        try:
                            frame = self._read_frame(process, deadline=deadline)
                            message = json.loads(frame.decode("utf-8"))
                        except ProtocolError as error:
                            error.accepted = True
                            self._record_failure(error)
                            self._close_process(deadline=deadline)
                            raise
                        except Exception:
                            error = ProtocolError("app-server notification malformed", accepted=True)
                            self._record_failure(error)
                            self._close_process(deadline=deadline)
                            raise error from None
                    if not isinstance(message, Mapping) or not isinstance(message.get("method"), str):
                        error = ProtocolError("unexpected app-server response", accepted=True)
                        self._record_failure(error)
                        self._close_process(deadline=deadline)
                        raise error
                    if self._is_client_tool_message(message):
                        if not self._notification_matches(message, thread_id, turn_id):
                            raise ToolExecutionError()
                        yield message
                        continue
                    if self._is_unsafe_message(message):
                        raise ToolExecutionError()
                    if "id" in message:
                        self._deny_server_request(process, message.get("id"), deadline=deadline)
                        continue
                    if not self._notification_matches(message, thread_id, turn_id):
                        # No other turn can own this serialized transport.
                        continue
                    yield message
                    if message.get("method") == "turn/completed":
                        return
            finally:
                self._retire_notifications()

    def notify(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        if not isinstance(method, str) or not method:
            raise ValueError("app-server notification method is required")
        deadline = deadline if deadline is not None else time.monotonic() + self.response_timeout
        with _lock_until(self._lock, deadline):
            if time.monotonic() >= deadline:
                raise ProtocolError("app-server write timed out")
            process = self._ensure_process()
            if process.stdin is None:
                self._close_process(deadline=deadline)
                raise ProtocolError("app-server pipes unavailable")
            message = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = dict(params)
            try:
                self._write_frame(process, (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"), deadline=deadline)
            except Exception as _original_error:
                LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "app-server notification write failed", type(_original_error).__name__, _redact_error_message(_original_error))
                self._close_process(deadline=deadline)
                raise ProtocolError("app-server notification write failed") from None

    @staticmethod
    def _signal_process_group(process: subprocess.Popen[bytes], sig: int) -> bool:
        """Signal the child's own process group.

        The launched `codex` binary is a child of a node wrapper; signalling
        only the direct child leaves the real server running.  Returns False
        when the caller must fall back to the single-process API, including
        the case where the "child group" is actually our own group.
        """
        pid = getattr(process, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return False
        except PermissionError:
            return False
        except OSError:
            return False
        try:
            if pgid == os.getpgrp():
                # Never signal our own process group.
                return False
        except OSError:
            return False
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return False
        except PermissionError:
            return False
        except OSError:
            return False
        return True

    def _close_process(self, *, deadline: float | None = None) -> None:
        process = self._process
        self._process = None
        owned_pgid = getattr(self, "_process_pgid", None)
        self._process_pgid = None
        self._read_buffer.clear()
        self._retire_notifications()
        if process is None:
            return
        self._recovery_generation += 1
        try:
            if process.poll() is None and not self._signal_process_group(process, signal.SIGTERM):
                process.terminate()
        except Exception:
            pass
        # Reserve a bounded reap grace even if the operation already expired.
        # No buffered stdin is retained, so closing pipes cannot flush/block.
        now = time.monotonic()
        cleanup_deadline = min(now + 1.0, max(now + 0.1, deadline)) if deadline is not None else now + 1.0
        wait_timeout = max(0.0, min(0.5, cleanup_deadline - time.monotonic() - 0.1))
        if wait_timeout > 0:
            try:
                process.wait(timeout=wait_timeout)
            except Exception:
                pass
        if process.poll() is None:
            try:
                if not self._signal_process_group(process, signal.SIGKILL):
                    process.kill()
            except Exception:
                pass
            try:
                process.wait(timeout=max(0.0, cleanup_deadline - time.monotonic()))
            except Exception:
                pass
        # Sweep the owned group even when the wrapper already exited: the real
        # codex server may survive its wrapper.  Never signal our own group.
        if (
            isinstance(process, subprocess.Popen)
            and isinstance(owned_pgid, int)
            and owned_pgid > 1
            and owned_pgid == process.pid
        ):
            try:
                if owned_pgid != os.getpgrp():
                    os.killpg(owned_pgid, signal.SIGKILL)
            except Exception:
                pass
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def close(self, *, deadline: float | None = None) -> None:
        with _lock_until(self._lock, deadline):
            had_process = self._process is not None
            self._close_process(deadline=deadline)
            if not had_process:
                # An explicit close is also a recovery boundary when the
                # failed child has already been reaped.
                self._recovery_generation += 1

    def stop_for_client_tool(self) -> None:
        """Do not expose a caller tool until its isolated generation is stopped."""
        with self._lock:
            process = self._process
            self.close()
            if process is not None and process.poll() is None:
                raise AmbiguousProviderFailure()

    @property
    def recovery_generation(self) -> int:
        """Monotonic process/close marker observed by adapter recovery."""
        return self._recovery_generation

    def __enter__(self) -> "CodexSubprocessTransport":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _safe_error(error: Any) -> str:
    return type(error).__name__[:64] if error is not None else "ProviderError"


def _event_type(event: Mapping[str, Any]) -> str:
    value = event.get("type", event.get("method", ""))
    return value if isinstance(value, str) else ""


def _nested_params(event: Mapping[str, Any]) -> Mapping[str, Any]:
    params = event.get("params")
    return params if isinstance(params, Mapping) else event


class _StreamingResponse:
    """Closable iterator owning one accepted app-server turn."""

    def __init__(self, adapter: "CodexProviderAdapter", events: Iterable[Any], *, model: str, thread_id: str, turn_id: str, release_turn: Any = None) -> None:
        self.adapter = adapter
        self.transport = adapter.transport
        self.model = model
        self.thread_id = thread_id
        self.turn_id = turn_id
        self._events = iter(events)
        self._closed = False
        self._terminal = False
        self._terminal_chunk_sent = False
        self._output_seen = False
        self._cancelled = False
        self._events_closed = False
        self._release_turn = release_turn
        self._turn_released = False
        self._diagnostics: dict[str, Any] | None = None

    def _close_events_once(self) -> None:
        if self._events_closed:
            return
        self._events_closed = True
        closer = getattr(self._events, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                # Closing the event iterator is cleanup and must not replace
                # the terminal or provider error already being propagated.
                LOGGER.warning("codex event iterator close failed")
                return

    def _release_once(self) -> None:
        if self._turn_released:
            return
        self._turn_released = True
        self._diagnostics = {**self.adapter.diagnostic_fields(), "accepted": True, "output_seen": self._output_seen}
        if callable(self._release_turn):
            self._release_turn()

    @property
    def diagnostics(self) -> dict[str, Any]:
        return dict(self._diagnostics) if self._diagnostics is not None else self.adapter.diagnostic_fields()

    def __iter__(self) -> "_StreamingResponse":
        return self

    def _cancel_once(self) -> None:
        if self._cancelled or self._terminal:
            return
        self._cancelled = True
        try:
            self.adapter.cancel_turn(self.thread_id, self.turn_id)
        except Exception:
            # Cancellation is cleanup, never a replacement for the original
            # typed/ambiguous failure and never a request-path exception.
            return

    @staticmethod
    def _is_terminal(event: Any) -> bool:
        if not isinstance(event, Mapping):
            return False
        kind = _event_type(event).lower()
        return kind in {"turn.completed", "turn/completed", "turn_complete", "turncomplete"}

    def __next__(self) -> dict[str, Any]:
        if self._closed:
            raise StopIteration
        try:
            while True:
                event = next(self._events)
                if not isinstance(event, Mapping):
                    continue
                call = self.adapter._client_tool_call(event, self.thread_id, self.turn_id)
                if call is not None:
                    self.adapter._stop_for_client_tool(self._events)
                    self._close_events_once()
                    self._terminal = True
                    self._closed = True
                    self._release_once()
                    return {
                        "id": "codex-turn", "object": "chat.completion.chunk", "model": self.model,
                        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, **call}]}, "finish_reason": "tool_calls"}],
                    }
                if self.adapter._client_tool_started(event, self.thread_id, self.turn_id):
                    continue
                if self.adapter._is_tool_event(event):
                    self._close_events_once()
                    self._cancel_once()
                    self.adapter._close_transport()
                    self._closed = True
                    raise ToolExecutionError()
                failure = _classify_turn_failure(event)
                if failure is not None:
                    self._close_events_once()
                    self._terminal = True
                    self._closed = True
                    self._release_once()
                    if self._output_seen:
                        if not isinstance(failure, AuthenticationProviderFailure):
                            ambiguous = AmbiguousProviderFailure()
                            ambiguous.structured_code = failure.structured_code
                            ambiguous.output_seen = True
                            self.adapter._record_failure(ambiguous)
                            raise ambiguous
                        failure.accepted = True
                    failure.output_seen = self._output_seen
                    self.adapter._record_failure(failure)
                    raise failure
                if self._is_terminal(event):
                    self._close_events_once()
                    self._terminal = True
                    self._closed = True
                    self._release_once()
                    if self._terminal_chunk_sent:
                        raise StopIteration
                    self._terminal_chunk_sent = True
                    return {
                        "id": "codex-turn",
                        "object": "chat.completion.chunk",
                        "model": self.model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                delta = self.adapter._delta(event)
                if delta:
                    self._output_seen = True
                    return {
                        "id": "codex-turn",
                        "object": "chat.completion.chunk",
                        "model": self.model,
                        "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}],
                    }
        except StopIteration:
            self._closed = True
            self._close_events_once()
            self._cancel_once()
            self._release_once()
            raise AmbiguousProviderFailure() from None
        except ToolExecutionError:
            self._close_events_once()
            self._cancel_once()
            self.adapter._close_transport()
            self._release_once()
            raise
        except AmbiguousProviderFailure:
            self._close_events_once()
            self._release_once()
            raise
        except (RateLimitedProviderFailure, UsageLimitProviderFailure, AuthenticationProviderFailure, TerminalProviderFailure):
            self._close_events_once()
            self._release_once()
            raise
        except Exception as error:
            failure = AmbiguousProviderFailure()
            failure.structured_code = getattr(error, "structured_code", "unknown")
            failure.diagnostics = getattr(error, "diagnostics", {})
            failure.output_seen = self._output_seen
            self.adapter._record_failure(failure)
            self._closed = True
            self._close_events_once()
            self._cancel_once()
            self._release_once()
            raise failure from None

    def close(self) -> None:
        if self._closed and (self._terminal or self._cancelled):
            return
        self._closed = True
        # The transport iterator owns its RLock while suspended at a yield.
        # Close it before cancellation or turn-release can run.
        self._close_events_once()
        self._cancel_once()
        self._release_once()

    def client_disconnect(self) -> None:
        self.close()

    def __del__(self) -> None:
        # Best-effort safety net for callers that abandon an iterator without
        # explicitly closing it.  All cleanup is idempotent and contained.
        try:
            self.close()
        except Exception:
            return


class CodexProviderAdapter:
    """Map OpenAI-compatible chat requests to one app-server turn."""

    provider_kind = "codex_app_server"
    uses_api_key = False
    MAX_INITIALIZATION_ATTEMPTS = 2

    def __init__(
        self,
        transport: Any = None,
        *,
        supervisor: Any = None,
        client_version: str = "1.0",
        auth_home: Any = None,
        containment_verified: bool | None = None,
    ) -> None:
        self.transport = transport
        self.supervisor = supervisor
        self.client_version = client_version
        if containment_verified is not None and not isinstance(containment_verified, bool):
            raise TypeError("containment_verified must be a boolean or None")
        self.containment_verified = bool(
            getattr(transport, "containment_verified", False)
            if containment_verified is None else containment_verified
        )
        configured_home = auth_home if auth_home is not None else getattr(transport, "auth_home", None)
        self.auth_home = os.path.realpath(os.fspath(configured_home)) if configured_home is not None else None
        self._initialized = False
        self._initialization_error: CodexProviderError | None = None
        # A failed handshake is shared with concurrent callers, but it must
        # not poison the profile forever. Allow one bounded retry after the
        # transport/supervisor has had a chance to recover; a later recovery
        # marker change opens a fresh bounded window.
        self._initialization_attempts = 0
        self._initialization_recovery_token = self._recovery_token()
        self._initialize_lock = threading.RLock()
        self._initialize_event: threading.Event | None = None
        self._active_turn_lock = threading.Lock()
        self._turn_deadline: float | None = None
        self._reasoning_efforts_by_model: dict[str, frozenset[str]] = {}
        self._client_tools: list[dict[str, Any]] = []
        self._diagnostic_context: dict[str, Any] = {}

    def diagnostic_fields(self) -> dict[str, Any]:
        reader = getattr(self.transport, "diagnostic_fields", None)
        return reader() if callable(reader) else dict(self._diagnostic_context)

    def _record_failure(self, error: CodexProviderError, *, method: str = "turn/events", phase: str = "generation") -> None:
        # Keep measurements captured before transport cleanup, where available.
        error.diagnostics = {**self.diagnostic_fields(), "method": method, "phase": phase,
                             **error.diagnostics, "structured_code": error.structured_code,
                             "accepted": error.accepted, "output_seen": error.output_seen}
        LOGGER.warning("codex_provider_failure %s", json.dumps(error.diagnostics, sort_keys=True))

    def __repr__(self) -> str:
        return "CodexProviderAdapter(provider_kind='codex_app_server')"

    def _recovery_token(self) -> tuple[Any, ...]:
        transport_generation = getattr(self.transport, "recovery_generation", None)
        supervisor = self.supervisor
        if supervisor is None:
            supervisor_token: tuple[Any, ...] = ()
        else:
            process = getattr(supervisor, "process", None)
            state = getattr(supervisor, "state", None)
            supervisor_token = (
                getattr(supervisor, "restart_count", None),
                getattr(state, "value", state),
                id(process) if process is not None else None,
            )
        return (transport_generation, *supervisor_token)

    def _request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> Mapping[str, Any]:
        """Send one JSON-RPC request, recovering from a replayed handshake gap."""
        deadline = self._turn_deadline if deadline is None else deadline
        try:
            return self._request_once(method, params, deadline=deadline)
        except _NotInitializedFailure:
            if method == "initialize":
                # The handshake path owns its own bounded retry and transport
                # cleanup; recovering here would recurse into `initialize`.
                raise CodexProviderError("provider operation failed") from None
            # The child was respawned behind the adapter's back and never saw
            # `initialize`. Drop it so the next handshake starts clean.
            LOGGER.warning(
                "[errlog2 %s] Codex provider request rejected as not initialized: method=%s retryable=%s",
                _errlog_ts(), method, _is_idempotent_before_turn(method),
            )
            self._close_transport(reset_initialization=True, deadline=deadline)
            if not _is_idempotent_before_turn(method):
                raise CodexProviderError("provider operation failed") from None
            self._ensure_initialized(deadline=deadline)
            try:
                return self._request_once(method, params, deadline=deadline)
            except _NotInitializedFailure:
                LOGGER.warning(
                    "[errlog2 %s] Codex provider request still not initialized after re-initialize: method=%s result=failed",
                    _errlog_ts(), method,
                )
                self._close_transport(reset_initialization=True, deadline=deadline)
                raise CodexProviderError("provider operation failed") from None

    def _request_once(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> Mapping[str, Any]:
        sender = getattr(self.transport, "request", None)
        if not callable(sender) and callable(self.transport):
            sender = self.transport
        if not callable(sender):
            raise ProtocolError("app-server transport unavailable")
        try:
            # JSON-RPC distinguishes an omitted params member from an empty
            # object. Official schema methods such as account/read reject the
            # latter, so preserve the caller's omission through the adapter.
            payload = None if params is None else dict(params)
            if deadline is None:
                response = sender(method, payload)
            else:
                try:
                    parameters = inspect.signature(sender).parameters.values()
                except (TypeError, ValueError) as _original_error:
                    LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "provider deadline unavailable", type(_original_error).__name__, _redact_error_message(_original_error))
                    raise ProtocolError("provider deadline unavailable") from None
                if not any(
                    parameter.name == "deadline"
                    or parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters
                ):
                    raise ProtocolError("provider deadline unavailable")
                response = sender(method, payload, deadline=deadline)
        except CodexProviderError as error:
            self._record_failure(error, method=method, phase="rpc_error")
            if self._initialized:
                self._close_transport(reset_initialization=True, deadline=deadline)
            raise
        except Exception as error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as CodexProviderError(%s): original_type=%s error=%s", _errlog_ts(), "provider operation failed", type(error).__name__, _redact_error_message(error))
            if self._initialized:
                self._close_transport(reset_initialization=True, deadline=deadline)
            raise CodexProviderError("provider operation failed") from None
        if not isinstance(response, Mapping):
            raise ProtocolError("app-server response unavailable")
        if response.get("error"):
            error = response.get("error")
            if _is_not_initialized_error(error):
                raise _NotInitializedFailure("provider operation failed")
            # -32602 alone is generic invalid params. Only this exact known
            # turn/start rejection proves an input-length failure. Leave the
            # CLI authoritative: splitting items does not bypass its total cap.
            if (method == "turn/start" and isinstance(error, Mapping)
                    and type(error.get("code")) is int and error["code"] == -32602
                    and error.get("message") == InputTextTooLong.RPC_MESSAGE):
                failure = InputTextTooLong()
            else:
                failure = _classify_structured_failure(error) or CodexProviderError("provider operation failed")
            failure.structured_code = _structured_code(error)
            self._record_failure(failure, method=method, phase="rpc_error")
            raise failure
        return response

    def _notify(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        sender = getattr(self.transport, "notify", None)
        if not callable(sender):
            raise ProtocolError("app-server notification transport unavailable")
        try:
            # Keep notifications such as initialized parameter-free; do not
            # synthesize a params object that the official schema disallows.
            payload = None if params is None else dict(params)
            if deadline is None:
                sender(method, payload)
            else:
                try:
                    parameters = inspect.signature(sender).parameters.values()
                except (TypeError, ValueError) as _original_error:
                    LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "provider deadline unavailable", type(_original_error).__name__, _redact_error_message(_original_error))
                    raise ProtocolError("provider deadline unavailable") from None
                if not any(
                    parameter.name == "deadline"
                    or parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters
                ):
                    raise ProtocolError("provider deadline unavailable")
                sender(method, payload, deadline=deadline)
        except CodexProviderError:
            raise
        except Exception as _original_error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as CodexProviderError(%s): original_type=%s error=%s", _errlog_ts(), "provider operation failed", type(_original_error).__name__, _redact_error_message(_original_error))
            raise CodexProviderError("provider operation failed") from None

    def _close_transport(
        self,
        *,
        reset_initialization: bool = False,
        deadline: float | None = None,
    ) -> None:
        closer = getattr(self.transport, "close", None)
        if callable(closer):
            try:
                if deadline is None:
                    closer()
                else:
                    try:
                        parameters = inspect.signature(closer).parameters.values()
                    except (TypeError, ValueError) as _original_error:
                        LOGGER.warning("[errlog2 %s] Codex provider error wrapped as ProtocolError(%s): original_type=%s error=%s", _errlog_ts(), "provider deadline unavailable", type(_original_error).__name__, _redact_error_message(_original_error))
                        raise ProtocolError("provider deadline unavailable") from None
                    if not any(
                        parameter.name == "deadline"
                        or parameter.kind is inspect.Parameter.VAR_KEYWORD
                        for parameter in parameters
                    ):
                        raise ProtocolError("provider deadline unavailable")
                    closer(deadline=deadline)
            except Exception:
                pass
        if reset_initialization:
            with self._initialize_lock:
                self._initialized = False
                self._initialization_error = None
                self._initialization_attempts = 0
                self._initialization_recovery_token = self._recovery_token()

    def _initialization_is_current(self) -> bool:
        """True only when the handshake applies to the live transport child.

        The transport respawns its child on its own (for example after a
        turn-stream read error), so a cached ``_initialized`` flag alone can
        point at a child that never received ``initialize``.
        """
        return self._initialized and self._recovery_token() == self._initialization_recovery_token

    def _ensure_initialized(self, *, deadline: float | None = None) -> None:
        deadline = self._turn_deadline if deadline is None else deadline
        if self._initialization_is_current():
            return
        # initialize() re-checks currency and resets a stale handshake under
        # the deadline-bounded lock, so concurrent callers cannot clobber a
        # handshake another caller just completed.
        if not self.initialize(deadline=deadline):
            raise ProtocolError("app-server initialization unavailable")

    def initialize(self, *, deadline: float | None = None) -> bool:
        with _lock_until(self._initialize_lock, deadline):
            if self._initialization_is_current():
                return True
            if self._initialized:
                # The transport replaced its child; the cached handshake no
                # longer applies, so replay it from a clean boundary.
                self._initialized = False
                self._initialization_error = None
                self._initialization_attempts = 0
                self._initialization_recovery_token = self._recovery_token()
            if self._initialization_error is not None:
                if self._recovery_token() != self._initialization_recovery_token:
                    self._initialization_error = None
                    self._initialization_attempts = 0
                elif self._initialization_attempts >= self.MAX_INITIALIZATION_ATTEMPTS:
                    raise self._initialization_error
            event = self._initialize_event
            if event is None:
                event = threading.Event()
                self._initialize_event = event
                owner = True
                self._initialization_attempts += 1
            else:
                owner = False
        if not owner:
            timeout = 30.0
            if deadline is not None:
                timeout = max(0.0, min(timeout, deadline - time.monotonic()))
            if timeout <= 0 or not event.wait(timeout):
                raise ProtocolError("app-server initialization unavailable")
            with _lock_until(self._initialize_lock, deadline):
                if self._initialization_is_current():
                    return True
                if self._initialization_error is not None:
                    raise self._initialization_error
            raise ProtocolError("app-server initialization unavailable")

        error: CodexProviderError | None = None
        try:
            if self.supervisor is not None and not self.supervisor.start():
                raise ProtocolError("Codex profile is unavailable")
            result = self._request(
                "initialize",
                {"clientInfo": {"name": "citadel", "title": "Citadel", "version": self.client_version}, "capabilities": {"experimentalApi": True}},
                deadline=deadline,
            )
            required = ("codexHome", "platformFamily", "platformOs", "userAgent")
            if any(not isinstance(result.get(key), str) or not result[key] for key in required):
                raise ProtocolError("app-server initialization response malformed")
            returned_home = os.path.realpath(result["codexHome"])
            if self.auth_home is not None and returned_home != self.auth_home:
                raise ProtocolError("app-server codexHome mismatch")
            self._notify("initialized", deadline=deadline)
        except CodexProviderError as caught:
            error = caught
        except Exception:
            error = ProtocolError("app-server initialization failed")
        if error is not None:
            # A failed handshake may have left a half-initialized child or
            # supervisor process behind. Close it before publishing the error
            # so the bounded retry always starts from a clean boundary.
            self._close_transport(deadline=deadline)
        with self._initialize_lock:
            if error is None:
                self._initialized = True
                self._initialization_error = None
                self._initialization_attempts = 0
                self._initialization_recovery_token = self._recovery_token()
            else:
                self._initialization_error = error
                self._initialization_recovery_token = self._recovery_token()
            event = self._initialize_event
            self._initialize_event = None
            if event is not None:
                event.set()
        if error is not None:
            raise error
        return True

    def read_profile_metadata(
        self,
        *,
        reset_transport: bool = False,
        deadline: float | None = None,
    ) -> tuple[ProviderState, tuple[str, ...], ProviderState]:
        """Read account metadata without overlapping a turn in any shared pool."""
        if not self._active_turn_lock.acquire(blocking=False):
            raise ProtocolError("app-server metadata busy")
        try:
            if reset_transport:
                self._close_transport(reset_initialization=True, deadline=deadline)
            if deadline is not None and time.monotonic() >= deadline:
                raise ProtocolError("app-server metadata deadline exceeded")
            state = self.read_account_state(deadline=deadline)
            if not state.authenticated:
                return state, (), state
            return state, self.discover_entitlements(deadline=deadline), self.read_limits(deadline=deadline)
        finally:
            self._active_turn_lock.release()

    def read_account_state(self, *, deadline: float | None = None) -> ProviderState:
        self._ensure_initialized(deadline=deadline)
        # account/read is a schema request whose params member is required
        # by the installed app-server, even though its object is empty.
        response = self._request("account/read", {}, deadline=deadline)
        authenticated = isinstance(response.get("account"), Mapping)
        return ProviderState(authenticated=authenticated)

    def discover_entitlements(self, *, deadline: float | None = None) -> tuple[str, ...]:
        self._ensure_initialized(deadline=deadline)
        models: list[str] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(16):
            response = self._request(
                "model/list",
                {"cursor": cursor, "limit": 100} if cursor else {"limit": 100},
                deadline=deadline,
            )
            raw = response.get("data", ())
            if not isinstance(raw, (list, tuple)):
                raise ProtocolError("model list response malformed")
            for item in raw:
                value = item.get("model", item.get("id")) if isinstance(item, Mapping) else None
                if isinstance(value, str) and value and value not in models:
                    models.append(value)
                    advertised = item.get("supportedReasoningEfforts")
                    if isinstance(advertised, (list, tuple)):
                        efforts = frozenset(
                            effort
                            for option in advertised
                            if isinstance(option, Mapping)
                            for effort in (option.get("reasoningEffort"),)
                            if isinstance(effort, str)
                            and effort
                            and len(effort) <= 64
                            and not any(marker in effort for marker in ("\x00", "\n", "\r"))
                        )
                        self._reasoning_efforts_by_model[value] = efforts
                    if len(models) >= 256:
                        return tuple(models)
            next_cursor = response.get("nextCursor")
            if next_cursor is None:
                return tuple(models)
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                raise ProtocolError("model list cursor malformed")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise ProtocolError("model list pagination exceeded")

    def read_limits(self, *, deadline: float | None = None) -> ProviderState:
        self._ensure_initialized(deadline=deadline)
        response = self._request("account/rateLimits/read", deadline=deadline)
        snapshot = response.get("rateLimits")
        snapshot = snapshot if isinstance(snapshot, Mapping) else {}
        windows: list[tuple[float, float | None]] = []
        for name in ("primary", "secondary"):
            window = snapshot.get(name)
            if not isinstance(window, Mapping):
                continue
            used = window.get("usedPercent")
            if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(float(used)):
                continue
            reset = window.get("resetsAt")
            if isinstance(reset, bool) or not isinstance(reset, (int, float)) or not math.isfinite(float(reset)):
                reset = None
            windows.append((max(0.0, min(1.0, 1.0 - float(used) / 100.0)), reset))
        denied = snapshot.get("ordinaryUsageAllowed", response.get("ordinaryUsageAllowed")) is False
        remaining = min((remaining for remaining, _ in windows), default=None)
        blocking = [(remaining, reset) for remaining, reset in windows if remaining <= 0]
        if denied:
            remaining = 0.0
            # Without an exhausted window, an explicit denial has no narrower
            # known recovery point. Wait for all known windows, then re-read.
            blocking = blocking or windows
        if blocking:
            resets = [reset for _, reset in blocking]
            reset_at = max(resets) if all(reset is not None for reset in resets) else None
        else:
            reset_at = min(windows, key=lambda window: window[0])[1] if windows else None
        return ProviderState(authenticated=True, remaining_fraction=remaining, reset_at=reset_at)

    def create_thread(self, model: str, history: Any = ()) -> str:
        self._ensure_initialized()
        if not isinstance(model, str) or not model:
            raise ValueError("model is required")
        params: dict[str, Any] = {
            "model": model, "allowProviderModelFallback": False,
            "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": True,
            "environments": [], "selectedCapabilityRoots": [],
            "config": {"features.shell_tool": False, "features.unified_exec": False,
                       "features.multi_agent": False, "features.code_mode": False,
                       "features.code_mode_host": False, "features.apps": False,
                       "features.plugins": False, "features.remote_plugin": False,
                       "features.tool_suggest": False,
                       "web_search": "disabled"},
        }
        if self._client_tools:
            params["dynamicTools"] = self._client_tools
            params["developerInstructions"] = (
                "You are serving a Chat Completions caller. Input is a JSON conversation transcript. "
                "Respect the supplied system/developer instructions and answer its latest user turn. "
                "Assistant tool_calls and tool messages are past calls and actual caller results, not new requests. "
                "Use only the provided dynamic functions when a new tool is needed. The caller executes them. "
                "Do not repeat a completed call when its result already answers the request. "
                "You have no tools and no filesystem access of your own; the caller's environment is separate "
                "and is NOT described by this thread's sandbox settings. Never infer that the caller or its "
                "environment is read-only, sandboxed, or unable to write files from anything in this session; "
                "state only what tool results actually show."
            )
        response = self._request("thread/start", params)
        thread = response.get("thread")
        thread_id = thread.get("id") if isinstance(thread, Mapping) else None
        if not isinstance(thread_id, str) or not thread_id:
            raise ProtocolError("thread identifier unavailable")
        configure = getattr(self.transport, "set_client_tools", None)
        if callable(configure):
            configure(thread_id, [tool["name"] for tool in self._client_tools])
        return thread_id

    def start_turn(
        self,
        thread_id: str,
        request: Mapping[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> Mapping[str, Any]:
        if timeout_seconds is not None:
            budget = CodexSubprocessTransport._bounded_turn_timeout(timeout_seconds)
            deadline = time.monotonic() + budget
            self._turn_deadline = min(self._turn_deadline, deadline) if self._turn_deadline is not None else deadline
        self._ensure_initialized()
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("thread_id is required")
        model = request.get("model")
        reasoning_effort = self._requested_reasoning_effort(request, model)
        params: dict[str, Any] = {
            "threadId": thread_id,
            "model": model,
            "input": self._official_input(request),
            "environments": [],
        }
        limit = getattr(self.transport, "max_frame_bytes", None)
        if limit is not None:
            # Codex echoes this input as a userMessage. Count JSON escaping,
            # including nested tool histories, plus thread/envelope overhead.
            encoded_input = json.dumps(params["input"], separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            overhead = len(json.dumps(thread_id).encode("utf-8")) + CodexSubprocessTransport.FRAME_ENVELOPE_RESERVE
            if len(encoded_input) + overhead > limit:
                raise InputFrameTooLarge()
        if reasoning_effort is not None:
            # Official app-server v2 names the turn override `effort`.
            params["effort"] = reasoning_effort
        return self._request("turn/start", params)

    def _requested_reasoning_effort(
        self,
        request: Mapping[str, Any],
        model: Any,
    ) -> str | None:
        if "reasoning_effort" not in request:
            return None
        effort = request.get("reasoning_effort")
        if (
            not isinstance(effort, str)
            or not effort
            or len(effort) > 64
            or any(marker in effort for marker in ("\x00", "\n", "\r"))
        ):
            raise UnsupportedCapability("Codex reasoning effort is invalid")
        if not isinstance(model, str) or not model:
            raise UnsupportedCapability("Codex reasoning effort requires a model")

        supported = self._reasoning_efforts_by_model.get(model)
        if supported is None:
            # Model discovery is already part of account-pool refresh. The
            # bounded lookup here covers directly injected adapters and lets
            # Citadel reject unsupported values before creating a turn.
            self.discover_entitlements()
            supported = self._reasoning_efforts_by_model.get(model)
        if supported is not None and effort not in supported:
            raise UnsupportedCapability("Codex reasoning effort is unsupported by this model")
        return effort

    def cancel_turn(self, thread_id: str, turn_id: str) -> Mapping[str, Any]:
        # Cancellation must never start a new child or take a fresh RPC budget
        # after the accepted turn's deadline. Close the owned process instead.
        if self._turn_deadline is not None:
            deadline = min(self._turn_deadline, time.monotonic() + 1.0)
            try:
                if time.monotonic() < deadline and self._initialization_is_current():
                    return self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, deadline=deadline)
            finally:
                self._close_transport(reset_initialization=True, deadline=deadline)
            return {}
        self._ensure_initialized()
        return self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    cancel = cancel_turn

    @staticmethod
    def _official_input(request: Mapping[str, Any]) -> list[dict[str, str]]:
        try:
            return messages_input(request)
        except (ValueError, TypeError):
            raise UnsupportedCapability() from None

    @staticmethod
    def _delta(event: Mapping[str, Any]) -> str | None:
        kind = _event_type(event).lower()
        if "agent_message" not in kind and "agent-message" not in kind and "agentmessage" not in kind:
            return None
        params = _nested_params(event)
        for key in ("delta", "text", "content"):
            value = params.get(key)
            if isinstance(value, str):
                return value
        return None

    @staticmethod
    def _is_tool_event(event: Mapping[str, Any]) -> bool:
        if CodexSubprocessTransport._is_unsafe_message(event):
            return True
        kind = _event_type(event).lower()
        normalized = re.sub(r"[^a-z0-9]", "", kind)
        if any(
            marker in normalized
            for marker in (
                "toolcall",
                "tooloutput",
                "functioncall",
                "functionoutput",
                "functioncallarguments",
                "commandexecution",
                "execcommand",
                "toolresult",
                "computercall",
                "customtool",
                "codeinterpreter",
            )
        ):
            return True
        params = _nested_params(event)
        item = params.get("item", params.get("output_item"))
        if isinstance(item, Mapping):
            item_type = str(item.get("type", "")).lower()
            normalized_item_type = re.sub(r"[^a-z0-9]", "", item_type)
            if any(
                marker in normalized_item_type
                for marker in ("tool", "functioncall", "computercall", "customtool", "codeinterpreter")
            ):
                return True
        event_type = str(params.get("type", "")).lower()
        return any(marker in event_type for marker in ("tool", "function_call", "functioncall"))

    def consume_agent_message_deltas(self, events: Iterable[Any]) -> Iterator[str]:
        try:
            for event in events:
                if not isinstance(event, Mapping):
                    continue
                if self._is_tool_event(event):
                    raise ToolExecutionError()
                delta = self._delta(event)
                if delta:
                    yield delta
        except CodexProviderError:
            raise
        except Exception as _original_error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as AmbiguousProviderFailure(%s): original_type=%s error=%s", _errlog_ts(), "ambiguous provider failure", type(_original_error).__name__, _redact_error_message(_original_error))
            raise AmbiguousProviderFailure() from None

    consume_deltas = consume_agent_message_deltas

    def _turn_events(self, response: Mapping[str, Any]) -> Iterable[Any]:
        events = response.get("events", response.get("stream", ()))
        if isinstance(events, Mapping):
            return (events,)
        if isinstance(events, (list, tuple)):
            return events
        if events is not None and not isinstance(events, (list, tuple, Mapping)):
            return events
        return ()

    def _official_turn_events(self, response: Mapping[str, Any], thread_id: str, turn_id: str) -> Iterable[Any]:
        events = self._turn_events(response)
        if events:
            return events
        iterator = getattr(self.transport, "iter_turn_events", None)
        if not callable(iterator):
            raise ProtocolError("app-server notification stream unavailable", accepted=True)
        if self._turn_deadline is not None:
            return iterator(thread_id, turn_id, deadline=self._turn_deadline)
        return iterator(thread_id, turn_id)

    def chat_completions(self, request: Mapping[str, Any], *, stream: bool = False) -> Any:
        if not self.containment_verified:
            raise UnsupportedCapability("Codex tool containment is not verified")
        try:
            tools = dynamic_tools(request)
            self._official_input(request)
        except (ValueError, TypeError):
            raise UnsupportedCapability() from None
        if not self._active_turn_lock.acquire(blocking=False):
            raise CodexProviderError("provider operation failed")
        trace_id = _diagnostic_token(request.get("_citadel_trace_id"), 128)
        account_hash = request.get("_citadel_account_hash", "unknown")
        account_hash = account_hash if isinstance(account_hash, str) and re.fullmatch(r"h:[0-9a-f]{16}", account_hash) else "unknown"
        self._diagnostic_context = {"trace_id": trace_id, "account_hash": account_hash}
        configure = getattr(self.transport, "set_diagnostic_context", None)
        if callable(configure):
            configure(trace_id, account_hash)
        budget = getattr(self.transport, "turn_timeout", None)
        self._turn_deadline = time.monotonic() + budget if budget is not None else None
        model = request.get("model", "")
        try:
            self._ensure_initialized()
            self._client_tools = tools
            self._requested_reasoning_effort(request, model)
            thread_id = self.create_thread(model, request.get("messages", ()))
            turn = self.start_turn(thread_id, request)
        except Exception:
            self._release_turn()
            raise
        turn_record = turn.get("turn")
        turn_id = turn_record.get("id") if isinstance(turn_record, Mapping) else turn.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            self._release_turn()
            raise ProtocolError("turn identifier unavailable", accepted=True)
        try:
            events = self._official_turn_events(turn, thread_id, turn_id)
        except Exception:
            self._release_turn()
            raise
        if stream:
            return self._stream_response(events, model=model, thread_id=thread_id, turn_id=turn_id, release_turn=self._release_turn)
        try:
            response = self._buffer_response(events, model=model, thread_id=thread_id, turn_id=turn_id)
            response["_citadel_diagnostics"] = {**self.diagnostic_fields(), "accepted": True, "output_seen": bool(response["choices"][0]["message"].get("content") or response["choices"][0]["message"].get("tool_calls")), "phase": "completed"}
            return response
        finally:
            self._release_turn()

    def _release_turn(self) -> None:
        self._turn_deadline = None
        self._active_turn_lock.release()

    def _client_tool_started(self, event: Mapping[str, Any], thread_id: str, turn_id: str) -> bool:
        params = _nested_params(event)
        item = params.get("item")
        return (
            event.get("method") == "item/started" and isinstance(item, Mapping)
            and item.get("type") == "dynamicToolCall" and item.get("namespace") is None
            and item.get("tool") in {tool["name"] for tool in self._client_tools}
            and params.get("threadId") == thread_id and params.get("turnId") == turn_id
        )

    def _client_tool_call(self, event: Mapping[str, Any], thread_id: str, turn_id: str) -> dict[str, Any] | None:
        if event.get("method") != "item/tool/call":
            return None
        params = _nested_params(event)
        call_id = params.get("callId")
        arguments = params.get("arguments")
        if (
            "id" not in event or params.get("threadId") != thread_id or params.get("turnId") != turn_id
            or params.get("namespace") is not None
            or params.get("tool") not in {tool["name"] for tool in self._client_tools}
            or not isinstance(call_id, str) or not call_id or len(call_id) > 256
            or not isinstance(arguments, dict)
        ):
            raise ToolExecutionError()
        try:
            encoded = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError):
            raise ToolExecutionError() from None
        return {"id": call_id, "type": "function", "function": {"name": params["tool"], "arguments": encoded}}

    def _stop_for_client_tool(self, events: Any) -> None:
        # End the pending generation, not the tool: no execution or fabricated
        # tool response occurs here. Next HTTP request reconstructs caller history.
        closer = getattr(events, "close", None)
        if callable(closer):
            closer()
        stopper = getattr(self.transport, "stop_for_client_tool", None)
        if callable(stopper):
            stopper()
        else:
            self.transport.close()
        with self._initialize_lock:
            self._initialized = False
            self._initialization_error = None
            self._initialization_attempts = 0
            self._initialization_recovery_token = self._recovery_token()

    def _stream_response(
        self,
        events: Iterable[Any],
        *,
        model: str,
        thread_id: str,
        turn_id: str,
        release_turn: Any = None,
    ) -> _StreamingResponse:
        return _StreamingResponse(
            self,
            events,
            model=model,
            thread_id=thread_id,
            turn_id=turn_id,
            release_turn=release_turn,
        )

    def _buffer_response(
        self,
        events: Iterable[Any],
        *,
        model: str,
        thread_id: str,
        turn_id: str,
    ) -> dict[str, Any]:
        content: list[str] = []
        usage: Mapping[str, Any] | None = None
        terminal = False
        try:
            for event in events:
                if isinstance(event, Mapping):
                    call = self._client_tool_call(event, thread_id, turn_id)
                    if call is not None:
                        self._stop_for_client_tool(events)
                        return {
                            "id": "codex-turn", "object": "chat.completion", "model": model,
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(content) or None, "tool_calls": [call]}, "finish_reason": "tool_calls"}],
                        }
                    if self._client_tool_started(event, thread_id, turn_id):
                        continue
                    if self._is_tool_event(event):
                        raise ToolExecutionError()
                    failure = _classify_turn_failure(event)
                    if failure is not None:
                        if content:
                            if not isinstance(failure, AuthenticationProviderFailure):
                                ambiguous = AmbiguousProviderFailure()
                                ambiguous.structured_code = failure.structured_code
                                ambiguous.output_seen = True
                                raise ambiguous
                            failure.accepted = True
                        raise failure
                    params = _nested_params(event)
                    candidate_usage = event.get("usage", params.get("usage"))
                    if isinstance(candidate_usage, Mapping):
                        usage = dict(candidate_usage)
                    if _StreamingResponse._is_terminal(event):
                        terminal = True
                        break
                delta = self._delta(event) if isinstance(event, Mapping) else None
                if delta:
                    content.append(delta)
        except CodexProviderError as error:
            error.output_seen = bool(content)
            self._record_failure(error)
            self._cancel_turn_safely(thread_id, turn_id)
            if isinstance(error, ToolExecutionError):
                self._close_transport()
            raise
        except Exception as _original_error:
            LOGGER.warning("[errlog2 %s] Codex provider error wrapped as AmbiguousProviderFailure(%s): original_type=%s error=%s", _errlog_ts(), "ambiguous provider failure", type(_original_error).__name__, _redact_error_message(_original_error))
            self._cancel_turn_safely(thread_id, turn_id)
            raise AmbiguousProviderFailure() from None
        finally:
            closer = getattr(events, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    # Preserve the response/failure classification; iterator
                    # closure is only a transport cleanup obligation.
                    LOGGER.warning("codex event iterator close failed")
        if not terminal:
            self._cancel_turn_safely(thread_id, turn_id)
            raise AmbiguousProviderFailure()
        response: dict[str, Any] = {
            "id": "codex-turn",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(content)}, "finish_reason": "stop"}],
        }
        if usage is not None:
            response["usage"] = usage
        return response

    def _cancel_turn_safely(self, thread_id: str, turn_id: str) -> None:
        try:
            self.cancel_turn(thread_id, turn_id)
        except Exception:
            return

    # Common adapter aliases used by request dispatchers.
    chat = chat_completions
    complete = chat_completions

    def dispatch(self, context: Any) -> Any:
        """Adapt a router context without adding retry/replay behavior."""
        from .failover_router import AttemptResult

        try:
            response = self.chat_completions(context.request, stream=False)
            return AttemptResult(response=response, status_code=200)
        except AmbiguousProviderFailure:
            return AttemptResult(
                failure=__import__("lmo.failover", fromlist=["FailureClass"]).FailureClass(
                    reason=__import__("lmo.failover", fromlist=["FailureReason"]).FailureReason.AMBIGUOUS,
                    ambiguous=True,
                )
            )
        except InputTextTooLong:
            from .failover import FailureClass, FailureReason
            return AttemptResult(
                failure=FailureClass(reason=FailureReason.INVALID_REQUEST, status_code=413),
                status_code=413,
            )
        except UnsupportedCapability:
            return AttemptResult(
                failure=__import__("lmo.failover", fromlist=["FailureClass"]).FailureClass(
                    reason=__import__("lmo.failover", fromlist=["FailureReason"]).FailureReason.CAPABILITY_UNSUPPORTED,
                )
            )
        except Exception:
            return AttemptResult(response=None, failure=None, status_code=503)
