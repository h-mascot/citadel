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


@dataclass(frozen=True)
class Policy:
    idle_ttl_seconds: int = 1200
    max_concurrent_requests: int = 1
    benchmark_eligible: bool = False
    expose_to_openclaw: bool = False
    load_command: list[str] = field(default_factory=list)
    unload_command: list[str] = field(default_factory=list)
    warmup_prompt: str = "Return OK"


@dataclass(frozen=True)
class LMOConfig:
    state_path: Path
    endpoints: list[EndpointConfig]
    policies: dict[str, Policy]
    ram_gate: dict[str, float]


def _expand_path(value: str | None, default: str) -> Path:
    return Path(value or default).expanduser()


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
        state_path=_expand_path(data.get("state_path"), "~/.local-model-orchestrator/state.sqlite"),
        endpoints=endpoints,
        policies=policies,
        ram_gate=data.get("ram_gate", {"min_free_gb": 5.0, "warn_free_gb": 12.0}),
    )
