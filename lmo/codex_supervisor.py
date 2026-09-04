"""Fail-closed supervision boundary for isolated Codex app-server profiles."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading
from typing import Any

from .codex_security import safe_error


class ProfileState(str, Enum):
    DISABLED = "disabled"
    STARTING = "starting"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    RATE_LIMITED = "rate_limited"
    CAPACITY_EXHAUSTED = "capacity_exhausted"
    AUTH_ERROR = "auth_error"
    ENROLLMENT_REQUIRED = "enrollment_required"
    UNAVAILABLE = "unavailable"
    COOLDOWN = "cooldown"
    STOPPING = "stopping"


class SupervisorError(RuntimeError):
    """Base class for bounded, non-secret profile failures."""


class ProtocolMismatch(SupervisorError):
    pass


class ToolsNotDisableable(SupervisorError):
    pass


class ProfileUnavailable(SupervisorError):
    pass


@dataclass(frozen=True, slots=True)
class ProfileLaunchSpec:
    profile_id: str
    auth_home: Any
    kind: str
    argv: tuple[str, ...] = ()
    cwd: Any = None
    socket_path: Any = None
    shell: bool = False

    def __repr__(self) -> str:
        # Paths are operationally useful to the launcher but should not leak
        # into operator logs or test snapshots.
        return f"ProfileLaunchSpec(profile_id={self.profile_id!r}, kind={self.kind!r}, shell=False)"


@dataclass(frozen=True, slots=True)
class ProfileProtocolState:
    initialize: dict[str, Any]
    account: dict[str, Any]


class CodexProfileSupervisor:
    """Own at most one isolated process/socket for one configured profile.

    The supervisor never reads auth homes, parses tokens, opens browsers, or
    exchanges authorization codes.  All protocol/auth state arrives through an
    injected app-server adapter callback.
    """

    restart_delays = (1.0, 2.0, 5.0, 30.0)

    def __init__(
        self,
        profile: Any,
        *,
        launcher: Any = None,
        protocol: Any = None,
        prompt: Any = None,
    ) -> None:
        self.profile = profile
        self.launcher = launcher
        self.protocol = protocol
        self.prompt = prompt  # retained only to prove it is never invoked
        self.state = ProfileState.DISABLED if not bool(getattr(profile, "enabled", False)) else ProfileState.UNAVAILABLE
        self.process: Any = None
        self.last_error: str | None = None
        self.restart_count = 0
        self._lock = threading.RLock()

    def _launch_spec(self) -> ProfileLaunchSpec:
        transport = getattr(self.profile, "transport", None)
        kind = getattr(transport, "kind", None)
        if kind not in {"stdio", "unix"}:
            raise ProfileUnavailable("unsupported transport")
        argv = tuple(getattr(transport, "argv", ()) or ())
        return ProfileLaunchSpec(
            profile_id=str(getattr(self.profile, "id", "unknown")),
            auth_home=getattr(self.profile, "auth_home", None),
            kind=kind,
            argv=argv,
            cwd=getattr(transport, "cwd", None),
            socket_path=getattr(transport, "socket_path", None),
            shell=False,
        )

    def start(self) -> bool:
        with self._lock:
            if not bool(getattr(self.profile, "enabled", False)):
                self.state = ProfileState.DISABLED
                return False
            if self.state is ProfileState.HEALTHY and self.process is not None:
                return True
            self.state = ProfileState.STARTING
            process: Any = None
            try:
                spec = self._launch_spec()
                if not callable(self.launcher) or not callable(self.protocol):
                    raise ProfileUnavailable("profile protocol adapter unavailable")
                process = self.launcher(spec)
                if process is None:
                    raise ProfileUnavailable("profile process unavailable")
                protocol_state = self.protocol(process)
                if not isinstance(protocol_state, ProfileProtocolState):
                    raise ProtocolMismatch("protocol handshake unavailable")
                handshake = protocol_state.initialize
                account_response = protocol_state.account
                required = ("codexHome", "platformFamily", "platformOs", "userAgent")
                if any(not isinstance(handshake.get(key), str) or not handshake[key] for key in required):
                    self.state = ProfileState.UNAVAILABLE
                    raise ProtocolMismatch("malformed initialize response")
                import os
                if os.path.realpath(handshake["codexHome"]) != os.path.realpath(os.fspath(spec.auth_home)):
                    self.state = ProfileState.UNAVAILABLE
                    raise ProtocolMismatch("app-server codexHome mismatch")
                if not isinstance(account_response, dict) or not isinstance(account_response.get("account"), dict):
                    self.state = ProfileState.ENROLLMENT_REQUIRED
                    self._cleanup_process(process)
                    return False
                self.process = process
                self.state = ProfileState.HEALTHY
                self.last_error = None
                return True
            except ProtocolMismatch:
                self._cleanup_process(process)
                self.process = None
                raise
            except Exception as error:
                self._cleanup_process(process)
                self.process = None
                self.state = ProfileState.UNAVAILABLE
                self.last_error = safe_error(error)
                return False

    def stop(self) -> None:
        with self._lock:
            self.state = ProfileState.STOPPING
            process = self.process
            self.process = None
            self._cleanup_process(process)
            self.state = ProfileState.DISABLED if not bool(getattr(self.profile, "enabled", False)) else ProfileState.UNAVAILABLE

    def mark_process_failure(self, error: Any = None) -> None:
        with self._lock:
            process = self.process
            self.process = None
            self._cleanup_process(process)
            self.state = ProfileState.UNAVAILABLE
            self.last_error = safe_error(error)

    def _cleanup_process(self, process: Any) -> None:
        if process is None:
            return
        try:
            poll = getattr(process, "poll", None)
            alive = not callable(poll) or poll() is None
            if alive:
                terminate = getattr(process, "terminate", None)
                if callable(terminate):
                    terminate()
            wait = getattr(process, "wait", None)
            if callable(wait):
                try:
                    wait(timeout=1.0)
                except Exception:
                    kill = getattr(process, "kill", None)
                    if callable(kill):
                        kill()
                    try:
                        wait(timeout=1.0)
                    except Exception:
                        pass
        except Exception as error:
            self.last_error = safe_error(error)
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, name, None)
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def restart(self) -> bool:
        with self._lock:
            self.restart_count += 1
        return self.start()

    @property
    def next_restart_delay(self) -> float:
        index = min(max(self.restart_count - 1, 0), len(self.restart_delays) - 1)
        return self.restart_delays[index]

    def metadata(self) -> dict[str, Any]:
        return {
            "profile_hash": _hash_label(getattr(self.profile, "id", None)),
            "state": self.state.value,
            "restart_count": min(self.restart_count, 1_000),
            "last_error": self.last_error,
        }


def _hash_label(value: Any) -> str:
    import hashlib

    return "h:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]


Supervisor = CodexProfileSupervisor
ProtocolVersionError = ProtocolMismatch
ToolsDisabledRequired = ToolsNotDisableable
CodexSupervisor = CodexProfileSupervisor
