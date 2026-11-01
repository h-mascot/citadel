from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
import json
import os
import re
from types import MappingProxyType
from typing import Any
from urllib.parse import urlparse


_FAILURE_DOMAIN_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")


@dataclass(frozen=True)
class EndpointConfig:
    name: str
    base_url: str
    kind: str = "openai"
    enabled: bool = True
    static_models: list[str] = field(default_factory=list)
    allowed_models: list[str] = field(default_factory=list)
    static_only: bool = False
    requires_auth: bool = True
    api_key_env: str | None = None
    api_key_command: str | None = None
    api_key_json_key: str | None = None
    auth_cache_ttl_seconds: float = 300.0
    auth_header: bool = False
    auth_header_name: str = "Authorization"
    auth_header_prefix: str = "Bearer "
    headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    forced_params: dict[str, Any] = field(default_factory=dict)
    compat: dict[str, Any] = field(default_factory=dict)
    failure_domain: str | None = None
    # Explicit request-shape contract used by active HTTP failover. A
    # candidate is never inferred to be lossless from its endpoint kind.
    capability_profile: str | None = None
    # Operator attestation: a loopback proxy alone does not establish locality.
    local_inference: bool = False
    # Name of a top-level `credential_pools` entry. When set, the proxy
    # rotates the auth header across the pool's accounts on account-scoped
    # upstream failures (see lmo/credential_pool.py). Mutually exclusive with
    # api_key_env / api_key_command.
    credential_pool: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.local_inference, bool):
            raise ValueError("local_inference must be a boolean")
        if self.credential_pool is not None:
            if not isinstance(self.credential_pool, str) or not self.credential_pool:
                raise ValueError("credential_pool must be a non-empty string")
            if self.api_key_env or self.api_key_command:
                raise ValueError(
                    f"endpoint {self.name!r}: credential_pool is mutually exclusive with api_key_env/api_key_command"
                )
            if not self.auth_header:
                raise ValueError(f"endpoint {self.name!r}: credential_pool requires auth_header: true")
        if self.failure_domain is not None and (
            not isinstance(self.failure_domain, str)
            or _FAILURE_DOMAIN_PATTERN.fullmatch(self.failure_domain) is None
        ):
            raise ValueError(
                "failure_domain must match [a-z0-9][a-z0-9._-]{0,63}"
            )


@dataclass(frozen=True)
class Compat:
    """Typed view over an endpoint's `compat` dict.

    The dict is the source of truth on disk; this class is a small
    facade so that a typo in the key name becomes a static error
    (instead of silently defaulting to the value the key was supposed
    to refer to).

    Fable 5 R2 (2026-06-12): the previous code used
    `compat.get("supportsTemperature") or compat.get("supports_temperature")`
    in four call sites. The dual-key lookup made it easy to ship a
    reference to the wrong field name — for example, line 752 of
    server.py dropped `temperature` whenever `supports_developer_role`
    was `false`, regardless of the actual `supports_temperature` value.
    """

    supports_temperature: bool = True
    supports_developer_role: bool = True
    requires_string_content: bool = False
    strict_message_keys: bool = False
    drop_params: tuple[str, ...] = ()
    # Responses-API upstreams that reject `role: system` items in `input`
    # (xAI's Grok CLI proxy does) and expect the text in top-level
    # `instructions` instead.
    system_as_instructions: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "Compat":
        raw = raw or {}

        def _get(*keys: str, default: bool) -> bool:
            for key in keys:
                if key in raw:
                    return bool(raw[key])
            return default

        def _string_tuple(*keys: str) -> tuple[str, ...]:
            for key in keys:
                if key not in raw:
                    continue
                value = raw[key]
                if isinstance(value, str):
                    return (value,) if value else ()
                if isinstance(value, list):
                    return tuple(str(item) for item in value if str(item))
            return ()

        return cls(
            supports_temperature=_get(
                "supportsTemperature", "supports_temperature", default=True
            ),
            supports_developer_role=_get(
                "supportsDeveloperRole", "supports_developer_role", default=True
            ),
            requires_string_content=_get(
                "requiresStringContent", "requires_string_content", default=False
            ),
            strict_message_keys=_get(
                "strictMessageKeys", "strict_message_keys", default=False
            ),
            drop_params=_string_tuple("dropParams", "drop_params", "unsupportedParams", "unsupported_params"),
            system_as_instructions=_get(
                "systemAsInstructions", "system_as_instructions", default=False
            ),
        )



@dataclass(frozen=True)
class Policy:
    idle_ttl_seconds: int = 1200
    keep_resident: bool = False
    max_concurrent_requests: int = 1
    max_resident_models: int = 1
    benchmark_eligible: bool = False
    expose_to_openclaw: bool = False
    load_command: list[str] = field(default_factory=list)
    unload_command: list[str] = field(default_factory=list)
    unload_scope: str = "model"
    warmup_prompt: str = "Return OK"
    warmup_params: dict[str, Any] = field(default_factory=dict)
    ollama_keep_alive: str = "20m"
    load_timeout_seconds: int = 120
    health_timeout_seconds: int = 30
    warmup_timeout_seconds: int = 120
    unload_timeout_seconds: int = 120
    unload_retry_initial_seconds: float = 60.0
    unload_retry_max_seconds: float = 3600.0
    min_free_ram_gb: float = 0.0
    max_swap_used_gb: float = 0.0
    max_compressor_gb: float = 0.0
    context_window: int | None = None
    max_output_tokens: int | None = None
    default_max_tokens: int | None = None
    min_reasoning_max_tokens: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class CodexTransport:
    kind: str
    argv: tuple[str, ...] = ()
    cwd: Path | None = None
    socket_path: Path | None = None


