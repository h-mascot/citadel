"""Secure, opt-in composition for Codex app-server profiles.

The runtime is deliberately separate from request dispatch.  It composes only
already-validated configuration into owned, injectable resources; it never
enrolls an account, reads an auth home, or performs a network request.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import inspect
from types import MappingProxyType
from typing import Any, Callable
import time
import uuid

from .codex_accounts import AccountFailure, AccountPool, AccountProfile, AccountState, ExhaustionStatus, QuotaSnapshot
from .codex_provider import AuthenticationProviderFailure, CodexProviderAdapter, CodexProviderError, CodexSubprocessTransport
from .codex_supervisor import CodexProfileSupervisor
from .config import CodexProviderConfig


class CodexRuntimeError(RuntimeError):
    """Base class for bounded runtime composition failures."""


class CodexAccountUnavailable(CodexRuntimeError):
    """Sanitized pool exhaustion, preserving its public HTTP/retry contract."""

    def __init__(self, status: ExhaustionStatus) -> None:
        super().__init__(status.reason)
        self.status = status
        self.diagnostics = {"codex_pool_eligibility": status.detail}


class UnsupportedCodexTransport(CodexRuntimeError, ValueError):
    """A configured transport is not supported by this runtime composition."""


UnsupportedTransport = UnsupportedCodexTransport


@dataclass(frozen=True, slots=True)
class CodexProfileResources:
    """Owned resources for one enabled, stdio Codex profile."""

    profile: Any
    transport: Any
    adapter: Any
    supervisor: CodexProfileSupervisor
    turn_timeout_seconds: float = 300.0

    @property
    def profile_id(self) -> str:
        return str(getattr(self.profile, "id"))

    @property
    def auth_home(self) -> Any:
        return getattr(self.profile, "auth_home", None)


class _LeasedStream:
    def __init__(
        self,
        stream: Any,
        lease: Any,
        *,
        profile_id: str | None = None,
        retry_factory: Callable[[CodexProviderError, str | None], Any] | None = None,
        failure_recorder: Callable[[str, CodexProviderError], None] | None = None,
    ) -> None:
        self._stream = stream
        self._iterator = iter(stream)
        self._lease = lease
        self._profile_id = profile_id
        self._retry_factory = retry_factory
        self._failure_recorder = failure_recorder
        self._output_seen = False
        self._closed = False

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            try:
                item = next(self._iterator)
                self._output_seen = True
                return item
            except StopIteration:
                self.close()
                raise
            except CodexProviderError as error:
                if self._failure_recorder is not None:
                    self._failure_recorder(self._profile_id, error)
                self.close(error)
                if (
                    not self._output_seen
                    and not error.accepted
                    and getattr(error, "code", "") in {"rate_limited", "usage_limit", "protocol_error"}
                    and callable(self._retry_factory)
                ):
                    replacement = self._retry_factory(error, self._profile_id)
                    if not isinstance(replacement, tuple) or len(replacement) != 3:
                        raise CodexRuntimeError("stream failover unavailable")
                    self._stream, self._lease, self._profile_id = replacement
                    self._iterator = iter(self._stream)
                    self._closed = False
                    continue
                raise
            except Exception:
                self.close()
                raise

    @property
    def diagnostics(self) -> dict[str, Any]:
        return getattr(self._stream, "diagnostics", {})

    def close(self, result: Any = None) -> None:
        if self._closed:
            return
        self._closed = True
        closer = getattr(self._stream, "close", None)
        try:
            if callable(closer):
                closer()
        finally:
            self._lease.release(result)


class PooledCodexAdapter:
    """Select one entitled account for a configured canonical Codex model."""

    CAPACITY_WAIT_SECONDS = 30.0
    CAPACITY_POLL_SECONDS = 0.1
    # One sick account must not consume the whole capacity window during
    # metadata refresh and starve healthy accounts (2026-10-26 wedge).
    METADATA_SLICE_SECONDS = 8.0

    provider_kind = "codex_app_server"
    uses_api_key = False
    MAX_SELECTION_ATTEMPTS = 64

    def __init__(self, route: Any, pool: AccountPool, resources: Mapping[str, CodexProfileResources]) -> None:
        self.route = route
        self.pool = pool
        self.resources = dict(resources)

    @staticmethod
    def _accepts_keyword(callback: Any, name: str) -> bool:
        try:
            parameters = inspect.signature(callback).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def _refresh(
        self,
        profile: AccountProfile,
        *,
        deadline: float | None = None,
        trace_id: str = "unknown",
    ) -> dict[str, Any] | None:
        resource = self.resources.get(profile.profile_id)
        if resource is None:
            return {"state": AccountState.UNAVAILABLE}
        configure = getattr(getattr(resource, "transport", None), "set_diagnostic_context", None)
        if callable(configure):
            configure(trace_id, profile.account_hash)
        try:
            snapshot = getattr(resource.adapter, "read_profile_metadata", None)
            if callable(snapshot):
                kwargs = {"reset_transport": profile.state is AccountState.UNAVAILABLE}
                if deadline is not None:
                    if not self._accepts_keyword(snapshot, "deadline"):
                        return None
                    kwargs["deadline"] = deadline
                state, entitled, limits = snapshot(**kwargs)
            else:
                if deadline is not None:
                    # The legacy three-call contract remains valid for initial
                    # injected-adapter selection, but it cannot be used for a
                    # bounded wait without risking an unbounded RPC.
                    return None
                state = resource.adapter.read_account_state()
                entitled = resource.adapter.discover_entitlements()
                limits = resource.adapter.read_limits()
        except AuthenticationProviderFailure:
            return {"state": AccountState.AUTH_ERROR, "entitled_models": ()}
        if not state.authenticated:
            return {"state": AccountState.ENROLLMENT_REQUIRED, "entitled_models": ()}
        quota = QuotaSnapshot(
            remaining_fraction=limits.remaining_fraction,
            reset_at=limits.reset_at,
            observed_at=time.monotonic(),
        )
        return {"state": AccountState.RATE_LIMITED if quota.limited else AccountState.HEALTHY, "entitled_models": entitled, "quota": quota}

    def _initial_refresh(self, deadline: float, trace_id: str = "unknown") -> Callable[[AccountProfile], dict[str, Any] | None]:
        def refresh(profile: AccountProfile) -> dict[str, Any] | None:
            if time.monotonic() >= deadline:
                return None
            # Each profile gets its own bounded metadata slice so a wedged
            # app-server behind one account cannot consume the shared capacity
            # window before healthy accounts are refreshed.
            slice_deadline = min(deadline, time.monotonic() + self.METADATA_SLICE_SECONDS)
            resource = self.resources.get(profile.profile_id)
            snapshot = getattr(resource.adapter, "read_profile_metadata", None) if resource is not None else None
            if callable(snapshot) and self._accepts_keyword(snapshot, "deadline"):
                result = self._refresh(profile, deadline=slice_deadline, trace_id=trace_id)
            else:
                # Preserve the original injected-adapter behavior for legacy
                # metadata methods and snapshots without a deadline keyword.
                result = self._refresh(profile, trace_id=trace_id)
            if time.monotonic() >= deadline:
                return None
            return result

        return refresh

    def _admission_refresh(self, deadline: float, trace_id: str = "unknown") -> Callable[[AccountProfile], dict[str, Any] | None]:
        def refresh(profile: AccountProfile) -> dict[str, Any] | None:
            if time.monotonic() >= deadline:
                return None
            return self._refresh(
                profile,
                deadline=min(deadline, time.monotonic() + self.METADATA_SLICE_SECONDS),
                trace_id=trace_id,
            )

        return refresh

    @staticmethod
    def _account_failure(error: CodexProviderError) -> AccountFailure:
        code = getattr(error, "code", "")
        if code == "usage_limit":
            return AccountFailure.USAGE_LIMIT
        if code == "protocol_error":
            # Pre-acceptance startup failure: bounded-unavailable with the
            # existing five-second metadata-refresh retry, never rate-limited.
            return AccountFailure.UNAVAILABLE
        return AccountFailure.RATE_LIMITED

    def _selection_attempt_limit(self) -> int:
        """Bound one request's account-selection work to the pool size."""
        try:
            profile_count = len(self.pool.profiles)
        except (AttributeError, TypeError):
            profile_count = 1
        return max(1, min(profile_count, self.MAX_SELECTION_ATTEMPTS))

    def _lost_capacity_after_select(self, selection: Any) -> bool:
        """Identify only the select-to-lease capacity validation race.

        ``AccountPool.lease`` revalidates the selected profile under its lock
        and reports all validation failures with the same RuntimeError.  Read
        the current profile state here so unrelated lease failures continue to
        propagate instead of being silently treated as failover signals.
        """
        getter = getattr(self.pool, "get", None)
        if not callable(getter):
            return False
        profile = getter(getattr(selection, "profile_id", None))
        if profile is None:
            return False
        return profile.active_turns >= profile.max_concurrent_turns

    def _open_stream(
        self,
        request: Mapping[str, Any],
        trace_id: str,
        *,
        capacity_deadline: float,
        exclude_profile_id: str | None = None,
        stream: bool = True,
    ) -> tuple[Any, Any, str]:
        initial_refresh = self._initial_refresh(capacity_deadline, trace_id)
        admission_refresh: Callable[[AccountProfile], dict[str, Any] | None] | None = None
        if any(
            self._accepts_keyword(getattr(resource.adapter, "read_profile_metadata", None), "deadline")
            for resource in self.resources.values()
            if callable(getattr(resource.adapter, "read_profile_metadata", None))
        ):
            admission_refresh = self._admission_refresh(capacity_deadline, trace_id)
        positive_deadline = self.CAPACITY_WAIT_SECONDS > 0
        for _ in range(self._selection_attempt_limit()):
            version = self.pool.change_version
            selection = self.pool.select(
                self.route.upstream_model,
                trace_id,
                refresh=initial_refresh,
                refresh_deadline=capacity_deadline,
                refresh_slice_seconds=self.METADATA_SLICE_SECONDS,
                exclude_profile_id=exclude_profile_id,
            )
            while selection is None:
                status = self.pool.exhaustion_status(
                    self.route.upstream_model, exclude_profile_id=exclude_profile_id,
                )
                remaining = capacity_deadline - time.monotonic()
                if remaining <= 0 or (
                    status.reason != "accounts_busy" and not status.refreshing and not status.available
                ):
                    raise CodexAccountUnavailable(status)
                # Wait only before a turn is accepted. Never replay a started
                # generation or occupy an account lease while waiting for one.
                self.pool.wait_for_change(version, min(self.CAPACITY_POLL_SECONDS, remaining))
                if time.monotonic() >= capacity_deadline:
                    raise CodexAccountUnavailable(self.pool.exhaustion_status(
                        self.route.upstream_model, exclude_profile_id=exclude_profile_id,
                    ))
                version = self.pool.change_version
                selection = self.pool.select(
                    # Admission recovery may refresh only a profile that is
                    # idle at the pool lock boundary. The callback carries the
                    # same deadline into the provider metadata path.
                    self.route.upstream_model, trace_id,
                    refresh=admission_refresh,
                    refresh_deadline=capacity_deadline,
                    refresh_slice_seconds=self.METADATA_SLICE_SECONDS,
                    exclude_profile_id=exclude_profile_id,
                )
                if time.monotonic() >= capacity_deadline:
                    raise CodexAccountUnavailable(self.pool.exhaustion_status(
                        self.route.upstream_model, exclude_profile_id=exclude_profile_id,
                    ))
            if positive_deadline and time.monotonic() >= capacity_deadline:
                raise CodexAccountUnavailable(
                    self.pool.exhaustion_status(self.route.upstream_model)
                )
            try:
                lease = self.pool.lease(selection)
            except RuntimeError:
                if not self._lost_capacity_after_select(selection):
                    raise
                # Keep the raced profile out of this request's next selection
                # even if another concurrent turn releases its capacity.
                exclude_profile_id = selection.profile_id
                continue
            if positive_deadline and time.monotonic() >= capacity_deadline:
                lease.release()
                raise CodexAccountUnavailable(
                    self.pool.exhaustion_status(self.route.upstream_model)
                )
            resource = self.resources.get(selection.profile_id)
            if resource is None:
                lease.release()
                self.pool.record_failure(selection.profile_id, AccountFailure.UNAVAILABLE)
                exclude_profile_id = selection.profile_id
                continue
            body = dict(request)
            body["_citadel_trace_id"] = trace_id
            body["_citadel_account_hash"] = selection.profile.account_hash
            body["model"] = self.route.upstream_model
            try:
                response = resource.adapter.chat_completions(body, stream=stream)
            except CodexProviderError as error:
                self._record_auth_failure(selection.profile_id, error)
                lease.release(error)
                if not error.accepted and not error.output_seen:
                    code = getattr(error, "code", "")
                    if code in {"rate_limited", "usage_limit"}:
                        self.pool.record_failure(selection.profile_id, self._account_failure(error))
                        exclude_profile_id = selection.profile_id
                        continue
                    if code == "protocol_error":
                        # Confirmed pre-acceptance startup failure (initialize,
                        # thread/start, or a zero-byte turn/start write). The
                        # transport already closed its child and cached the
                        # failure, so this profile cannot serve this request.
                        # Mark it unavailable for bounded metadata-refresh
                        # recovery and fail over to another healthy account
                        # inside the same capacity window. Ambiguous or
                        # accepted turns (accepted=True, or any output seen)
                        # never reach this branch and are never replayed.
                        self.pool.record_failure(selection.profile_id, AccountFailure.UNAVAILABLE)
                        exclude_profile_id = selection.profile_id
                        continue
                raise
            except Exception as error:
                lease.release(error)
                raise
            return response, lease, selection.profile_id
        status = self.pool.exhaustion_status(self.route.upstream_model)
        raise CodexAccountUnavailable(status)

    def _record_auth_failure(self, profile_id: str, error: CodexProviderError) -> None:
        if isinstance(error, AuthenticationProviderFailure):
            self.pool.record_failure(profile_id, AccountFailure.REVOKED)

    def _retry_stream(
        self,
        request: Mapping[str, Any],
        trace_id: str,
        error: CodexProviderError,
        failed_profile_id: str | None,
        *,
        capacity_deadline: float,
    ) -> tuple[Any, Any, str]:
        if failed_profile_id is None:
            raise CodexRuntimeError("stream failover account unavailable")
        self.pool.record_failure(failed_profile_id, self._account_failure(error))
        return self._open_stream(request, trace_id, capacity_deadline=capacity_deadline, exclude_profile_id=failed_profile_id)

    def chat_completions(self, request: Mapping[str, Any], *, stream: bool = False) -> Any:
        trace_id = str(request.get("_citadel_trace_id") or uuid.uuid4())
        capacity_deadline = time.monotonic() + self.CAPACITY_WAIT_SECONDS
        if stream:
            response, lease, profile_id = self._open_stream(request, trace_id, capacity_deadline=capacity_deadline)
            return _LeasedStream(
                response,
                lease,
                profile_id=profile_id,
                failure_recorder=self._record_auth_failure,
                retry_factory=lambda error, failed_profile_id: self._retry_stream(
                    request, trace_id, error, failed_profile_id, capacity_deadline=capacity_deadline
                ),
            )
        while True:
            response, lease, profile_id = self._open_stream(request, trace_id, capacity_deadline=capacity_deadline, stream=False)
            try:
                lease.release()
            except Exception:
                lease.release()
                raise
            self.pool.record_failure(profile_id, AccountFailure.SUCCESS)
            return response


