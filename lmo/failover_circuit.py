"""Process-local, endpoint-aware circuit state for intelligent failover.

The registry deliberately owns only bounded health state and admission leases.
It does not decide request retryability; callers pass the existing typed
``FailureClass`` so status/scope semantics remain centralized in ``failover``.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import math
import re
import threading
import time
from typing import Any

from .failover import FailureClass, FailureReason, FailureScope


_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}\Z")
_FAILURE_DOMAIN_SENTINEL = "endpoint"
_MAX_ENTRIES = 100_000
_MAX_KEYS_PER_LEASE = 3


class CircuitScope(str, Enum):
    MODEL = "model"
    FAILURE_DOMAIN = "failure_domain"
    ACCOUNT = "account"


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True, slots=True)
class CircuitKey:
    """A non-secret circuit identity with explicit scope."""

    scope: CircuitScope
    provider: str
    canonical_model: str
    component: str

    def __post_init__(self) -> None:
        scope = self.scope
        if not isinstance(scope, CircuitScope):
            try:
                scope = CircuitScope(scope)
            except (TypeError, ValueError) as error:
                raise ValueError("unsupported circuit scope") from error
            object.__setattr__(self, "scope", scope)
        if scope is CircuitScope.FAILURE_DOMAIN:
            # Endpoint circuits are keyed only by provider + failure-domain
            # hash. Keep the dataclass shape, but make the model slot a
            # stable sentinel so Luna and Terra share one endpoint circuit.
            object.__setattr__(self, "canonical_model", _FAILURE_DOMAIN_SENTINEL)
        for name, value in (
            ("provider", self.provider),
            ("canonical_model", self.canonical_model),
            ("component", self.component),
        ):
            if not isinstance(value, str) or not _IDENTIFIER_PATTERN.fullmatch(value):
                raise ValueError(f"circuit {name} must be a bounded identifier")

    @classmethod
    def model(cls, provider: str, canonical_model: str) -> "CircuitKey":
        return cls(CircuitScope.MODEL, provider, canonical_model, canonical_model)

    @classmethod
    def failure_domain(
        cls,
        provider: str,
        failure_domain_hash: str,
        canonical_model: str = "endpoint",
    ) -> "CircuitKey":
        return cls(CircuitScope.FAILURE_DOMAIN, provider, canonical_model, failure_domain_hash)

    endpoint = failure_domain

    @classmethod
    def account(
        cls,
        provider: str,
        account_hash: str,
        canonical_model: str,
    ) -> "CircuitKey":
        return cls(CircuitScope.ACCOUNT, provider, canonical_model, account_hash)


@dataclass(frozen=True, slots=True)
class CircuitConfig:
    failure_threshold: int = 3
    window_seconds: float = 30.0
    cooldown_seconds: float = 30.0
    half_open_max_probes: int = 1

    def __post_init__(self) -> None:
        if (
            isinstance(self.failure_threshold, bool)
            or not isinstance(self.failure_threshold, int)
            or not 1 <= self.failure_threshold <= 20
        ):
            raise ValueError("failure_threshold must be an integer between 1 and 20")
        for name, value, maximum in (
            ("window_seconds", self.window_seconds, 300.0),
            ("cooldown_seconds", self.cooldown_seconds, 600.0),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or not 0 < float(value) <= maximum
            ):
                raise ValueError(f"{name} must be a positive finite value <= {maximum:g}")
        if self.half_open_max_probes != 1:
            raise ValueError("half_open_max_probes must equal 1")
        object.__setattr__(self, "window_seconds", float(self.window_seconds))
        object.__setattr__(self, "cooldown_seconds", float(self.cooldown_seconds))


@dataclass(frozen=True, slots=True)
class CircuitDecision:
    allowed: bool
    reason: str | None = None
    lease: "CircuitLease | None" = None


@dataclass(slots=True)
class CircuitLease:
    keys: tuple[CircuitKey, ...]
    probe_keys: tuple[CircuitKey, ...] = ()
    _released: bool = False


@dataclass(slots=True)
class _CircuitEntry:
    state: CircuitState = CircuitState.CLOSED
    failure_times: deque[float] = field(default_factory=deque)
    open_until: float | None = None
    rate_limit_until: float | None = None
    probe_in_flight: bool = False


class CircuitRegistry:
    """Bounded, process-local circuit registry with atomic multi-key probes."""

    def __init__(
        self,
        max_entries: int = 4096,
        *,
        failure_threshold: int = 3,
        window_seconds: float = 30.0,
        cooldown_seconds: float = 30.0,
        window_ms: int | None = None,
        cooldown_ms: int | None = None,
        half_open_max_probes: int = 1,
        monotonic: Any = time.monotonic,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or not 1 <= max_entries <= _MAX_ENTRIES:
            raise ValueError(f"max_entries must be an integer between 1 and {_MAX_ENTRIES}")
        if window_ms is not None:
            if isinstance(window_ms, bool) or not isinstance(window_ms, int) or not 1_000 <= window_ms <= 300_000:
                raise ValueError("window_ms must be an integer between 1000 and 300000")
            window_seconds = float(window_ms) / 1000.0
        if cooldown_ms is not None:
            if isinstance(cooldown_ms, bool) or not isinstance(cooldown_ms, int) or not 1_000 <= cooldown_ms <= 600_000:
                raise ValueError("cooldown_ms must be an integer between 1000 and 600000")
            cooldown_seconds = float(cooldown_ms) / 1000.0
        if not callable(monotonic):
            raise TypeError("monotonic must be callable")
        self.config = CircuitConfig(
            failure_threshold=failure_threshold,
            window_seconds=window_seconds,
            cooldown_seconds=cooldown_seconds,
            half_open_max_probes=half_open_max_probes,
        )
        self._max_entries = max_entries
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._entries: OrderedDict[CircuitKey, _CircuitEntry] = OrderedDict()
        self._last_now: float | None = None
        self.transition_count = 0
        self.failure_count = 0

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def _now(self) -> float | None:
        try:
            now = float(self._monotonic())
        except Exception:
            return None
        if not math.isfinite(now):
            return None
        if self._last_now is not None:
            now = max(now, self._last_now)
        self._last_now = now
        return now

    @staticmethod
    def _key_hash(key: CircuitKey) -> str:
        raw = f"{key.scope.value}\x00{key.provider}\x00{key.canonical_model}\x00{key.component}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _reason(key: CircuitKey) -> str:
        return {
            CircuitScope.MODEL: "model_circuit_open",
            CircuitScope.FAILURE_DOMAIN: "endpoint_circuit_open",
            CircuitScope.ACCOUNT: "account_circuit_open",
        }[key.scope]

    @staticmethod
    def _normalize_keys(keys: Iterable[CircuitKey] | CircuitKey) -> tuple[CircuitKey, ...]:
        if isinstance(keys, CircuitKey):
            values = (keys,)
        else:
            try:
                values = tuple(keys)
            except TypeError as error:
                raise TypeError("circuit keys must be CircuitKey values") from error
        if not values or len(values) > _MAX_KEYS_PER_LEASE:
            raise ValueError(f"a circuit lease must contain 1 to {_MAX_KEYS_PER_LEASE} keys")
        if any(not isinstance(key, CircuitKey) for key in values):
            raise TypeError("circuit keys must be CircuitKey values")
        if len(set(values)) != len(values):
            raise ValueError("circuit keys must be unique")
        return tuple(sorted(values, key=lambda key: (key.scope.value, key.provider, key.canonical_model, key.component)))

    def _entry(self, key: CircuitKey) -> _CircuitEntry | None:
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def _ensure_entry(self, key: CircuitKey) -> _CircuitEntry | None:
        entry = self._entry(key)
        if entry is not None:
            return entry
        if len(self._entries) >= self._max_entries:
            # Only forget closed, idle state; never evict a live open or
            # half-open circuit that carries safety information.
            for candidate_key, candidate in tuple(self._entries.items()):
                if (
                    candidate.state is CircuitState.CLOSED
                    and not candidate.failure_times
                    and candidate.rate_limit_until is None
                    and not candidate.probe_in_flight
                ):
                    self._entries.pop(candidate_key, None)
                    break
            if len(self._entries) >= self._max_entries:
                return None
        entry = _CircuitEntry()
        self._entries[key] = entry
        return entry

    def _prune_entry(self, entry: _CircuitEntry, now: float) -> None:
        cutoff = now - self.config.window_seconds
        while entry.failure_times and entry.failure_times[0] <= cutoff:
            entry.failure_times.popleft()
        if entry.rate_limit_until is not None and entry.rate_limit_until <= now:
            entry.rate_limit_until = None

    def try_acquire(
        self,
        keys: Iterable[CircuitKey] | CircuitKey,
        *additional_keys: CircuitKey,
    ) -> CircuitDecision:
        if additional_keys:
            keys = (keys, *additional_keys)
        normalized = self._normalize_keys(keys)
        with self._lock:
            now = self._now()
            if now is None:
                return CircuitDecision(False, "circuit_clock_unavailable")
            # Expired rolling history must not make a closed entry appear
            # live/non-evictable when planning a new multi-key lease.
            for entry in self._entries.values():
                self._prune_entry(entry, now)

            existing_by_key = {
                key: self._entries.get(key)
                for key in normalized
            }
            missing_keys = tuple(
                key for key, entry in existing_by_key.items() if entry is None
            )
            new_entries = {key: _CircuitEntry() for key in missing_keys}
            required_evictions = max(
                0,
                len(self._entries) + len(missing_keys) - self._max_entries,
            )
            eviction_candidates = tuple(
                (candidate_key, entry)
                for candidate_key, entry in self._entries.items()
                if candidate_key not in existing_by_key
                and entry.state is CircuitState.CLOSED
                and not entry.failure_times
                and entry.rate_limit_until is None
                and not entry.probe_in_flight
            )
            if len(eviction_candidates) < required_evictions:
                return CircuitDecision(False, "circuit_capacity_exhausted")

            entries: list[tuple[CircuitKey, _CircuitEntry]] = []
            for key in normalized:
                entry = existing_by_key[key] or new_entries[key]
                entries.append((key, entry))

            # Validate every key first. No key transitions to half-open until
            # the complete deterministic set can be admitted atomically.
            probe_keys: list[CircuitKey] = []
            for key, entry in entries:
                if entry.rate_limit_until is not None and entry.rate_limit_until > now:
                    return CircuitDecision(False, self._reason(key))
                if entry.state is CircuitState.OPEN:
                    if entry.open_until is None or entry.open_until > now:
                        return CircuitDecision(False, self._reason(key))
                    if entry.probe_in_flight:
                        return CircuitDecision(False, self._reason(key))
                    probe_keys.append(key)
                elif entry.state is CircuitState.HALF_OPEN:
                    if entry.probe_in_flight:
                        return CircuitDecision(False, self._reason(key))
                    probe_keys.append(key)

            # All admission checks passed; only now mutate the bounded store.
            for candidate_key, _entry in eviction_candidates[:required_evictions]:
                self._entries.pop(candidate_key, None)
            for key in missing_keys:
                self._entries[key] = new_entries[key]
            for key in normalized:
                self._entries.move_to_end(key)

            for key, entry in entries:
                if key in probe_keys:
                    self._transition(entry, CircuitState.HALF_OPEN)
                    entry.probe_in_flight = True
            return CircuitDecision(True, lease=CircuitLease(normalized, tuple(probe_keys)))

    def acquire(
        self,
        keys: Iterable[CircuitKey] | CircuitKey,
        *additional_keys: CircuitKey,
    ) -> CircuitLease | None:
        decision = self.try_acquire(keys, *additional_keys)
        return decision.lease

    def _transition(self, entry: _CircuitEntry, state: CircuitState) -> None:
        if entry.state is state:
            return
        entry.state = state
        self.transition_count += 1

    @staticmethod
    def _result_failure(result: Any) -> FailureClass | None:
        if isinstance(result, FailureClass):
            return result
        failure = getattr(result, "failure", None)
        return failure if isinstance(failure, FailureClass) else None

    @staticmethod
    def _is_success(result: Any) -> bool:
        if result is None:
            return True
        if isinstance(result, FailureClass):
            return False
        failure = getattr(result, "failure", None)
        return failure is None

    @staticmethod
    def _is_client_disconnect(failure: FailureClass | None) -> bool:
        return bool(failure and (failure.client_disconnect or failure.reason is FailureReason.CLIENT_DISCONNECT))

    @staticmethod
    def _updates_for_failure(
        failure: FailureClass,
        keys: tuple[CircuitKey, ...],
    ) -> set[CircuitScope]:
        if CircuitRegistry._is_client_disconnect(failure):
            return set()
        if failure.safety_denial or failure.reason in {
            FailureReason.CONTENT_FILTER,
            FailureReason.INVALID_REQUEST,
            FailureReason.AUTH,
            FailureReason.AUTHENTICATION,
        }:
            return set()
        if failure.reason is FailureReason.RATE_LIMIT or failure.status_code == 429:
            return {CircuitScope.MODEL, CircuitScope.ACCOUNT}
        if failure.reason is FailureReason.SERVER_ERROR or failure.status_code == 500:
            return {CircuitScope.MODEL}
        if failure.reason is FailureReason.CONNECTION_ERROR or failure.status_code in {502, 503, 504}:
            return {CircuitScope.FAILURE_DOMAIN}
        if failure.scope is FailureScope.MODEL:
            return {CircuitScope.MODEL}
        if failure.scope is FailureScope.FAILURE_DOMAIN:
            return {CircuitScope.FAILURE_DOMAIN}
        if failure.scope is FailureScope.ACCOUNT:
            return {CircuitScope.ACCOUNT}
        return set()

    def release(
        self,
        lease: CircuitLease | None,
        result: Any = None,
        *,
        cancelled: bool = False,
    ) -> None:
        if lease is None:
            return
        with self._lock:
            if lease._released:
                return
            now = self._now()
            if now is None:
                # A probe must never remain reserved because an injected
                # health clock failed. Use the last valid sample as a stable
                # reference, fail closed for a fresh cooldown, and finalize
                # the lease only after cleanup has completed.
                self._recover_probe_after_clock_failure(lease)
                lease._released = True
                return
            try:
                failure = self._result_failure(result)
                if cancelled or self._is_client_disconnect(failure):
                    for key in lease.probe_keys:
                        entry = self._entries.get(key)
                        if entry is not None:
                            entry.probe_in_flight = False
                    return
                success = self._is_success(result)
                update_scopes = self._updates_for_failure(failure, lease.keys) if failure else set()
                for key in lease.keys:
                    entry = self._entries.get(key)
                    if entry is None:
                        continue
                    if key in lease.probe_keys:
                        entry.probe_in_flight = False
                    if success:
                        entry.failure_times.clear()
                        entry.rate_limit_until = None
                        entry.open_until = None
                        self._transition(entry, CircuitState.CLOSED)
                        continue
                    if failure is None or key.scope not in update_scopes:
                        continue
                    if failure.reason is FailureReason.RATE_LIMIT or failure.status_code == 429:
                        reset_ms = failure.retry_after_ms or 0
                        entry.rate_limit_until = now + max(0.0, float(reset_ms) / 1000.0)
                        continue
                    entry.failure_times.append(now)
                    self.failure_count += 1
                    if key in lease.probe_keys:
                        # A failed half-open probe is a direct health signal. It
                        # must reopen immediately even when rolling history was
                        # pruned below the normal threshold before this release.
                        entry.open_until = now + self.config.cooldown_seconds
                        self._transition(entry, CircuitState.OPEN)
                    elif len(entry.failure_times) >= self.config.failure_threshold:
                        entry.open_until = now + self.config.cooldown_seconds
                        self._transition(entry, CircuitState.OPEN)
            finally:
                lease._released = True

    def _recover_probe_after_clock_failure(self, lease: CircuitLease) -> None:
        reference = self._last_now
        if reference is None or not math.isfinite(reference):
            reference = 0.0
        for key in lease.probe_keys:
            entry = self._entries.get(key)
            if entry is None:
                continue
            entry.probe_in_flight = False
            entry.open_until = reference + self.config.cooldown_seconds
            self._transition(entry, CircuitState.OPEN)

    complete = release

    def record_failure(self, key: CircuitKey, failure: FailureClass) -> None:
        lease = self.acquire(key)
        if lease is not None:
            self.release(lease, failure)

    def record_success(self, key: CircuitKey) -> None:
        lease = self.acquire(key)
        if lease is not None:
            self.release(lease, None)

    def state(self, key: CircuitKey) -> CircuitState:
        with self._lock:
            now = self._now()
            entry = self._entries.get(key)
            if entry is None:
                return CircuitState.CLOSED
            if now is not None:
                self._prune_entry(entry, now)
                if entry.state is CircuitState.OPEN and entry.open_until is not None and entry.open_until <= now:
                    return CircuitState.HALF_OPEN
            return entry.state

    def snapshot(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            now = self._now()
            if now is not None:
                for entry in self._entries.values():
                    self._prune_entry(entry, now)
            return tuple(
                {
                    "scope": key.scope.value,
                    "provider": key.provider,
                    "key_hash": self._key_hash(key),
                    "state": (
                        CircuitState.HALF_OPEN.value
                        if now is not None
                        and entry.state is CircuitState.OPEN
                        and entry.open_until is not None
                        and entry.open_until <= now
                        else entry.state.value
                    ),
                    "failure_count": len(entry.failure_times),
                    "open_until": entry.open_until,
                    "rate_limit_until": entry.rate_limit_until,
                    "probe_in_flight": entry.probe_in_flight,
                }
                for key, entry in self._entries.items()
            )

    def snapshot_for(self, key: CircuitKey) -> dict[str, Any]:
        key_hash = self._key_hash(key)
        for item in self.snapshot():
            if item["key_hash"] == key_hash and item["scope"] == key.scope.value and item["provider"] == key.provider:
                return item
        return {
            "scope": key.scope.value,
            "provider": key.provider,
            "key_hash": key_hash,
            "state": CircuitState.CLOSED.value,
            "failure_count": 0,
            "open_until": None,
            "rate_limit_until": None,
            "probe_in_flight": False,
        }

    def metrics(self) -> dict[str, int]:
        with self._lock:
            states = {state: 0 for state in CircuitState}
            for entry in self._entries.values():
                states[entry.state] += 1
            return {
                "entries": len(self._entries),
                "closed": states[CircuitState.CLOSED],
                "open": states[CircuitState.OPEN],
                "half_open": states[CircuitState.HALF_OPEN],
                "transitions": self.transition_count,
                "failures": self.failure_count,
            }


def hash_circuit_identifier(value: str) -> str:
    """Return the existing privacy shape used for account/domain identities."""

    if not isinstance(value, str) or not value:
        raise ValueError("circuit identifier must be a non-empty string")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


__all__ = [
    "CircuitConfig",
    "CircuitDecision",
    "CircuitKey",
    "CircuitLease",
    "CircuitRegistry",
    "CircuitScope",
    "CircuitState",
    "hash_circuit_identifier",
]