@dataclass(frozen=True)
class CodexProfile:
    id: str
    authorization_group: str
    auth_home: Path
    transport: CodexTransport
    enabled: bool = False
    priority: int = 100
    max_concurrent_turns: int = 1
    # Explicit operator attestation that this profile's official launcher
    # binding and isolation have been verified.  It is deliberately false by
    # default so enabling a profile alone can never permit a turn.
    containment_verified: bool = False


@dataclass(frozen=True)
class CodexAccountPool:
    id: str
    authorization_group: str
    profiles: tuple[str, ...]
    enabled: bool = False
    affinity_ttl_seconds: int = 86_400
    rebind_on_preoutput_quota: bool = True


@dataclass(frozen=True)
class CodexModelRoute:
    id: str
    provider: str
    upstream_model: str
    account_pool: str
    failure_domain: str


@dataclass(frozen=True)
class CodexProviderConfig:
    kind: str
    profiles: Mapping[str, CodexProfile] = field(
        default_factory=lambda: MappingProxyType({})
    )
    account_pools: Mapping[str, CodexAccountPool] = field(
        default_factory=lambda: MappingProxyType({})
    )
    models: Mapping[str, CodexModelRoute] = field(
        default_factory=lambda: MappingProxyType({})
    )
    enabled: bool = False

    @property
    def pools(self) -> Mapping[str, CodexAccountPool]:
        return self.account_pools


# Explicit aliases keep the value-object names discoverable without introducing
# a generic provider object model.
CodexTransportConfig = CodexTransport
CodexProfileConfig = CodexProfile
CodexAccountPoolConfig = CodexAccountPool
OpenAICodexConfig = CodexProviderConfig


@dataclass(frozen=True)
class FailoverBackoff:
    initial_ms: int = 100
    max_ms: int = 500
    multiplier: float = 2.0
    jitter_fraction: float = 0.20


@dataclass(frozen=True)
class FailoverCandidate:
    target: str
    apis: tuple[str, ...] = ()


@dataclass(frozen=True)
class FailoverPolicy:
    mode: str
    candidates: tuple[FailoverCandidate, ...] = ()
    max_attempts: int = 3
    overall_deadline_ms: int = 60_000
    backoff: FailoverBackoff = field(default_factory=FailoverBackoff)
    ambiguous_replay: str = "never"
    local_only: bool = False


@dataclass(frozen=True)
class ModelAlias:
    id: str
    target: str
    description: str = ""
    expose: bool = True
    fail_closed: bool = True
    # Fable 5 hardening (2026-06-17): per-alias concurrency override. When
    # set, the proxy uses this value instead of the policy's
    # `max_concurrent_requests`. Useful for keeping `azure-openai-responses`
    # at the Azure-mandated N=2 while raising `citadel/fast` to N=8 on a
    # smaller model that has more headroom.
    max_concurrent_requests: int | None = None
    failover: FailoverPolicy | None = None
    live_endpoints: list[str] = field(default_factory=list)
    # Per-alias overrides for the fleet-wide live-discovery knobs; None means
    # inherit the LMOConfig defaults above.
    live_discovery_timeout_seconds: float | None = None
    live_discovery_cache_seconds: float | None = None
    live_discovery_stale_seconds: float | None = None
    # Operator-staged spelling: extra probe attempts per discovery round when
    # no fresh route exists to fall back on.
    discovery_retries: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.live_endpoints, list) or any(
            not isinstance(name, str) or not name for name in self.live_endpoints
        ):
            raise ValueError("live_endpoints must be a list of endpoint names")
        if len(self.live_endpoints) != len(set(self.live_endpoints)) or len(self.live_endpoints) > 8:
            raise ValueError("live_endpoints must contain at most eight unique names")
        if self.live_endpoints and (not self.fail_closed or self.failover is not None):
            raise ValueError("live aliases require fail_closed and no failover")
        if self.discovery_retries < 0 or self.discovery_retries > 3:
            raise ValueError("discovery_retries must be between 0 and 3")


@dataclass(frozen=True)
class CanaryConfig:
    id: str
    model: str
    prompt: str = "Reply exactly: CITADEL_OK"
    expect_contains: str = "CITADEL_OK"
    max_tokens: int = 64
    timeout_seconds: float = 60.0