class CodexRuntime:
    """An opt-in aggregate of Codex profile and account-pool resources.

    Construction is inert when the provider is disabled.  Enabled profiles
    use only stdio transport, receive the configured auth home unchanged, and
    are owned by this aggregate until :meth:`close` is called.
    """

    def __init__(
        self,
        provider_config: CodexProviderConfig | None,
        *,
        profiles: Mapping[str, CodexProfileResources] = (),
        pools: Mapping[str, Any] = (),
        route_adapters: Mapping[str, Any] = (),
        enabled: bool = False,
    ) -> None:
        self.provider_config = provider_config
        self.enabled = bool(enabled)
        self._profiles = dict(profiles)
        self._pools = dict(pools)
        self._route_adapters = dict(route_adapters)
        self._closed = False
        self._drained = False
        self._lock = __import__("threading").RLock()

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        transport_factory: Callable[..., Any] = CodexSubprocessTransport,
        adapter_factory: Callable[..., Any] = CodexProviderAdapter,
        pool_factory: Callable[..., Any] = AccountPool,
    ) -> "CodexRuntime":
        provider = _provider_from_config(config)
        if provider is None or not provider.enabled:
            return cls(provider, enabled=False)
        _validate_provider(provider)
        # Use the configured upstream budget for Codex too; do not silently
        # fall back to the transport's 300s default on long-reasoning routes.
        turn_timeout = CodexSubprocessTransport._bounded_turn_timeout(
            getattr(config, "upstream_timeout_seconds", 300.0)
        )

        built_profiles: dict[str, CodexProfileResources] = {}
        built_pools: dict[str, Any] = {}
        built_routes: dict[str, Any] = {}
        try:
            enabled_profiles = tuple(
                (profile_id, profile)
                for profile_id, profile in provider.profiles.items()
                if bool(getattr(profile, "enabled", False))
            )
            for profile_id, profile in enabled_profiles:
                transport_config = getattr(profile, "transport", None)
                argv = tuple(getattr(transport_config, "argv", ()) or ())
                if not argv:
                    raise ValueError(f"Codex profile {profile_id!r} stdio argv is required")
                transport = transport_factory(
                    argv,
                    cwd=getattr(transport_config, "cwd", None),
                    enabled=True,
                    turn_timeout=turn_timeout,
                    auth_home=getattr(profile, "auth_home", None),
                    # The validated command is the complete allowlist.  The
                    # runtime adds no executable or argument surface.
                    allowed_executables=(argv[0],),
                    allowed_argv=(argv,),
                )
                supervisor = CodexProfileSupervisor(profile)
                # Record the transport before constructing later layers so
                # an adapter factory failure still cleans up our ownership.
                built_profiles[profile_id] = CodexProfileResources(
                    profile=profile,
                    transport=transport,
                    adapter=None,
                    supervisor=supervisor,
                    turn_timeout_seconds=turn_timeout,
                )
                # The transport already owns this app-server process.  The
                # supervisor is metadata/lifecycle state for operators and is
                # deliberately not injected into the adapter: doing so would
                # invoke a second launcher/protocol boundary for the same
                # profile (and its default callbacks are intentionally inert).
                adapter = adapter_factory(
                    transport,
                    auth_home=getattr(profile, "auth_home", None),
                    containment_verified=bool(
                        getattr(profile, "containment_verified", False)
                    ),
                )
                built_profiles[profile_id] = CodexProfileResources(
                    profile=profile,
                    transport=transport,
                    adapter=adapter,
                    supervisor=supervisor,
                    turn_timeout_seconds=turn_timeout,
                )

            for pool_id, pool_config in provider.account_pools.items():
                if not bool(getattr(pool_config, "enabled", False)):
                    continue
                account_profiles = []
                for profile_id in tuple(getattr(pool_config, "profiles", ())):
                    profile = provider.profiles.get(profile_id)
                    if profile is None:
                        raise ValueError(
                            f"Codex account pool {pool_id!r} references unknown profile {profile_id!r}"
                        )
                    account_profile = _account_profile(profile)
                    # A pool must never reserve a profile whose runtime
                    # adapter is absent.  The profile may be referenced by
                    # configuration even when it was disabled before
                    # resource construction, or an injected factory may
                    # decline to provide an adapter.  Keep the entry for
                    # diagnostics, but make it ineligible for selection.
                    resource = built_profiles.get(profile_id)
                    if resource is None or getattr(resource, "adapter", None) is None:
                        account_profile.enabled = False
                    account_profiles.append(account_profile)
                built_pools[pool_id] = pool_factory(
                    pool_id,
                    getattr(pool_config, "authorization_group"),
                    tuple(account_profiles),
                    affinity_ttl_seconds=getattr(pool_config, "affinity_ttl_seconds"),
                )
            for route_id, route in provider.models.items():
                pool = built_pools.get(route.account_pool)
                if pool is None:
                    raise ValueError(f"Codex model {route_id!r} requires an enabled account pool")
                built_routes[route_id] = PooledCodexAdapter(route, pool, built_profiles)
        except Exception:
            _close_resources(built_profiles, built_pools)
            raise

        return cls(
            provider,
            profiles=built_profiles,
            pools=built_pools,
            route_adapters=built_routes,
            enabled=True,
        )

    @property
    def profiles(self) -> Mapping[str, CodexProfileResources]:
        return MappingProxyType(self._profiles)

    @property
    def resources(self) -> Mapping[str, CodexProfileResources]:
        return self.profiles

    @property
    def profile_resources(self) -> Mapping[str, CodexProfileResources]:
        return self.profiles

    @property
    def profile_ids(self) -> tuple[str, ...]:
        return tuple(self._profiles)

    @property
    def transports(self) -> Mapping[str, Any]:
        return MappingProxyType(
            {profile_id: resource.transport for profile_id, resource in self._profiles.items()}
        )

    @property
    def adapters(self) -> Mapping[str, Any]:
        return MappingProxyType(
            {profile_id: resource.adapter for profile_id, resource in self._profiles.items()}
        )

    @property
    def route_adapters(self) -> Mapping[str, Any]:
        return MappingProxyType(self._route_adapters)

    @property
    def route_authorization_groups(self) -> Mapping[str, str]:
        groups = {}
        if self.provider_config is not None:
            for route_id, route in self.provider_config.models.items():
                pool = self.provider_config.account_pools.get(route.account_pool)
                if pool is not None and route_id in self._route_adapters:
                    groups[route_id] = pool.authorization_group
        return MappingProxyType(groups)

    def _catalog_route_eligibility(self, route: Any) -> tuple[bool, str | None]:
        """Return whether a configured route has a safe backing profile."""
        provider = self.provider_config
        if provider is None:
            return False, "codex_provider_unavailable"
        pool = provider.account_pools.get(route.account_pool)
        if pool is None:
            return False, "codex_account_pool_unavailable"
        if not bool(getattr(pool, "enabled", False)):
            return False, "codex_account_pool_disabled"
        for profile_id in tuple(getattr(pool, "profiles", ())):
            profile = provider.profiles.get(profile_id)
            resource = self._profiles.get(profile_id)
            if profile is None or resource is None:
                continue
            if (
                bool(getattr(profile, "enabled", False))
                and bool(getattr(profile, "containment_verified", False))
                and getattr(profile, "authorization_group", None)
                == getattr(pool, "authorization_group", None)
                and getattr(resource, "adapter", None) is not None
            ):
                return True, None
        return False, "codex_no_eligible_profile"

    @property
    def catalog_records(self) -> tuple[dict[str, Any], ...]:
        if self.provider_config is None:
            return ()
        records = []
        for route_id, route in self.provider_config.models.items():
            eligible, error = self._catalog_route_eligibility(route)
            routeable = eligible and route_id in self._route_adapters
            records.append({
                "id": route_id,
                "provider": "openai-codex",
                "endpoint": "",
                "route_model": route.upstream_model,
                "configured": True,
                "routeable": routeable,
                "healthy": routeable,
                "loaded": routeable,
                "state": "ready" if routeable else "unavailable",
                "benchmark_eligible": False,
                "expose_to_openclaw": False,
                "error": error or (None if routeable else "codex_route_adapter_unavailable"),
                "context_window": None,
                "max_output_tokens": None,
                "context_source": None,
                "max_output_source": None,
                "checked_at": time.time(),
                "failure_domain": route.failure_domain,
            })
        return tuple(records)

    @property
    def supervisors(self) -> Mapping[str, CodexProfileSupervisor]:
        return MappingProxyType(
            {profile_id: resource.supervisor for profile_id, resource in self._profiles.items()}
        )

    @property
    def pools(self) -> Mapping[str, Any]:
        return MappingProxyType(self._pools)

    @property
    def closed(self) -> bool:
        return self._closed

    def drain_notifications(self) -> dict[str, tuple[Any, ...]]:
        """Drain each owned profile's pending notifications at most once."""
        with self._lock:
            if self._drained:
                return {}
            self._drained = True
            resources = tuple(self._profiles.items())

        drained: dict[str, tuple[Any, ...]] = {}
        for profile_id, resource in resources:
            drainer = getattr(resource.transport, "drain_notifications", None)
            if not callable(drainer):
                drainer = getattr(resource.adapter, "drain_notifications", None)
            if not callable(drainer):
                continue
            try:
                value = drainer()
                if value is None:
                    continue
                if isinstance(value, Mapping):
                    drained[profile_id] = (value,)
                else:
                    drained[profile_id] = tuple(value)
            except Exception:
                # Shutdown must not be made less safe by a broken observer.
                continue
        return drained

    drain = drain_notifications

    def close(self) -> dict[str, tuple[Any, ...]]:
        """Drain and close all resources exactly once."""
        with self._lock:
            if self._closed:
                return {}
            self._closed = True

        drained = self.drain_notifications()
        _close_resources(self._profiles, self._pools)
        return drained

    def __enter__(self) -> "CodexRuntime":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def create_codex_runtime(
    config: Any,
    *,
    transport_factory: Callable[..., Any] = CodexSubprocessTransport,
    adapter_factory: Callable[..., Any] = CodexProviderAdapter,
    pool_factory: Callable[..., Any] = AccountPool,
) -> CodexRuntime:
    """Compose an opt-in Codex runtime from validated config."""
    return CodexRuntime.from_config(
        config,
        transport_factory=transport_factory,
        adapter_factory=adapter_factory,
        pool_factory=pool_factory,
    )


