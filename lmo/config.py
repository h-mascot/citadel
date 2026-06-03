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
    api_key_env: str | None = None
    api_key_command: str | None = None
    api_key_json_key: str | None = None
    auth_cache_ttl_seconds: float = 300.0
    auth_header: bool = False
    auth_header_name: str = "Authorization"
    auth_header_prefix: str = "Bearer "
    headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    compat: dict[str, Any] = field(default_factory=dict)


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
    warmup_prompt: str = "Return OK"
    ollama_keep_alive: str = "20m"
    load_timeout_seconds: int = 120
    health_timeout_seconds: int = 30
    warmup_timeout_seconds: int = 120
    unload_timeout_seconds: int = 120
    min_free_ram_gb: float = 0.0
    max_swap_used_gb: float = 0.0
    max_compressor_gb: float = 0.0
    context_window: int | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class LMOConfig:
    state_path: Path
    receipt_dir: Path
    endpoints: list[EndpointConfig]
    policies: dict[str, Policy]
    ram_gate: dict[str, float]
    model_roots: list[Path]
    idle_reaper_interval_seconds: float = 30.0
    openclaw_config_path: Path | None = None
    fleet_sync: dict[str, Any] = field(default_factory=dict)


def _expand_path(value: str | None, default: str) -> Path:
    return Path(value or default).expanduser()


def _optional_path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def load_config(path: str | Path | None) -> LMOConfig:
    if path:
        data: dict[str, Any] = json.loads(Path(path).expanduser().read_text())
    else:
        data = {}
    endpoints = [EndpointConfig(**e) for e in data.get("endpoints", []) if e.get("enabled", True)]
    raw_policies = data.get("policies", {}) or {}
    policies = {name: Policy(**policy) for name, policy in raw_policies.items()}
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
        openclaw_config_path=_optional_path(data.get("openclaw_config_path")),
        fleet_sync=data.get("fleet_sync", {}) or {},
    )
