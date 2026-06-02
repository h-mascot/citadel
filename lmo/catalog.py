from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import time
import urllib.error
import urllib.request
from typing import Any

from .config import EndpointConfig, Policy


@dataclass(frozen=True)
class ModelRecord:
    id: str
    provider: str
    endpoint: str
    route_model: str
    configured: bool
    routeable: bool
    healthy: bool
    loaded: bool
    state: str
    benchmark_eligible: bool
    expose_to_openclaw: bool
    error: str | None = None
    checked_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_json(url: str, timeout: float = 5.0) -> tuple[dict[str, Any] | None, str | None]:
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "lmo-catalog/0.1"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "ignore")
            return json.loads(body), None
    except urllib.error.HTTPError as exc:
        return None, f"http_{exc.code}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def parse_models_payload(payload: dict[str, Any]) -> list[str]:
    data = payload.get("data", payload.get("models", []))
    ids: list[str] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                ids.append(item)
            elif isinstance(item, dict):
                mid = item.get("id") or item.get("name") or item.get("model")
                if mid:
                    ids.append(str(mid))
    return sorted(dict.fromkeys(ids))


def _ollama_api_base(endpoint: EndpointConfig | str) -> str:
    base = endpoint.base_url if isinstance(endpoint, EndpointConfig) else endpoint
    base = base.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def parse_ollama_ps(payload: dict[str, Any]) -> list[str]:
    models = payload.get("models", [])
    ids: list[str] = []
    if isinstance(models, list):
        for item in models:
            if isinstance(item, str):
                ids.append(item)
            elif isinstance(item, dict):
                mid = item.get("name") or item.get("model") or item.get("id")
                if mid:
                    ids.append(str(mid))
    return sorted(dict.fromkeys(ids))


def _record(endpoint: EndpointConfig, model_id: str, policy: Policy, *, healthy: bool, loaded: bool, state: str, error: str | None, now: float) -> ModelRecord:
    return ModelRecord(
        id=f"{endpoint.name}/{model_id}",
        provider=endpoint.name,
        endpoint=endpoint.base_url,
        route_model=model_id,
        configured=True,
        routeable=True,
        healthy=healthy,
        loaded=loaded,
        state=state,
        benchmark_eligible=policy.benchmark_eligible,
        expose_to_openclaw=policy.expose_to_openclaw,
        error=error,
        checked_at=now,
    )


def _discover_ollama_endpoint(endpoint: EndpointConfig, policy: Policy) -> list[ModelRecord]:
    now = time.time()
    models_payload, models_error = _read_json(endpoint.base_url.rstrip("/") + "/models")
    if models_error or models_payload is None:
        if endpoint.static_models:
            return [_record(endpoint, model_id, policy, healthy=False, loaded=False, state="cold", error=models_error, now=now) for model_id in endpoint.static_models]
        return [ModelRecord(
            id=f"{endpoint.name}:unreachable",
            provider=endpoint.name,
            endpoint=endpoint.base_url,
            route_model="",
            configured=True,
            routeable=False,
            healthy=False,
            loaded=False,
            state="unreachable",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            error=models_error,
            checked_at=now,
        )]

    available_ids = set(parse_models_payload(models_payload))
    available_ids.update(endpoint.static_models)
    ps_payload, ps_error = _read_json(_ollama_api_base(endpoint) + "/api/ps")
    resident_ids = set(parse_ollama_ps(ps_payload or {})) if not ps_error else set()
    records = []
    for model_id in sorted(available_ids):
        resident = model_id in resident_ids
        records.append(_record(
            endpoint,
            model_id,
            policy,
            healthy=resident,
            loaded=resident,
            state="ready" if resident else "cold",
            error=None if resident or not ps_error else f"not_resident; ps_error={ps_error}",
            now=now,
        ))
    if not records:
        records.append(ModelRecord(
            id=f"{endpoint.name}:empty",
            provider=endpoint.name,
            endpoint=endpoint.base_url,
            route_model="",
            configured=True,
            routeable=False,
            healthy=True,
            loaded=False,
            state="empty",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            checked_at=now,
        ))
    return records


def discover_endpoint(endpoint: EndpointConfig, policy: Policy) -> list[ModelRecord]:
    if endpoint.kind == "ollama" or endpoint.name == "ollama":
        return _discover_ollama_endpoint(endpoint, policy)

    now = time.time()
    url = endpoint.base_url.rstrip("/") + "/models"
    payload, error = _read_json(url)
    if error or payload is None:
        if endpoint.static_models:
            return [
                _record(endpoint, model_id, policy, healthy=False, loaded=False, state="cold", error=error, now=now)
                for model_id in endpoint.static_models
            ]
        return [ModelRecord(
            id=f"{endpoint.name}:unreachable",
            provider=endpoint.name,
            endpoint=endpoint.base_url,
            route_model="",
            configured=True,
            routeable=False,
            healthy=False,
            loaded=False,
            state="unreachable",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            error=error,
            checked_at=now,
        )]
    discovered_ids = set(parse_models_payload(payload))
    records: list[ModelRecord] = [
        _record(endpoint, model_id, policy, healthy=True, loaded=True, state="ready", error=None, now=now)
        for model_id in sorted(discovered_ids)
    ]
    for model_id in endpoint.static_models:
        if model_id not in discovered_ids:
            records.append(_record(endpoint, model_id, policy, healthy=False, loaded=False, state="cold", error="not_reported_by_endpoint", now=now))
    if not records:
        records.append(ModelRecord(
            id=f"{endpoint.name}:empty",
            provider=endpoint.name,
            endpoint=endpoint.base_url,
            route_model="",
            configured=True,
            routeable=False,
            healthy=True,
            loaded=False,
            state="empty",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            checked_at=now,
        ))
    return records


def discover_catalog(endpoints: list[EndpointConfig], policies: dict[str, Policy]) -> list[ModelRecord]:
    records: list[ModelRecord] = []
    default = policies.get("default", Policy())
    for endpoint in endpoints:
        policy = policies.get(endpoint.name, default)
        records.extend(discover_endpoint(endpoint, policy))
    return records