build_codex_runtime = create_codex_runtime


def _provider_from_config(config: Any) -> CodexProviderConfig | None:
    if config is None:
        return None
    if isinstance(config, CodexProviderConfig):
        return config
    provider = getattr(config, "openai_codex", None)
    if provider is None:
        provider = getattr(config, "codex_provider", None)
    if provider is None:
        return None
    if not isinstance(provider, CodexProviderConfig):
        raise TypeError("config.openai_codex must be a CodexProviderConfig")
    return provider


def _validate_provider(provider: CodexProviderConfig) -> None:
    if provider.kind != "codex_app_server":
        raise ValueError("openai-codex provider kind must be 'codex_app_server'")
    for profile_id, profile in provider.profiles.items():
        if not bool(getattr(profile, "enabled", False)):
            continue
        transport = getattr(profile, "transport", None)
        kind = getattr(transport, "kind", None)
        if kind != "stdio":
            raise UnsupportedCodexTransport(
                f"Codex profile {profile_id!r} transport kind {kind!r} is unsupported"
            )
    for pool_id, pool in provider.account_pools.items():
        for profile_id in tuple(getattr(pool, "profiles", ())):
            if profile_id not in provider.profiles:
                raise ValueError(
                    f"Codex account pool {pool_id!r} references unknown profile {profile_id!r}"
                )


