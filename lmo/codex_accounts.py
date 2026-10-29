"""Provider-neutral, process-local account pools for Codex-backed routes.

The pool owns only opaque profile metadata and routing state.  OAuth tokens,
account emails, and app-server auth storage remain outside Citadel.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import math
import logging
import threading
import time
from typing import Any, Iterator


logger = logging.getLogger(__name__)


def _redact_error_message(error: BaseException, limit: int = 300) -> str:
    return type(error).__name__[:64]


class AccountState(str, Enum):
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


class AccountFailure(str, Enum):
    REVOKED = "revoked"
    INVALID = "invalid"
    RATE_LIMITED = "rate_limited"
    USAGE_LIMIT = "usage_limit"
    UNAVAILABLE = "unavailable"
    CAPACITY_EXHAUSTED = "capacity_exhausted"
    SUCCESS = "success"
    AUTH_REVOKED = "revoked"
    INVALID_GRANT = "invalid"
    RATE_LIMIT = "rate_limited"


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    remaining_fraction: float | None = None
    reset_at: float | None = None
    observed_at: float | None = None
    usage: float = 0.0

    def __post_init__(self) -> None:
        if self.remaining_fraction is not None and (
            isinstance(self.remaining_fraction, bool)
            or not isinstance(self.remaining_fraction, (int, float))
            or not math.isfinite(float(self.remaining_fraction))
        ):
            raise ValueError("remaining_fraction must be finite or None")
        if self.remaining_fraction is not None and not 0.0 <= float(self.remaining_fraction) <= 1.0:
            raise ValueError("remaining_fraction must be between 0 and 1")
        if self.reset_at is not None and (
            isinstance(self.reset_at, bool)
            or not isinstance(self.reset_at, (int, float))
            or not math.isfinite(float(self.reset_at))
        ):
            raise ValueError("reset_at must be finite or None")
        if self.observed_at is not None and (
            isinstance(self.observed_at, bool)
            or not isinstance(self.observed_at, (int, float))
            or not math.isfinite(float(self.observed_at))
        ):
            raise ValueError("observed_at must be finite or None")
        if isinstance(self.usage, bool) or not isinstance(self.usage, (int, float)) or not math.isfinite(float(self.usage)):
            raise ValueError("usage must be finite")

    @property
    def limited(self) -> bool:
        return self.remaining_fraction is not None and self.remaining_fraction <= 0

    @property
    def remaining(self) -> float | None:
        return self.remaining_fraction


@dataclass(slots=True, repr=False)
class AccountProfile:
    profile_id: str
    authorization_group: str
    entitled_models: frozenset[str] = field(default_factory=frozenset)
    priority: int = 100
    state: AccountState = AccountState.HEALTHY
    quota: QuotaSnapshot = field(default_factory=QuotaSnapshot)
    active_turns: int = 0
    max_concurrent_turns: int = 1
    tools_disabled: bool = True
    enabled: bool = True
    last_refresh: float | None = None
    stale: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.profile_id, str) or not self.profile_id:
            raise ValueError("profile_id is required")
        if not isinstance(self.authorization_group, str) or not self.authorization_group:
            raise ValueError("authorization_group is required")
        self.entitled_models = frozenset(
            value for value in self.entitled_models if isinstance(value, str) and value
        )
        if isinstance(self.priority, bool) or not isinstance(self.priority, int) or not 0 <= self.priority <= 1000:
            raise ValueError("priority must be between 0 and 1000")
        if isinstance(self.active_turns, bool) or not isinstance(self.active_turns, int) or self.active_turns < 0:
            raise ValueError("active_turns must be non-negative")
        if isinstance(self.max_concurrent_turns, bool) or not isinstance(self.max_concurrent_turns, int) or not 1 <= self.max_concurrent_turns <= 16:
            raise ValueError("max_concurrent_turns must be between 1 and 16")
        if not isinstance(self.state, AccountState):
            self.state = AccountState(self.state)

    @property
    def id(self) -> str:
        return self.profile_id

    @property
    def account_id(self) -> str:
        return self.profile_id

    @property
    def opaque_id(self) -> str:
        return self.profile_id

    @property
    def account_hash(self) -> str:
        return _hash_identifier(self.profile_id)

    @property
    def utilization(self) -> float:
        return self.active_turns / self.max_concurrent_turns

    def __repr__(self) -> str:
        return (
            f"AccountProfile(account_hash={self.account_hash!r}, state={self.state.value!r}, "
            f"priority={self.priority}, active_turns={self.active_turns})"
        )


@dataclass(frozen=True, slots=True)
class AccountSelection:
    profile: AccountProfile
    model: str | None = None
    # A thread id is only populated for an existing affinity binding.  It is
    # deliberately not part of profile identity and is never included in
    # public account metadata.
    thread_id: str | None = None
    continuity: str = "new"

    @property
    def profile_id(self) -> str:
        return self.profile.profile_id

    @property
    def account(self) -> AccountProfile:
        return self.profile

    @property
    def id(self) -> str:
        return self.profile.profile_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self.profile, name)


class AccountLease:
    def __init__(self, pool: "AccountPool", profile_id: str, circuit_lease: Any = None) -> None:
        self._pool = pool
        self.profile_id = profile_id
        self._circuit_lease = circuit_lease
        self._released = False
        self._lock = threading.Lock()

    @property
    def account_hash(self) -> str:
        return _hash_identifier(self.profile_id)

    def release(self, result: Any = None) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._pool._release(self.profile_id, self._circuit_lease, result)

    def __enter__(self) -> "AccountLease":
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()


class AccountPool:
    """Concurrency-safe authorized account pool with deterministic selection."""

    def __init__(
        self,
        pool_id: str,
        authorization_group: str,
        profiles: Any = (),
        *,
        affinity_ttl_seconds: int = 86_400,
        state_ttl_seconds: float = 300.0,
        tie_break_secret: bytes | None = None,
        circuit_registry: Any = None,
        affinity: Any = None,
        affinity_store: Any = None,
    ) -> None:
        if not isinstance(pool_id, str) or not pool_id:
            raise ValueError("pool_id is required")
        if not isinstance(authorization_group, str) or not authorization_group:
            raise ValueError("authorization_group is required")
        self.pool_id = pool_id
        self.account_pool_id = pool_id
        self.authorization_group = authorization_group
        self.affinity_ttl_seconds = max(300, min(int(affinity_ttl_seconds), 604_800))
        self.state_ttl_seconds = max(0.0, float(state_ttl_seconds))
        self._tie_break_secret = tie_break_secret or hashlib.sha256(pool_id.encode()).digest()
        self.circuit_registry = circuit_registry
        self.affinity = affinity if affinity is not None else affinity_store
        self._profiles: dict[str, AccountProfile] = {}
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._change_version = 0
        self._refreshing: dict[str, threading.Event] = {}
        self._unavailable_since: dict[str, float] = {}
        self.refresh_count = 0
        self._refresh_retry_at: dict[str, float] = {}
        for profile in profiles:
            self.register(profile)

    def register(self, profile: AccountProfile) -> None:
        if not isinstance(profile, AccountProfile):
            raise TypeError("profiles must be AccountProfile values")
        if profile.authorization_group != self.authorization_group:
            raise ValueError("profile authorization_group does not match pool")
        with self._lock:
            if profile.profile_id in self._profiles:
                raise ValueError("duplicate profile")
            self._profiles[profile.profile_id] = profile
            if profile.state is AccountState.UNAVAILABLE:
                self._unavailable_since[profile.profile_id] = time.time()

    def get(self, profile_id: str) -> AccountProfile | None:
        with self._lock:
            return self._profiles.get(profile_id)

    @property
    def profiles(self) -> tuple[AccountProfile, ...]:
        with self._lock:
            return tuple(self._profiles.values())

    @property
    def change_version(self) -> int:
        with self._lock:
            return self._change_version

    def wait_for_change(self, version: int, timeout: float) -> None:
        """Wait without losing a release/refresh between selection and sleep."""
        with self._changed:
            self._changed.wait_for(lambda: self._change_version != version, timeout=max(0.0, timeout))

    def _notify_changed(self) -> None:
        # Call only while holding the pool lock, after publishing the change.
        self._change_version += 1
        self._changed.notify_all()

    def mark_stale(self, profile_id: str) -> None:
        with self._lock:
            profile = self._profiles.get(profile_id)
            if profile is not None:
                profile.stale = True

    def _eligible(self, profile: AccountProfile, model: str, now: float) -> bool:
        if not self._eligible_profile(profile, now):
            return False
        if not isinstance(model, str) or model not in profile.entitled_models:
            return False
        return True

    def _eligible_profile(
        self,
        profile: AccountProfile,
        now: float,
        *,
        ignore_capacity: bool = False,
        ignore_metadata_ttl: bool = False,
    ) -> bool:
        """Check every model-independent eligibility invariant.

        Selection and reservation share this predicate under ``_lock``. The
        reservation path uses it for legacy profile-only leases, while a
        model-bearing ``AccountSelection`` additionally checks entitlement.
        """
        if profile.profile_id in self._refreshing:
            return False
        if not profile.enabled or profile.authorization_group != self.authorization_group:
            return False
        if profile.state is not AccountState.HEALTHY:
            return False
        if not profile.tools_disabled or (not ignore_capacity and profile.active_turns >= profile.max_concurrent_turns):
            return False
        if profile.quota.limited or profile.stale:
            return False
        if profile.last_refresh is None:
            # A profile may be constructed with a fresh quota snapshot; an
            # explicit ``mark_stale`` is the only signal that state is stale.
            return True
        return (
            ignore_metadata_ttl
            or self.state_ttl_seconds <= 0
            or now - profile.last_refresh <= self.state_ttl_seconds
        )

    def eligible(self, model: str, *, now: float | None = None) -> tuple[AccountProfile, ...]:
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            return tuple(profile for profile in self._profiles.values() if self._eligible(profile, model, current))

    def _refresh_due(self, profile: AccountProfile, now: float) -> bool:
        # Never send metadata RPCs through the transport of an active turn.
        # Tool completion can replace that transport before a waiting RPC runs.
        if not profile.enabled or profile.active_turns:
            return False
        if now < self._refresh_retry_at.get(profile.profile_id, 0.0):
            return False
        if (profile.quota.limited and profile.quota.reset_at is not None
                and profile.quota.reset_at > time.time()):
            return False
        if profile.state in {AccountState.UNAVAILABLE, AccountState.RATE_LIMITED,
                             AccountState.CAPACITY_EXHAUSTED, AccountState.COOLDOWN}:
            return True
        if profile.state is not AccountState.HEALTHY:
            return False
        return (
            profile.last_refresh is None or profile.stale
            or (self.state_ttl_seconds > 0
                and now - profile.last_refresh > self.state_ttl_seconds)
        )

    def select(
        self,
        model: str,
        trace_id: str,
        *,
        now: float | None = None,
        refresh: Any = None,
        refresh_deadline: float | None = None,
        refresh_slice_seconds: float | None = None,
        exclude_profile_id: str | None = None,
    ) -> AccountSelection | None:
        if not isinstance(trace_id, str) or not trace_id:
            trace_id = "unknown"
        current = time.monotonic() if now is None else float(now)
        eligible = self.eligible(model, now=current)
        if exclude_profile_id is not None:
            eligible = tuple(p for p in eligible if p.profile_id != exclude_profile_id)
        if not eligible and callable(refresh):
            with self._lock:
                stale = [
                    profile
                    for profile in self._profiles.values()
                    if profile.profile_id != exclude_profile_id
                    and self._refresh_due(profile, current)
                ]
            # Refresh healthy-state profiles first: a sick account (for
            # example rate-limited with an unresponsive app-server) must not
            # consume the refresh budget of accounts that can serve traffic.
            stale.sort(key=lambda profile: 0 if profile.state is AccountState.HEALTHY else 1)
            for profile in stale:
                deadline = refresh_deadline
                if refresh_slice_seconds is not None:
                    slice_deadline = time.monotonic() + refresh_slice_seconds
                    deadline = min(deadline, slice_deadline) if deadline is not None else slice_deadline
                self.refresh(
                    profile.profile_id,
                    refresh,
                    only_if_due=True,
                    deadline=deadline,
                )
        eligible = self.eligible(model, now=current)
        if exclude_profile_id is not None:
            eligible = tuple(profile for profile in eligible if profile.profile_id != exclude_profile_id)
        if not eligible:
            return None
        def tie(profile: AccountProfile) -> str:
            return hmac.new(
                self._tie_break_secret,
                (trace_id + ":" + profile.profile_id).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

        profile = sorted(
            eligible,
            key=lambda item: (
                item.priority,
                -item.quota.remaining_fraction if item.quota.remaining_fraction is not None else 1.0,
                item.utilization,
                item.quota.usage,
                tie(item),
            ),
        )[0]
        return AccountSelection(profile, model)

    def lease(self, selection: AccountSelection | AccountProfile | str) -> AccountLease:
        profile_id = (
            selection.profile_id
            if isinstance(selection, (AccountSelection, AccountProfile))
            else selection
        )
        if not isinstance(profile_id, str):
            raise TypeError("account lease requires a selected profile")
        with self._lock:
            profile = self._profiles.get(profile_id)
            if profile is None:
                raise RuntimeError("account lease unavailable")
            now = time.monotonic()
            # Revalidate the exact model-bearing selection immediately before
            # the reservation. A profile can lose entitlement/quota or become
            # stale after select(); do not reserve it on the old snapshot.
            if isinstance(selection, AccountSelection):
                eligible = self._eligible(profile, selection.model, now)
            else:
                # Preserve the legacy profile/string lease API, which has no
                # model to validate, while still checking every other current
                # eligibility invariant under the same lock.
                eligible = self._eligible_profile(profile, now)
            if not eligible:
                raise RuntimeError("account lease unavailable")
            circuit_lease = None
            if self.circuit_registry is not None and isinstance(selection, AccountSelection) and selection.model:
                try:
                    from .failover_circuit import CircuitKey

                    decision = self.circuit_registry.try_acquire(
                        CircuitKey.account("openai-codex", profile.account_hash, selection.model)
                    )
                    if not decision.allowed:
                        raise RuntimeError("account circuit unavailable")
                    circuit_lease = decision.lease
                except ImportError:
                    circuit_lease = None
            profile.active_turns += 1
            return AccountLease(self, profile_id, circuit_lease)

    def _release(self, profile_id: str, circuit_lease: Any = None, result: Any = None) -> None:
        with self._lock:
            profile = self._profiles.get(profile_id)
            if profile is not None:
                profile.active_turns = max(0, profile.active_turns - 1)
            self._notify_changed()
        if circuit_lease is not None and self.circuit_registry is not None:
            try:
                self.circuit_registry.release(circuit_lease, result)
            except Exception:
                pass

    def update_quota(self, profile_id: str, quota: QuotaSnapshot) -> None:
        if not isinstance(quota, QuotaSnapshot):
            raise TypeError("quota must be QuotaSnapshot")
        with self._lock:
            profile = self._profiles[profile_id]
            profile.quota = quota
            profile.last_refresh = quota.observed_at if quota.observed_at is not None else time.monotonic()
            profile.stale = False
            if profile.state is AccountState.RATE_LIMITED and not quota.limited:
                profile.state = AccountState.HEALTHY

    def record_failure(self, profile_id: str, failure: AccountFailure | str) -> None:
        failure = AccountFailure(failure)
        with self._lock:
            profile = self._profiles[profile_id]
            if failure in {AccountFailure.UNAVAILABLE, AccountFailure.RATE_LIMITED,
                           AccountFailure.USAGE_LIMIT, AccountFailure.CAPACITY_EXHAUSTED}:
                self._refresh_retry_at[profile_id] = time.monotonic() + 5.0
            if failure in {AccountFailure.REVOKED, AccountFailure.INVALID}:
                profile.state = AccountState.AUTH_ERROR
            elif failure in {AccountFailure.RATE_LIMITED, AccountFailure.USAGE_LIMIT}:
                profile.state = AccountState.RATE_LIMITED
            elif failure is AccountFailure.CAPACITY_EXHAUSTED:
                profile.state = AccountState.CAPACITY_EXHAUSTED
            elif failure is AccountFailure.UNAVAILABLE:
                profile.state = AccountState.UNAVAILABLE
            elif failure is AccountFailure.SUCCESS:
                profile.state = AccountState.HEALTHY
            if profile.state is AccountState.UNAVAILABLE:
                self._unavailable_since.setdefault(profile_id, time.time())
            else:
                self._unavailable_since.pop(profile_id, None)

    def refresh(
        self,
        profile_id: str,
        callback: Any,
        *,
        only_if_due: bool = False,
        deadline: float | None = None,
    ) -> bool:
        if not callable(callback):
            raise TypeError("refresh callback must be callable")
        with self._lock:
            if profile_id not in self._profiles:
                return False
            profile = self._profiles[profile_id]
            if profile.active_turns:
                return False
            if deadline is not None and time.monotonic() >= deadline:
                return False
            event = self._refreshing.get(profile_id)
            if event is None:
                if only_if_due and not self._refresh_due(profile, time.monotonic()):
                    return False
                event = threading.Event()
                self._refreshing[profile_id] = event
                owner = True
            else:
                owner = False
        if not owner:
            timeout = 30.0
            if deadline is not None:
                timeout = max(0.0, min(timeout, deadline - time.monotonic()))
            if not event.wait(timeout):
                return False
            if deadline is not None and time.monotonic() >= deadline:
                return False
            profile = self.get(profile_id)
            return profile is not None and profile.state is AccountState.HEALTHY
        try:
            if deadline is not None and time.monotonic() >= deadline:
                return False
            result = callback(self.get(profile_id))
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if result is None:
                # A bounded caller can deliberately skip an adapter that has
                # no deadline-capable metadata API. Do not turn that choice
                # into an unavailable account state.
                return False
            self._apply_refresh(profile_id, result)
            with self._lock:
                self.refresh_count += 1
            return True
        except Exception as error:
            self.record_failure(profile_id, AccountFailure.UNAVAILABLE)
            logger.warning("[errlog2 %s] Codex account metadata refresh failed: account=%s error_type=%s error=%s thread=%s; retry in 5s",
                           __import__("datetime").datetime.now().astimezone().isoformat(timespec="milliseconds"), self.get(profile_id).account_hash, type(error).__name__,
                           _redact_error_message(error), threading.current_thread().name)
            return False
        finally:
            with self._lock:
                event = self._refreshing.pop(profile_id, None)
                if event is not None:
                    event.set()
                self._notify_changed()

    def _apply_refresh(self, profile_id: str, result: Any) -> None:
        if not isinstance(result, dict):
            raise ValueError("refresh result must be a mapping")
        with self._lock:
            profile = self._profiles[profile_id]
            state = result.get("state", AccountState.HEALTHY)
            profile.state = state if isinstance(state, AccountState) else AccountState(state)
            if profile.state is AccountState.UNAVAILABLE:
                self._unavailable_since.setdefault(profile_id, time.time())
            else:
                self._unavailable_since.pop(profile_id, None)
            entitled = result.get("entitled_models")
            if entitled is not None:
                profile.entitled_models = frozenset(item for item in entitled if isinstance(item, str))
            profile.last_refresh = time.monotonic()
            profile.stale = False
            self._refresh_retry_at.pop(profile_id, None)
            if "quota" in result and isinstance(result["quota"], QuotaSnapshot):
                profile.quota = result["quota"]

    def snapshot(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(
                {
                    "account_hash": profile.account_hash,
                    "state": profile.state.value,
                    "enabled": profile.enabled,
                    "priority": profile.priority,
                    "active_turns": profile.active_turns,
                    "max_concurrent_turns": profile.max_concurrent_turns,
                    "entitled_model_count": len(profile.entitled_models),
                    "remaining_fraction": profile.quota.remaining_fraction,
                }
                for profile in self._profiles.values()
            )

    def _eligibility_detail(self, model: str, exclude_profile_id: str | None) -> dict[str, Any]:
        """Bounded failure-only metadata; caller holds the pool lock."""
        accounts = []
        now = time.monotonic()
        for profile in self._profiles.values():
            if len(accounts) >= 64:
                break
            reasons = []
            if profile.profile_id == exclude_profile_id:
                reasons.append("excluded")
            if not profile.enabled:
                reasons.append("disabled")
            if profile.authorization_group != self.authorization_group:
                reasons.append("authorization")
            if not profile.tools_disabled:
                reasons.append("tools_enabled")
            if profile.profile_id in self._refreshing:
                reasons.append("refreshing")
            if profile.state in {AccountState.AUTH_ERROR, AccountState.ENROLLMENT_REQUIRED}:
                reasons.append("auth")
            elif profile.state is not AccountState.HEALTHY:
                reasons.append(profile.state.value)
            if profile.quota.limited:
                reasons.append("quota")
            if profile.active_turns >= profile.max_concurrent_turns:
                reasons.append("busy")
            if model not in profile.entitled_models:
                reasons.append("not_entitled")
            if profile.stale or (profile.last_refresh is not None and self.state_ttl_seconds > 0
                                 and now - profile.last_refresh > self.state_ttl_seconds):
                reasons.append("stale_metadata")
            entry = {"account_hash": profile.account_hash, "reasons": reasons}
            if profile.state is AccountState.UNAVAILABLE:
                # Unix seconds, comparable to trace.ts; admission uses monotonic time.
                entry["unavailable_since"] = self._unavailable_since.get(profile.profile_id)
            accounts.append(entry)
        return {"accounts": accounts, "truncated": len(self._profiles) > len(accounts)}

    def exhaustion_status(self, model: str, *, exclude_profile_id: str | None = None) -> ExhaustionStatus:
        """Classify exhaustion without exposing account or provider details."""
        with self._lock:
            detail = self._eligibility_detail(model, exclude_profile_id)
            # Only an in-progress refresh can justify recovery waiting. It may
            # discover initial entitlement, but cannot repair disabled/auth/tool
            # policy or a known entitlement to a different model.
            refreshing = any(
                profile.profile_id in self._refreshing
                and profile.profile_id != exclude_profile_id
                and profile.enabled and profile.tools_disabled
                and profile.authorization_group == self.authorization_group
                and profile.state in {AccountState.HEALTHY, AccountState.UNAVAILABLE,
                                      AccountState.RATE_LIMITED, AccountState.CAPACITY_EXHAUSTED,
                                      AccountState.COOLDOWN}
                and (not profile.entitled_models or model in profile.entitled_models)
                for profile in self._profiles.values()
            )
            candidates = tuple(
                profile
                for profile in self._profiles.values()
                if profile.enabled
                and profile.profile_id != exclude_profile_id
                and profile.authorization_group == self.authorization_group
                and isinstance(model, str)
                and model in profile.entitled_models
            )
            rate_limited = tuple(
                profile
                for profile in candidates
                if profile.state is AccountState.RATE_LIMITED or profile.quota.limited
            )
            if any(
                self._eligible_profile(
                    profile,
                    time.monotonic(),
                    ignore_capacity=True,
                    ignore_metadata_ttl=True,
                )
                and profile.active_turns >= profile.max_concurrent_turns
                for profile in candidates
            ):
                return ExhaustionStatus(429, "accounts_busy", detail=detail, refreshing=refreshing)
            if candidates and len(rate_limited) == len(candidates):
                resets = [
                    profile.quota.reset_at
                    for profile in rate_limited
                    if profile.quota.reset_at is not None and math.isfinite(float(profile.quota.reset_at))
                ]
                return ExhaustionStatus(429, "all_accounts_rate_limited", min(resets) if resets else None,
                                        detail=detail, refreshing=refreshing)
            # Selection may have raced a release or successful refresh. Let
            # admission reselect instead of reporting a spurious 503.
            available = any(self._eligible(profile, model, time.monotonic()) for profile in candidates)
            return ExhaustionStatus(503, "no_eligible_account", detail=detail,
                                    refreshing=refreshing, available=available)

    # Short aliases keep adapter integration independent of the concrete pool
    # implementation while preserving one sanitized classification.
    exhaustion = exhaustion_status
    status_for = exhaustion_status

    def select_with_fallback(
        self,
        model: str,
        trace_id: str,
        fallback: Any,
        **kwargs: Any,
    ) -> Any:
        selection = self.select(model, trace_id, **kwargs)
        if selection is not None:
            return selection
        if not callable(fallback):
            return None
        try:
            return fallback()
        except Exception:
            # Configured fallback is best-effort and must not replace the
            # deterministic exhaustion path with an arbitrary exception.
            return None

    def revoke(self, profile_id: str) -> None:
        with self._lock:
            profile = self._profiles.get(profile_id)
            if profile is not None:
                profile.state = AccountState.AUTH_ERROR
                profile.enabled = False

    delete = revoke
    report_failure = record_failure
    mark_failure = record_failure
    refresh_account = refresh
    acquire = lease

    select_account = select
    select_profile = select
    choose = select
    eligible_profiles = eligible


@dataclass(frozen=True, slots=True, repr=False)
class RebindDecision:
    """Bounded internal result for a pre-output conversation rebind."""

    allowed: bool
    reason: str
    status_code: int | None = None
    profile_id: str | None = None
    thread_id: str | None = None
    continuity: str = "none"
    headers: dict[str, str] = field(default_factory=dict)
    selection: AccountSelection | None = None

    @property
    def account_hash(self) -> str | None:
        return _hash_identifier(self.profile_id) if self.profile_id else None

    def __repr__(self) -> str:
        return (
            f"RebindDecision(allowed={self.allowed!r}, reason={self.reason!r}, "
            f"status_code={self.status_code!r}, account_hash={self.account_hash!r}, "
            f"continuity={self.continuity!r})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class ExhaustionStatus:
    """Sanitized public classification when an account pool has no choice."""

    status_code: int
    reason: str
    reset_at: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    refreshing: bool = False
    available: bool = False

    @property
    def code(self) -> int:
        return self.status_code

    @property
    def retry_after(self) -> int | None:
        if self.reset_at is None:
            return None
        try:
            delay = max(0.0, self.reset_at - time.time())
            return max(1, int(math.ceil(delay)))
        except Exception:
            return None

    def __repr__(self) -> str:
        return f"ExhaustionStatus(status_code={self.status_code}, reason={self.reason!r})"


class AccountSelector:
    """Pool selection with principal-bound conversation affinity.

    The selector is intentionally a small adapter around ``AccountPool`` so
    existing callers retain the legacy stateless selection behavior.  An
    affinity store is optional and never makes a request fail.
    """

    def __init__(self, pool: AccountPool, affinity: Any = None) -> None:
        if not isinstance(pool, AccountPool):
            raise TypeError("selector requires an AccountPool")
        self.pool = pool
        self.affinity = affinity if affinity is not None else getattr(pool, "affinity", None)

    def select(
        self,
        model: str,
        trace_id: str = "unknown",
        *,
        principal: str | None = None,
        conversation: str | None = None,
        conversation_id: str | None = None,
        now: float | None = None,
        refresh: Any = None,
        exclude_profile_id: str | None = None,
    ) -> AccountSelection | None:
        conversation_key = conversation_id if conversation_id is not None else conversation
        if self.affinity is not None and isinstance(principal, str) and conversation_key:
            try:
                record = self.affinity.get(principal, conversation_key, now=now)
            except Exception:
                record = None
            if record is not None and record.model == model and record.profile_id != exclude_profile_id:
                profile = self.pool.get(record.profile_id)
                try:
                    current = time.monotonic() if now is None else float(now)
                    if profile is not None and self.pool._eligible(profile, model, current):
                        return AccountSelection(profile, model, record.thread_id, "sticky")
                except Exception:
                    pass
        return self.pool.select(
            model,
            trace_id,
            now=now,
            refresh=refresh,
            exclude_profile_id=exclude_profile_id,
        )

    choose = select
    select_account = select


class ConversationRebinder:
    """Safely reconstruct a conversation on another eligible account.

    Rebinding is permitted only for an explicit pre-output quota/rate-limit
    rejection and complete request history.  Thread creation is injected by
    the app-server adapter; this class never exchanges OAuth credentials.
    """

    def __init__(
        self,
        pool: AccountPool,
        affinity: AffinityStore | None = None,
        *,
        thread_factory: Any = None,
        selector: AccountSelector | None = None,
    ) -> None:
        if not isinstance(pool, AccountPool):
            raise TypeError("rebinder requires an AccountPool")
        self.pool = pool
        self.affinity = affinity if affinity is not None else getattr(pool, "affinity", None)
        self.thread_factory = thread_factory
        self.selector = selector or AccountSelector(pool, self.affinity)

    @staticmethod
    def _has_full_history(history: Any) -> bool:
        if not isinstance(history, dict):
            return False
        # Chat Completions carries all messages; Responses carries all input.
        entries = history.get("messages", history.get("input"))
        if not isinstance(entries, (list, tuple)) or not entries:
            return False
        if len(entries) > 10_000:
            return False
        return all(isinstance(item, (dict, str)) and bool(item) for item in entries)

    @staticmethod
    def _is_quota_rejection(failure: Any, quota_rejected: bool) -> bool:
        if quota_rejected:
            return True
        if isinstance(failure, AccountFailure):
            return failure in {AccountFailure.RATE_LIMITED, AccountFailure.USAGE_LIMIT}
        if isinstance(failure, str):
            return failure.lower() in {
                "rate_limited",
                "rate_limit",
                "usage_limit",
                "429",
            }
        return False

    @staticmethod
    def _blocked_after_output(**flags: Any) -> bool:
        names = (
            "upstream_output_seen",
            "downstream_output_seen",
            "output_seen",
            "tool_output_seen",
            "tool_delta_seen",
            "tool_execution_started",
            "irreversible_action",
        )
        return any(flags.get(name) is True for name in names)

    def _thread_id(self, principal: str, conversation: str, profile: AccountProfile) -> str:
        # Internal-only opaque id; a real app-server factory normally replaces it.
        material = f"{principal}\0{conversation}\0{profile.profile_id}\0{time.monotonic_ns()}"
        return "thread-" + hmac.new(
            self.pool._tie_break_secret, material.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]

    def rebind(
        self,
        principal: str,
        conversation: str,
        model: str,
        history: Any,
        *,
        prior_profile_id: str | None = None,
        quota_rejected: bool = False,
        failure: Any = None,
        trace_id: str = "unknown",
        now: float | None = None,
        refresh: Any = None,
        **flags: Any,
    ) -> RebindDecision:
        if not self._is_quota_rejection(failure, quota_rejected):
            return RebindDecision(False, "rebind_not_permitted")
        if self._blocked_after_output(**flags):
            return RebindDecision(False, "rebind_after_output")
        if not self._has_full_history(history):
            return RebindDecision(
                False,
                "conversation_rebind_requires_history",
                status_code=409,
            )
        if (
            not isinstance(principal, str)
            or not principal
            or not isinstance(conversation, str)
            or not conversation
            or not isinstance(model, str)
            or not model
        ):
            return RebindDecision(False, "invalid_rebind_context", status_code=400)
        selection = self.selector.select(
            model,
            trace_id,
            principal=principal,
            conversation=conversation,
            now=now,
            refresh=refresh,
            exclude_profile_id=prior_profile_id,
        )
        if selection is None:
            status = self.pool.exhaustion_status(model)
            return RebindDecision(False, status.reason, status_code=status.status_code)
        profile = selection.profile
        try:
            if self.thread_factory is None:
                thread_id = self._thread_id(principal, conversation, profile)
            else:
                thread_id = self.thread_factory(profile, model, history)
            if not isinstance(thread_id, str) or not thread_id or len(thread_id) > AffinityStore.MAX_COMPONENT_LENGTH:
                return RebindDecision(False, "thread_creation_failed")
        except Exception:
            return RebindDecision(False, "thread_creation_failed")
        if self.affinity is not None:
            try:
                # Affinity is optional; selection remains valid if this metadata
                # write is unavailable (for example, a broken monotonic clock).
                self.affinity.bind(
                    principal,
                    conversation,
                    profile.profile_id,
                    thread_id,
                    model,
                    now=now,
                )
            except Exception:
                pass
        return RebindDecision(
            True,
            "conversation_rebound",
            profile_id=profile.profile_id,
            thread_id=thread_id,
            continuity="reconstructed",
            headers={"X-Citadel-Continuity": "reconstructed"},
            selection=AccountSelection(profile, model, thread_id, "reconstructed"),
        )


@dataclass(frozen=True, slots=True, repr=False)
class AffinityRecord:
    profile_id: str
    thread_id: str
    model: str
    updated_at: float

    def __repr__(self) -> str:
        return f"AffinityRecord(profile_hash={_hash_identifier(self.profile_id)!r}, model={self.model!r})"


class AffinityStore:
    """TTL-bound principal/conversation affinity with hashed keys."""

    MAX_ENTRIES = 10_000
    MAX_COMPONENT_LENGTH = 256

    def __init__(
        self,
        *,
        ttl_seconds: int = 86_400,
        max_entries: int = 1_000,
        secret: bytes | None = None,
        monotonic: Any = None,
    ) -> None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            raise ValueError("ttl_seconds must be numeric")
        if not 1 <= float(ttl_seconds) <= 604_800 or not math.isfinite(float(ttl_seconds)):
            raise ValueError("ttl_seconds must be between 1 and 604800")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or not 1 <= max_entries <= self.MAX_ENTRIES:
            raise ValueError("max_entries must be between 1 and 10000")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._secret = secret or hashlib.sha256(b"citadel-affinity").digest()
        self._records: dict[str, AffinityRecord] = {}
        self._lock = threading.RLock()
        self._monotonic = monotonic or time.monotonic

    def _validate_component(self, value: Any, name: str) -> str:
        if not isinstance(value, str) or not value or len(value) > self.MAX_COMPONENT_LENGTH:
            raise ValueError(f"{name} must be a bounded non-empty string")
        return value

    def _now(self, value: float | None = None) -> float:
        current = self._monotonic() if value is None else value
        if isinstance(current, bool) or not isinstance(current, (int, float)) or not math.isfinite(float(current)):
            raise ValueError("affinity clock must be finite")
        return float(current)

    def _prune_locked(self, now: float) -> None:
        expired = [
            key
            for key, record in self._records.items()
            if now - record.updated_at >= self.ttl_seconds
        ]
        for key in expired:
            self._records.pop(key, None)

    def _key(self, principal: str, conversation: str) -> str:
        return hmac.new(self._secret, (principal + "\0" + conversation).encode(), hashlib.sha256).hexdigest()

    def bind(self, principal: str, conversation: str, profile_id: str, thread_id: str, model: str, *, now: float | None = None) -> bool:
        principal = self._validate_component(principal, "principal")
        conversation = self._validate_component(conversation, "conversation")
        profile_id = self._validate_component(profile_id, "profile_id")
        thread_id = self._validate_component(thread_id, "thread_id")
        model = self._validate_component(model, "model")
        try:
            current = self._now(now)
        except Exception:
            # Affinity is optional metadata and must never make routing fail;
            # a broken injected clock therefore denies the bind silently.
            return False
        with self._lock:
            self._prune_locked(current)
            key = self._key(principal, conversation)
            if key not in self._records and len(self._records) >= self.max_entries:
                # Never evict live affinity.  A caller may retry after the
                # next bounded prune/sweep.
                return False
            self._records[key] = AffinityRecord(profile_id, thread_id, model, current)
            return True

    def get(self, principal: str, conversation: str, *, now: float | None = None) -> AffinityRecord | None:
        if (
            not isinstance(principal, str)
            or not principal
            or len(principal) > self.MAX_COMPONENT_LENGTH
            or not isinstance(conversation, str)
            or not conversation
            or len(conversation) > self.MAX_COMPONENT_LENGTH
        ):
            return None
        try:
            current = self._now(now)
        except Exception:
            return None
        with self._lock:
            self._prune_locked(current)
            key = self._key(principal, conversation)
            return self._records.get(key)

    def delete(self, principal: str, conversation: str) -> None:
        principal = self._validate_component(principal, "principal")
        conversation = self._validate_component(conversation, "conversation")
        with self._lock:
            self._records.pop(self._key(principal, conversation), None)

    def snapshot(self, *, now: float | None = None) -> tuple[dict[str, Any], ...]:
        try:
            current = self._now(now)
        except Exception:
            return ()
        with self._lock:
            self._prune_locked(current)
            return tuple(
                {
                    "affinity_key_hash": key[:16],
                    "account_hash": _hash_identifier(record.profile_id),
                    "thread_hash": _hash_identifier(record.thread_id),
                    "model": record.model,
                    "updated_at": record.updated_at,
                }
                for key, record in self._records.items()
            )

    lookup = get
    set = bind


def _hash_identifier(value: Any) -> str:
    return "h:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]


AccountPoolProfile = AccountProfile
AccountPoolConfig = AccountPool
ProfileState = AccountState
