from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
from typing import Any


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


def _parse_aliases(raw: Any) -> dict[str, ModelAlias]:
    aliases: dict[str, ModelAlias] = {}
    for alias_id, value in (raw or {}).items():
        if isinstance(value, str):
            aliases[alias_id] = ModelAlias(id=alias_id, target=value)
        elif isinstance(value, dict):
            aliases[alias_id] = ModelAlias(id=alias_id, **{k: v for k, v in value.items() if k != "id"})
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
        model_aliases={**_parse_aliases(data.get("aliases")), **_parse_aliases(data.get("model_aliases"))},
        trace_enabled=bool(data.get("trace_enabled", True)),
        trace_payload_hashes=bool(data.get("trace_payload_hashes", True)),
        trace_retention_limit=int(data.get("trace_retention_limit", 10_000)),
        canaries=_parse_canaries(data.get("canaries")),
        canary_interval_seconds=float(data.get("canary_interval_seconds", 0.0)),
        openclaw_config_path=_optional_path(data.get("openclaw_config_path")),
        fleet_sync=data.get("fleet_sync", {}) or {},
        concurrency_floor=int(data.get("concurrency_floor", 1)),
        storm_429_threshold=int(data.get("storm_429_threshold", 3)),
        storm_429_window_seconds=float(data.get("storm_429_window_seconds", 5.0)),
        storm_cooldown_seconds=float(data.get("storm_cooldown_seconds", 5.0)),
        upstream_timeout_seconds=float(data.get("upstream_timeout_seconds", data.get("proxy_timeout", 300.0))),
        fairness=data.get("fairness", {}) or {},
    )