def _account_profile(profile: Any) -> AccountProfile:
    return AccountProfile(
        profile_id=getattr(profile, "id"),
        authorization_group=getattr(profile, "authorization_group"),
        priority=getattr(profile, "priority"),
        max_concurrent_turns=getattr(profile, "max_concurrent_turns"),
        # ``AccountPool`` only knows about AccountProfile, not the source
        # CodexProfile.  Carry the containment attestation into the pool's
        # existing enabled gate so an untrusted profile cannot be selected.
        enabled=bool(
            getattr(profile, "enabled", False)
            and getattr(profile, "containment_verified", False)
        ),
    )


def _close_resources(
    profiles: Mapping[str, CodexProfileResources],
    pools: Mapping[str, Any],
) -> None:
    # Pools have no lifecycle today, but close an injected one if it exposes
    # the conventional hook.  Reverse construction order keeps dependencies
    # available while higher-level resources stop.
    for resource in reversed(tuple(profiles.values())):
        for target in (resource.adapter, resource.supervisor, resource.transport):
            closer = getattr(target, "close", None)
            if not callable(closer):
                closer = getattr(target, "stop", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    continue
    for pool in reversed(tuple(pools.values())):
        closer = getattr(pool, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                continue


# A few descriptive aliases keep the composition seam easy to discover for
# callers without adding another implementation.
CodexRuntimeResources = CodexProfileResources