@dataclass(frozen=True)
class LMOConfig:
    state_path: Path
    receipt_dir: Path
    endpoints: list[EndpointConfig]
    policies: dict[str, Policy]
    ram_gate: dict[str, float]
    model_roots: list[Path]
    idle_reaper_interval_seconds: float = 30.0
    max_body_bytes: int = 1_000_000
    admin_api_key_env: str | None = None
    proxy_api_key_env: str | None = None
    model_aliases: dict[str, ModelAlias] = field(default_factory=dict)
    trace_enabled: bool = True
    trace_payload_hashes: bool = True
    trace_retention_limit: int = 10_000
    canaries: list[CanaryConfig] = field(default_factory=list)
    canary_interval_seconds: float = 0.0
    openclaw_config_path: Path | None = None
    fleet_sync: dict[str, Any] = field(default_factory=dict)
    # Live-alias discovery tuning (2026-10-27): lanes reached over SSH port
    # forwards can take >2s for /models + /health under load, which the old
    # hard-coded 2s deadline classified as "lane unavailable" -> 404
    # model_not_routeable. These knobs widen that deadline and allow a short
    # shared discovery window so concurrent requests join one probe round.
    live_discovery_timeout_seconds: float = 2.0
    live_discovery_cache_seconds: float = 0.0
    # Stale-while-revalidate window for live aliases: when a discovery round
    # fails or times out, a previously discovered route younger than this many
    # seconds is served instead of failing the route closed. 0 disables it
    # (library default: fail closed immediately).
    live_discovery_stale_seconds: float = 0.0
    # Fable 5 hardening (2026-06-17): fleet-wide concurrency floor and
    # 429-storm drain thresholds. When a model has emitted >= 429_storm_threshold
    # 429s in 429_storm_window_seconds, the proxy synthesises a 503 with
    # `error.type=model_throttled` and `Retry-After: 5` for 5s, giving
    # the upstream a chance to drain.
    concurrency_floor: int = 1
    storm_429_threshold: int = 3
    storm_429_window_seconds: float = 5.0
    storm_cooldown_seconds: float = 5.0
    upstream_timeout_seconds: float = 300.0
    fairness: dict[str, Any] = field(default_factory=dict)
    openai_codex: CodexProviderConfig | None = None
    # Active HTTP failover and Codex route authorization are separate
    # operator decisions. Both remain fail-closed unless an explicit,
    # strictly typed production configuration opts in.
    observability_wave1_enabled: bool = False
    http_failover_active_enabled: bool = False
    codex_authorization_groups: tuple[str, ...] = ()
    # Provider-agnostic HTTP credential pools (lmo/credential_pool.py).
    credential_pools: dict[str, Any] = field(default_factory=dict)
    # Restricted credentials for POST /v1/decisions only (lmo/decision_api.py).
    decision_clients: tuple[Any, ...] = ()

    @property
    def codex(self) -> CodexProviderConfig | None:
        return self.openai_codex

    @property
    def codex_provider(self) -> CodexProviderConfig | None:
        return self.openai_codex



_SSH_OPTIONS_WITH_ARGUMENTS = frozenset({
    "-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J",
    "-L", "-l", "-m", "-O", "-P", "-p", "-Q", "-R", "-S", "-W", "-w",
})


def _ssh_command_hostname(command: list[str]) -> str | None:
    # Return an SSH command's hostname while skipping option arguments.
    if not command or Path(str(command[0])).name != "ssh":
        return None

    index = 1
    while index < len(command):
        token = str(command[index])
        if token == "--":
            index += 1
            break
        if token == "-o":
            if index + 1 >= len(command):
                raise ValueError("SSH command option '-o' is missing its argument")
            index += 2
            continue
        if token.startswith("-o") and len(token) > 2:
            index += 1
            continue
        if token in _SSH_OPTIONS_WITH_ARGUMENTS:
            if index + 1 >= len(command):
                raise ValueError(f"SSH command option {token!r} is missing its argument")
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break

    if index >= len(command):
        raise ValueError("SSH command has no hostname")
    return str(command[index])


def _validate_lifecycle_command(policy_name: str, command_name: str, command: list[str]) -> None:
    hostname = _ssh_command_hostname(command)
    if hostname and "=" in hostname:
        raise ValueError(
            f"{policy_name}.{command_name} parses {hostname!r} as the SSH hostname; "
            "option assignments must be preceded by '-o'"
        )

def _expand_path(value: str | None, default: str) -> Path:
    return Path(value or default).expanduser()


def _optional_path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def _reject_unknown_keys(value: dict[str, Any], allowed: set[str], name: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ValueError(f"{name} contains unknown key(s): {names}")


_CODEX_PROVIDER_NAME = "openai-codex"
_CODEX_PROVIDER_KIND = "codex_app_server"
_CODEX_TRANSPORT_TYPES = frozenset({"stdio", "unix"})
_CODEX_SHELL_EXECUTABLES = frozenset({"bash", "csh", "dash", "env", "fish", "ksh", "sh", "tcsh", "zsh"})
_CODEX_CREDENTIAL_ARG_PATTERN = re.compile(
    r"(?i)(?:^[a-z][a-z0-9+.-]*://[^/?#\s]*@|\bbearer(?:[\s:=]|$)|"
    r"(?:^|[-_:=\s])(?:access[-_]?token|api[-_]?key|cookie|password|"
    r"refresh[-_]?token|secret|token)(?:$|[-_:=\s]))"
)
_CODEX_CREDENTIAL_FLAG_PATTERN = re.compile(
    r"(?i)^--?(?:access[-_]?token|api[-_]?key|auth|cookie|password|"
    r"refresh[-_]?token|token)(?:=|$)"
)


def _codex_source_boundary() -> Path:
    source_path = Path(__file__).resolve()
    for candidate in (source_path.parent, *source_path.parents):
        if (candidate / ".git").exists():
            return candidate
    return source_path.parent.parent


def _codex_absolute_path(value: Any, field: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be an absolute path")
    configured = Path(value)
    if not configured.is_absolute():
        raise ValueError(f"{field} must be an absolute path")
    # Normalize lexical `..` segments without expanding `~` or touching the
    # configured path on disk.
    return Path(os.path.abspath(value))


def _codex_is_within(path: Path, boundary: Path) -> bool:
    try:
        path.relative_to(boundary)
    except ValueError:
        return False
    return True


def _codex_path_outside_boundary(value: Any, field: str, boundary: Path) -> Path:
    path = _codex_absolute_path(value, field)
    # Check both the lexical path and the canonical path.  The former rejects
    # ordinary paths inside the worktree; the latter closes the inverse
    # symlink bypass (an outside-looking link that resolves into it).  Use
    # non-strict realpath semantics so an allowed external directory may still
    # contain a not-yet-created child (common for an auth home or runtime cwd).
    try:
        resolved_path = Path(os.path.realpath(os.fspath(path)))
        resolved_boundary = Path(os.path.realpath(os.fspath(boundary)))
    except (OSError, RuntimeError):
        raise ValueError(f"{field} must be a valid absolute path") from None
    if _codex_is_within(path, boundary) or _codex_is_within(resolved_path, resolved_boundary):
        raise ValueError(f"{field} must be outside the repository/worktree")
    # Preserve the configured spelling for compatibility (for example,
    # macOS may expose /tmp through /private/tmp); runtime launch validation
    # canonicalizes it again immediately before use.
    return path


def _codex_required_group(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty authorization group")
    return value


def _codex_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _codex_str_list(value: Any, field: str, *, nonempty: bool) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of strings")
    if nonempty and not value:
        raise ValueError(f"{field} must be non-empty")
    if not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{field} must contain non-empty strings")
    return value


def _codex_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def _authorization_groups(value: Any, field: str) -> tuple[str, ...]:
    """Parse the groups granted to the authenticated Citadel proxy caller.

    This is intentionally a list (rather than a comma-separated string) so a
    typo cannot silently broaden authorization. Empty is the safe default.
    """
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of non-empty strings")
    if not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"{field} must contain non-empty strings")
    groups = tuple(item.strip() for item in value)
    if len(set(groups)) != len(groups):
        raise ValueError(f"{field} must not contain duplicates")
    return groups


def _codex_reject_inline_credentials(argv: list[str], field: str) -> None:
    for index, value in enumerate(argv):
        if _CODEX_CREDENTIAL_ARG_PATTERN.search(value) or _CODEX_CREDENTIAL_FLAG_PATTERN.fullmatch(value):
            raise ValueError(f"{field}[{index}] must not contain inline credentials")


def _codex_mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field} must be a mapping")
    for key in value:
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{field} keys must be non-empty strings")
    return value


def _parse_codex_transport(raw: Any, profile_id: str, boundary: Path) -> CodexTransport:
    if not isinstance(raw, dict):
        raise ValueError(f"openai-codex profile {profile_id!r} transport must be an object")
    _reject_unknown_keys(
        raw,
        {"kind", "argv", "cwd", "socket_path"},
        f"openai-codex profile {profile_id!r} transport",
    )
    transport_kind = raw.get("kind")
    if transport_kind not in _CODEX_TRANSPORT_TYPES:
        raise ValueError("openai-codex transport kind must be 'stdio' or 'unix'")

    if transport_kind == "stdio":
        argv = _codex_str_list(raw.get("argv"), "openai-codex transport argv", nonempty=True)
        executable = _codex_path_outside_boundary(
            argv[0], "openai-codex transport argv[0]", boundary
        )
        if executable.name in _CODEX_SHELL_EXECUTABLES:
            raise ValueError("openai-codex transport argv must not launch a shell")
        _codex_reject_inline_credentials(argv, "openai-codex transport argv")
        if "cwd" not in raw:
            raise ValueError("openai-codex stdio transport cwd is required")
        cwd = _codex_path_outside_boundary(raw["cwd"], "openai-codex transport cwd", boundary)
        if "socket_path" in raw:
            raise ValueError("openai-codex stdio transport cannot define socket_path")
        return CodexTransport(
            kind=transport_kind,
            argv=(str(executable), *argv[1:]),
            cwd=cwd,
        )

    if "argv" in raw or "cwd" in raw:
        raise ValueError("openai-codex unix transport only accepts socket_path")
    if "socket_path" not in raw:
        raise ValueError("openai-codex unix transport socket_path is required")
    socket_path = _codex_absolute_path(raw["socket_path"], "openai-codex transport socket_path")
    return CodexTransport(kind=transport_kind, socket_path=socket_path)


def _parse_codex_profile(profile_id: str, raw: Any, boundary: Path) -> CodexProfile:
    if not isinstance(raw, dict):
        raise ValueError("openai-codex profile must be an object")
    profile_id = _codex_id(profile_id, "openai-codex profile id")
    _reject_unknown_keys(
        raw,
        {
            "enabled",
            "containment_verified",
            "authorization_group",
            "priority",
            "max_concurrent_turns",
            "auth_home",
            "transport",
        },
        f"openai-codex profile {profile_id!r}",
    )
    enabled = _codex_bool(raw.get("enabled", False), f"openai-codex profile {profile_id!r} enabled")
    containment_verified = _codex_bool(
        raw.get("containment_verified", False),
        f"openai-codex profile {profile_id!r} containment_verified",
    )
    authorization_group = _codex_required_group(
        raw.get("authorization_group"),
        f"openai-codex profile {profile_id!r} authorization_group",
    )
    priority = _bounded_integer(
        raw.get("priority", 100),
        f"openai-codex profile {profile_id!r} priority",
        0,
        1000,
    )
    max_concurrent_turns = _bounded_integer(
        raw.get("max_concurrent_turns", 1),
        f"openai-codex profile {profile_id!r} max_concurrent_turns",
        1,
        16,
    )
    auth_home = _codex_path_outside_boundary(
        raw.get("auth_home"),
        f"openai-codex profile {profile_id!r} auth_home",
        boundary,
    )
    transport = _parse_codex_transport(raw.get("transport"), profile_id, boundary)
    return CodexProfile(
        id=profile_id,
        authorization_group=authorization_group,
        auth_home=auth_home,
        transport=transport,
        enabled=enabled,
        containment_verified=containment_verified,
        priority=priority,
        max_concurrent_turns=max_concurrent_turns,
    )


def _parse_codex_pool(pool_id: str, raw: Any) -> CodexAccountPool:
    if not isinstance(raw, dict):
        raise ValueError("openai-codex account pool must be an object")
    pool_id = _codex_id(pool_id, "openai-codex account pool id")
    _reject_unknown_keys(
        raw,
        {
            "enabled",
            "authorization_group",
            "profiles",
            "affinity_ttl_seconds",
            "rebind_on_preoutput_quota",
        },
        f"openai-codex account pool {pool_id!r}",
    )
    enabled = _codex_bool(raw.get("enabled", False), f"openai-codex account pool {pool_id!r} enabled")
    authorization_group = _codex_required_group(
        raw.get("authorization_group"),
        f"openai-codex account pool {pool_id!r} authorization_group",
    )
    profiles = _codex_str_list(
        raw.get("profiles"),
        f"openai-codex account pool {pool_id!r} profiles",
        nonempty=True,
    )
    if len(set(profiles)) != len(profiles):
        raise ValueError(f"openai-codex account pool {pool_id!r} profiles must not contain duplicates")
    affinity_ttl_seconds = _bounded_integer(
        raw.get("affinity_ttl_seconds", 86_400),
        f"openai-codex account pool {pool_id!r} affinity_ttl_seconds",
        300,
        604_800,
    )
    rebind_on_preoutput_quota = _codex_bool(
        raw.get("rebind_on_preoutput_quota", True),
        f"openai-codex account pool {pool_id!r} rebind_on_preoutput_quota",
    )
    return CodexAccountPool(
        id=pool_id,
        authorization_group=authorization_group,
        profiles=tuple(profiles),
        enabled=enabled,
        affinity_ttl_seconds=affinity_ttl_seconds,
        rebind_on_preoutput_quota=rebind_on_preoutput_quota,
    )


def _parse_codex_model(model_id: Any, raw: Any, account_pools: Mapping[str, CodexAccountPool]) -> CodexModelRoute:
    model_id = _codex_id(model_id, "openai-codex model id")
    if not model_id.startswith("openai-codex/") or model_id.count("/") != 1:
        raise ValueError("openai-codex model id must be canonical openai-codex/<model>")
    if not isinstance(raw, dict):
        raise ValueError(f"openai-codex model {model_id!r} must be an object")
    _reject_unknown_keys(raw, {"provider", "upstream_model", "account_pool", "failure_domain"}, f"openai-codex model {model_id!r}")
    provider = _codex_id(raw.get("provider"), f"openai-codex model {model_id!r} provider")
    if provider != _CODEX_PROVIDER_NAME:
        raise ValueError(f"openai-codex model {model_id!r} provider must be 'openai-codex'")
    upstream_model = _codex_id(raw.get("upstream_model"), f"openai-codex model {model_id!r} upstream_model")
    if model_id.split("/", 1)[1] != upstream_model:
        raise ValueError(f"openai-codex model {model_id!r} must match upstream_model")
    account_pool = _codex_id(raw.get("account_pool"), f"openai-codex model {model_id!r} account_pool")
    if account_pool not in account_pools:
        raise ValueError(f"openai-codex model {model_id!r} references unknown account_pool")
    failure_domain = _codex_id(raw.get("failure_domain"), f"openai-codex model {model_id!r} failure_domain")
    if _FAILURE_DOMAIN_PATTERN.fullmatch(failure_domain) is None:
        raise ValueError(f"openai-codex model {model_id!r} failure_domain is invalid")
    return CodexModelRoute(model_id, provider, upstream_model, account_pool, failure_domain)


def _parse_codex_provider(raw_providers: Any, raw_models: Any = None) -> CodexProviderConfig | None:
    if raw_providers is None:
        return None
    if not isinstance(raw_providers, dict):
        raise ValueError("providers must be an object")
    if _CODEX_PROVIDER_NAME not in raw_providers:
        return None
    raw = raw_providers[_CODEX_PROVIDER_NAME]
    if not isinstance(raw, dict):
        raise ValueError("providers.openai-codex must be an object")
    _reject_unknown_keys(
        raw,
        {"kind", "enabled", "profiles", "account_pools"},
        "providers.openai-codex",
    )
    if raw.get("kind") != _CODEX_PROVIDER_KIND:
        raise ValueError("providers.openai-codex.kind must be 'codex_app_server'")
    enabled = _codex_bool(raw.get("enabled", False), "providers.openai-codex.enabled")
    raw_profiles = _codex_mapping(
        raw.get("profiles", {}),
        "providers.openai-codex.profiles",
    )
    raw_pools = _codex_mapping(
        raw.get("account_pools", {}),
        "providers.openai-codex.account_pools",
    )

    boundary = _codex_source_boundary()
    profiles = {
        profile_id: _parse_codex_profile(profile_id, profile, boundary)
        for profile_id, profile in raw_profiles.items()
    }
    auth_homes = [profile.auth_home for profile in profiles.values()]
    if len(set(auth_homes)) != len(auth_homes):
        raise ValueError("providers.openai-codex profiles must have unique auth_home paths")

    account_pools = {
        pool_id: _parse_codex_pool(pool_id, pool)
        for pool_id, pool in raw_pools.items()
    }
    for pool in account_pools.values():
        for profile_id in pool.profiles:
            profile = profiles.get(profile_id)
            if profile is None:
                raise ValueError(
                    f"providers.openai-codex account pool {pool.id!r} references unknown profile {profile_id!r}"
                )
            if profile.authorization_group != pool.authorization_group:
                raise ValueError(
                    f"providers.openai-codex account pool {pool.id!r} authorization_group does not match profile {profile_id!r}"
                )

    if raw_models is None:
        raw_models = {}
    if not isinstance(raw_models, dict):
        raise ValueError("models must be an object")
    codex_models = {
        model_id: _parse_codex_model(model_id, model, account_pools)
        for model_id, model in raw_models.items()
        if (isinstance(model_id, str) and model_id.startswith("openai-codex/"))
        or (isinstance(model, dict) and model.get("provider") == _CODEX_PROVIDER_NAME)
    }
    return CodexProviderConfig(
        kind=_CODEX_PROVIDER_KIND,
        profiles=MappingProxyType(profiles),
        account_pools=MappingProxyType(account_pools),
        models=MappingProxyType(codex_models),
        enabled=enabled,
    )


_FAILOVER_CANDIDATE_APIS = frozenset({"chat_completions", "responses"})
_FAILOVER_API_SUPPORT = {
    "openai-responses": frozenset(_FAILOVER_CANDIDATE_APIS),
    "azure-openai-responses": frozenset(_FAILOVER_CANDIDATE_APIS),
    "openai": frozenset({"chat_completions"}),
    "ollama": frozenset({"chat_completions"}),
    "google-generative-ai": frozenset({"chat_completions"}),
    "anthropic-messages": frozenset({"chat_completions"}),
}


def _bounded_integer(value: Any, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer between {minimum} and {maximum}")
    return value


def _bounded_number(value: Any, field: str, minimum: float, maximum: float) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be a number between {minimum} and {maximum}")
    return value


def _parse_failover_candidate(raw: Any) -> FailoverCandidate:
    if not isinstance(raw, dict):
        raise ValueError("failover candidate must be an object")
    _reject_unknown_keys(raw, {"target", "apis"}, "failover candidate")
    target = raw.get("target")
    if not isinstance(target, str) or not target:
        raise ValueError("failover candidate target must be a non-empty string")
    apis = raw.get("apis", ())
    if isinstance(apis, (str, bytes)) or not isinstance(apis, (list, tuple)):
        raise ValueError("failover candidate apis must be a list")
    if not all(isinstance(api, str) for api in apis):
        raise ValueError("failover candidate apis must contain strings")
    if not apis:
        raise ValueError("failover candidate apis must be non-empty")
    if len(set(apis)) != len(apis):
        raise ValueError("failover candidate apis must not contain duplicates")
    unknown = set(apis) - _FAILOVER_CANDIDATE_APIS
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ValueError(f"failover candidate apis contains unknown name(s): {names}")
    return FailoverCandidate(target=target, apis=tuple(apis))


def _parse_failover(raw: Any) -> FailoverPolicy:
    if not isinstance(raw, dict):
        raise ValueError("failover policy must be an object")
    _reject_unknown_keys(
        raw,
        {"mode", "candidates", "max_attempts", "overall_deadline_ms", "backoff", "ambiguous_replay", "local_only"},
        "failover policy",
    )
    mode = raw.get("mode")
    if mode not in {"observe", "active"}:
        raise ValueError("failover.mode must be 'observe' or 'active'")
    raw_candidates = raw.get("candidates", ())
    if not isinstance(raw_candidates, (list, tuple)):
        raise ValueError("failover candidates must be a list")
    candidates = tuple(_parse_failover_candidate(candidate) for candidate in raw_candidates)

    max_attempts = _bounded_integer(
        raw.get("max_attempts", 3), "failover.max_attempts", 1, 3
    )
    overall_deadline_ms = _bounded_integer(
        raw.get("overall_deadline_ms", 60_000),
        "failover.overall_deadline_ms",
        1_000,
        120_000,
    )

    raw_backoff = raw.get("backoff", {})
    if not isinstance(raw_backoff, dict):
        raise ValueError("failover backoff must be an object")
    _reject_unknown_keys(
        raw_backoff,
        {"initial_ms", "max_ms", "multiplier", "jitter_fraction"},
        "failover backoff",
    )
    initial_ms = _bounded_integer(
        raw_backoff.get("initial_ms", 100),
        "failover.backoff.initial_ms",
        50,
        1_000,
    )
    max_ms = _bounded_integer(
        raw_backoff.get("max_ms", 500),
        "failover.backoff.max_ms",
        50,
        2_000,
    )
    if max_ms < initial_ms:
        raise ValueError("failover.backoff.max_ms must be greater than or equal to initial_ms")
    multiplier = _bounded_number(
        raw_backoff.get("multiplier", 2.0),
        "failover.backoff.multiplier",
        1.0,
        3.0,
    )
    jitter_fraction = _bounded_number(
        raw_backoff.get("jitter_fraction", 0.20),
        "failover.backoff.jitter_fraction",
        0.0,
        0.5,
    )
    backoff = FailoverBackoff(
        initial_ms=initial_ms,
        max_ms=max_ms,
        multiplier=multiplier,
        jitter_fraction=jitter_fraction,
    )
    ambiguous_replay = raw.get("ambiguous_replay", "never")
    if ambiguous_replay not in ("never", "require_idempotency_key"):
        raise ValueError(
            "failover.ambiguous_replay must be 'never' or 'require_idempotency_key'"
        )
    return FailoverPolicy(
        mode=mode,
        candidates=candidates,
        max_attempts=max_attempts,
        overall_deadline_ms=overall_deadline_ms,
        backoff=backoff,
        ambiguous_replay=ambiguous_replay,
        local_only=_codex_bool(raw.get("local_only", False), "failover.local_only"),
    )


def _validate_failover_candidates(alias: ModelAlias, failover: FailoverPolicy) -> None:
    seen: set[str] = set()
    for candidate in failover.candidates:
        if candidate.target in seen:
            raise ValueError(
                f"{alias.id}.failover.candidates contains duplicate target {candidate.target!r}"
            )
        if candidate.target == alias.target:
            raise ValueError(
                f"{alias.id}.failover.candidates cannot include primary target {alias.target!r}"
            )
        seen.add(candidate.target)


def _failover_target_index(endpoints: list[EndpointConfig]) -> dict[str, EndpointConfig]:
    targets: dict[str, EndpointConfig] = {}
    for endpoint in endpoints:
        allowed_models = set(endpoint.allowed_models)
        model_ids = set(endpoint.allowed_models)
        model_ids.update(
            model_id
            for model_id in endpoint.static_models
            if not allowed_models or model_id in allowed_models
        )
        for model_id in model_ids:
            targets[f"{endpoint.name}/{model_id}"] = endpoint
    return targets


def _resolve_failover_target(
    alias_id: str,
    role: str,
    target: str,
    aliases: dict[str, ModelAlias],
    targets: dict[str, EndpointConfig],
) -> EndpointConfig:
    if target in aliases:
        raise ValueError(
            f"{alias_id}.failover.{role} candidate target {target!r} names "
            f"alias {target!r}; failover targets must be canonical direct model targets"
        )
    endpoint = targets.get(target)
    if endpoint is None:
        raise ValueError(
            f"{alias_id}.failover.{role} candidate target {target!r} is not a "
            "configured canonical target"
        )
    if endpoint.failure_domain is None:
        raise ValueError(
            f"{alias_id}.failover.{role} target {target!r} references endpoint "
            f"{endpoint.name!r} without failure_domain"
        )
    return endpoint


def _validate_failover_targets(
    aliases: dict[str, ModelAlias], endpoints: list[EndpointConfig]
) -> None:
    targets = _failover_target_index(endpoints)
    for alias in aliases.values():
        if alias.failover is None:
            continue
        if alias.failover.local_only:
            if alias.failover.mode != "active" or alias.fail_closed:
                raise ValueError(f"{alias.id}: local_only requires active protected execution and fail_closed false")
            for target in [alias.target, *(c.target for c in alias.failover.candidates)]:
                endpoint = targets.get(target)
                if not is_local_inference_endpoint(endpoint):
                    raise ValueError(f"{alias.id}: local-only target {target!r} requires an attested local OpenAI endpoint")
        _resolve_failover_target(
            alias.id, "primary", alias.target, aliases, targets
        )
        for candidate in alias.failover.candidates:
            endpoint = _resolve_failover_target(
                alias.id, "candidates", candidate.target, aliases, targets
            )
            supported_apis = _FAILOVER_API_SUPPORT.get(endpoint.kind, frozenset())
            unsupported_apis = [
                api for api in candidate.apis if api not in supported_apis
            ]
            if unsupported_apis:
                names = ", ".join(unsupported_apis)
                raise ValueError(
                    f"{alias.id}.failover.candidates candidate target "
                    f"{candidate.target!r} declares unsupported API(s) {names!r} "
                    f"for endpoint kind {endpoint.kind!r}"
                )


def is_local_inference_endpoint(endpoint: EndpointConfig | None) -> bool:
    """Require both explicit locality attestation and a literal loopback address."""
    if endpoint is None or endpoint.local_inference is not True or endpoint.kind != "openai":
        return False
    url = urlparse(endpoint.base_url)
    return url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"} and not url.username and not url.password


_DISCOVERY_KEY_MAP = {
    # Operator-facing spelling staged in runtime configs (2026-10-27): keep
    # one canonical field set internally, accept these aliases at the edge.
    "discovery_timeout_seconds": "live_discovery_timeout_seconds",
    "discovery_fallback_seconds": "live_discovery_stale_seconds",
}


def _absorb_discovery_keys(alias_values):
    for staged, canonical in _DISCOVERY_KEY_MAP.items():
        if staged not in alias_values:
            continue
        staged_value = alias_values.pop(staged)
        canonical_value = alias_values.get(canonical)
        if canonical_value is not None and float(canonical_value) != float(staged_value):
            raise ValueError(f"conflicting {staged} and {canonical} for alias")
        alias_values[canonical] = staged_value


def _parse_aliases(raw: Any) -> dict[str, ModelAlias]:
    aliases: dict[str, ModelAlias] = {}
    for alias_id, value in (raw or {}).items():
        if isinstance(value, str):
            aliases[alias_id] = ModelAlias(id=alias_id, target=value)
        elif isinstance(value, dict):
            alias_values = {k: v for k, v in value.items() if k not in {"id", "failover"}}
            failover = _parse_failover(value["failover"]) if value.get("failover") is not None else None
            _absorb_discovery_keys(alias_values)
            alias = ModelAlias(id=alias_id, failover=failover, **alias_values)
            if failover is not None:
                _validate_failover_candidates(alias, failover)
            if alias.fail_closed and failover is not None and failover.candidates:
                raise ValueError("fail_closed aliases cannot have non-empty failover candidates")
            aliases[alias_id] = alias
    return aliases


def _parse_canaries(raw: Any) -> list[CanaryConfig]:
    canaries: list[CanaryConfig] = []
    for idx, value in enumerate(raw or []):
        if isinstance(value, str):
            canaries.append(CanaryConfig(id=value, model=value))
        elif isinstance(value, dict):
            canaries.append(CanaryConfig(id=value.get("id") or value.get("model") or f"canary-{idx}", **{k: v for k, v in value.items() if k != "id"}))
    return canaries


def load_config(path: str | Path | None) -> LMOConfig:
    if path:
        data: dict[str, Any] = json.loads(Path(path).expanduser().read_text())
    else:
        data = {}
    endpoints = []
    for e in data.get("endpoints", []):
        if not e.get("enabled", True):
            continue
        # Fable 5 R6: drop unknown keys instead of TypeError-ing the whole
        # server at boot. Stale config drifts (e.g. leftover
        # `context_window` after a refactor) used to take Citadel down
        # for *all* endpoints, not just the one with the typo.
        clean = {k: v for k, v in e.items() if k in EndpointConfig.__annotations__}
        endpoints.append(EndpointConfig(**clean))
    raw_policies = data.get("policies", {}) or {}
    policies = {name: Policy(**policy) for name, policy in raw_policies.items()}
    for policy_name, policy in policies.items():
        _validate_lifecycle_command(policy_name, "load_command", policy.load_command)
        _validate_lifecycle_command(policy_name, "unload_command", policy.unload_command)
    if "default" not in policies:
        policies["default"] = Policy()
    model_aliases = {
        **_parse_aliases(data.get("aliases")),
        **_parse_aliases(data.get("model_aliases")),
    }
    _validate_failover_targets(model_aliases, endpoints)
    endpoint_index = {endpoint.name: endpoint for endpoint in endpoints}
    for alias in model_aliases.values():
        for name in alias.live_endpoints:
            endpoint = endpoint_index.get(name)
            if endpoint is None or endpoint.kind != "openai" or endpoint.static_only:
                raise ValueError(f"{alias.id}: live endpoint {name!r} must be enabled, OpenAI-compatible and discoverable")
    openai_codex = _parse_codex_provider(data.get("providers"), data.get("models"))
    http_failover_active_enabled = _codex_bool(
        data.get("http_failover_active_enabled", False),
        "http_failover_active_enabled",
    )
    codex_authorization_groups = _authorization_groups(
        data.get("codex_authorization_groups", []),
        "codex_authorization_groups",
    )
    from .credential_pool import parse_credential_pools
    from .decision_api import parse_decision_clients

    credential_pools = parse_credential_pools(data.get("credential_pools"))
    for endpoint in endpoints:
        if endpoint.credential_pool is not None and endpoint.credential_pool not in credential_pools:
            raise ValueError(
                f"endpoint {endpoint.name!r} references unknown credential_pool {endpoint.credential_pool!r}"
            )
    return LMOConfig(
        state_path=_expand_path(data.get("state_path"), "~/.citadel/state.sqlite"),
        receipt_dir=_expand_path(data.get("receipt_dir"), "~/.citadel/receipts"),
        endpoints=endpoints,
        policies=policies,
        ram_gate=data.get("ram_gate", {"min_free_gb": 5.0, "warn_free_gb": 12.0}),
        model_roots=[Path(p).expanduser() for p in data.get("model_roots", [])],
        idle_reaper_interval_seconds=float(data.get("idle_reaper_interval_seconds", 30.0)),
        max_body_bytes=int(data.get("max_body_bytes", 1_000_000)),
        admin_api_key_env=data.get("admin_api_key_env"),
        proxy_api_key_env=data.get("proxy_api_key_env"),
        model_aliases=model_aliases,
        trace_enabled=bool(data.get("trace_enabled", True)),
        trace_payload_hashes=bool(data.get("trace_payload_hashes", True)),
        trace_retention_limit=int(data.get("trace_retention_limit", 10_000)),
        canaries=_parse_canaries(data.get("canaries")),
        live_discovery_timeout_seconds=float(data.get("live_discovery_timeout_seconds", 2.0)),
        live_discovery_cache_seconds=float(data.get("live_discovery_cache_seconds", 0.0)),
        live_discovery_stale_seconds=float(data.get("live_discovery_stale_seconds", 0.0)),
        canary_interval_seconds=float(data.get("canary_interval_seconds", 0.0)),
        openclaw_config_path=_optional_path(data.get("openclaw_config_path")),
        fleet_sync=data.get("fleet_sync", {}) or {},
        concurrency_floor=int(data.get("concurrency_floor", 1)),
        storm_429_threshold=int(data.get("storm_429_threshold", 3)),
        storm_429_window_seconds=float(data.get("storm_429_window_seconds", 5.0)),
        storm_cooldown_seconds=float(data.get("storm_cooldown_seconds", 5.0)),
        upstream_timeout_seconds=float(data.get("upstream_timeout_seconds", data.get("proxy_timeout", 300.0))),
        fairness=data.get("fairness", {}) or {},
        openai_codex=openai_codex,
        observability_wave1_enabled=_codex_bool(data.get("observability_wave1_enabled", False), "observability_wave1_enabled"),
        http_failover_active_enabled=http_failover_active_enabled,
        codex_authorization_groups=codex_authorization_groups,
        credential_pools=credential_pools,
        decision_clients=parse_decision_clients(data.get("decision_clients")),
    )
