from __future__ import annotations

from dataclasses import dataclass, asdict, replace
import json
from pathlib import Path
import time
import urllib.error
import urllib.request
from typing import Any

from .config import EndpointConfig, Policy
from .auth import AuthCache, auth_headers, resolve_api_key
from .decision_api import D1_CAPABILITIES, d1_catalog_metadata, decision_profile_for
from .model_metadata import finalise_metadata, metadata_from_model_roots, parse_models_metadata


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
    context_window: int | None = None
    max_output_tokens: int | None = None
    context_source: str | None = None
    max_output_source: str | None = None
    checked_at: float = 0.0
    failure_domain: str | None = None
    capabilities: dict[str, bool] | None = None
    metadata: dict[str, Any] | None = None
    public_alias_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        # Keep the persisted catalog backwards-compatible for ordinary model
        # records. These fields are intentionally present only on explicitly
        # typed-decision records.
        if not result.get("capabilities"):
            result.pop("capabilities", None)
        if not result.get("metadata"):
            result.pop("metadata", None)
        if not result.get("public_alias_only"):
            result.pop("public_alias_only", None)
        return result


def _read_json(url: str, timeout: float = 5.0, headers: dict[str, str] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    try:
        req_headers = {"Accept": "application/json", "User-Agent": "lmo-catalog/0.1"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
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


def _record(
    endpoint: EndpointConfig,
    model_id: str,
    policy: Policy,
    *,
    healthy: bool,
    loaded: bool,
    state: str,
    error: str | None,
    now: float,
    endpoint_metadata: dict[str, Any] | None = None,
    model_roots: list[Path] | None = None,
) -> ModelRecord:
    metadata: dict[str, Any] = {}
    if endpoint_metadata:
        metadata.update(endpoint_metadata)
    if model_roots:
        for key, value in metadata_from_model_roots(model_id, model_roots).items():
            metadata.setdefault(key, value)
    if policy.context_window is not None:
        metadata["context_window"] = policy.context_window
        metadata["context_source"] = "policy"
    if policy.max_output_tokens is not None:
        metadata["max_output_tokens"] = policy.max_output_tokens
        metadata["max_output_source"] = "policy"
    metadata = finalise_metadata(metadata)
    typed_decision = None
    capabilities = None
    public_alias_only = False
    decision_profile = decision_profile_for(endpoint, model_id)
    if decision_profile is not None:
        typed_decision = d1_catalog_metadata(decision_profile)
        capabilities = dict(D1_CAPABILITIES)
        public_alias_only = True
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
        context_window=metadata.get("context_window"),
        max_output_tokens=metadata.get("max_output_tokens"),
        context_source=metadata.get("context_source"),
        max_output_source=metadata.get("max_output_source"),
        checked_at=now,
        failure_domain=endpoint.failure_domain,
        capabilities=capabilities,
        metadata=typed_decision,
        public_alias_only=public_alias_only,
    )


def _discover_ollama_endpoint(endpoint: EndpointConfig, policy: Policy, model_roots: list[Path] | None = None) -> list[ModelRecord]:
    now = time.time()
    models_payload, models_error = _read_json(endpoint.base_url.rstrip("/") + "/models")
    endpoint_metadata = parse_models_metadata(models_payload or {})
    if models_error or models_payload is None:
        if endpoint.static_models:
            return [_record(endpoint, model_id, policy, healthy=False, loaded=False, state="cold", error=models_error, now=now, model_roots=model_roots) for model_id in endpoint.static_models]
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
            failure_domain=endpoint.failure_domain,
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
            endpoint_metadata=endpoint_metadata.get(model_id),
            model_roots=model_roots,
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
            failure_domain=endpoint.failure_domain,
        ))
    return records


def discover_endpoint(endpoint: EndpointConfig, policy: Policy, model_roots: list[Path] | None = None, auth_cache: AuthCache | None = None) -> list[ModelRecord]:
    if endpoint.kind == "ollama" or endpoint.name == "ollama":
        return _discover_ollama_endpoint(endpoint, policy, model_roots)

    now = time.time()
    if endpoint.static_only:
        # Fable 5 R5: for static_only endpoints we previously only checked
        # that *some* auth field was configured, not that it resolved.
        # An endpoint with a flaky `api_key_command` was still marked
        # ready and the proxy would 401 minutes later. We now probe
        # eagerly and mark the record `cold` with `auth_unresolved`
        # on a real failure.
        #
        # We only flag as `auth_unresolved` when:
        # 1. The endpoint has an api_key_command that exited non-zero
        #    (raised RuntimeError in `resolve_api_key`).
        # 2. The endpoint has an api_key_command that returned empty.
        # We do NOT flag when auth_header is False (some adapters like
        # Google deliver the key via query parameter, so the headers
        # dict is legitimately empty).
        auth_required = endpoint.requires_auth
        has_auth_config = (
            (not auth_required)
            or bool(endpoint.auth_header or endpoint.api_key_env or endpoint.api_key_command)
        )
        auth_unresolved: str | None = None
        if auth_required and endpoint.api_key_command and endpoint.auth_header:
            try:
                headers = auth_cache.auth_headers(endpoint) if auth_cache else auth_headers(endpoint)
            except Exception as exc:  # noqa: BLE001
                auth_unresolved = f"auth_unresolved:{type(exc).__name__}: {exc}"
            else:
                # auth_header=True but headers is empty: the command
                # succeeded but returned no key. Real failure.
                if not headers:
                    auth_unresolved = "auth_unresolved:empty_key"
        elif auth_required and endpoint.api_key_command and not endpoint.auth_header:
            # Adapters that deliver the key via query param: probe by
            # calling resolve_api_key directly to catch exit-code / empty
            # failures.
            try:
                key = (auth_cache.resolve_api_key(endpoint) if auth_cache
                       else resolve_api_key(endpoint))
            except Exception as exc:  # noqa: BLE001
                auth_unresolved = f"auth_unresolved:{type(exc).__name__}: {exc}"
            else:
                if not key:
                    auth_unresolved = "auth_unresolved:empty_key"
        external_static_ready = has_auth_config and not auth_unresolved
        return [
            _record(
                endpoint,
                model_id,
                policy,
                healthy=external_static_ready,
                loaded=external_static_ready,
                state="ready" if external_static_ready else "cold",
                error=None if external_static_ready else (auth_unresolved or "static_only_missing_auth"),
                now=now,
                model_roots=model_roots,
            )
            for model_id in endpoint.static_models
            if not endpoint.allowed_models or model_id in set(endpoint.allowed_models)
        ]
    url = endpoint.base_url.rstrip("/") + "/models"
    try:
        headers = auth_cache.auth_headers(endpoint) if auth_cache else auth_headers(endpoint)
    except Exception as exc:  # noqa: BLE001 - surface auth discovery failure as endpoint error
        headers = {}
        auth_error = f"auth:{type(exc).__name__}: {exc}"
    else:
        auth_error = None
    payload, error = _read_json(url, headers=headers)
    error = error or auth_error
    endpoint_metadata = parse_models_metadata(payload or {})
    if error or payload is None:
        if endpoint.static_models:
            allowed_models = set(endpoint.allowed_models)
            static_models = [m for m in endpoint.static_models if not allowed_models or m in allowed_models]
            return [
                _record(endpoint, model_id, policy, healthy=False, loaded=False, state="cold", error=error, now=now, model_roots=model_roots)
                for model_id in static_models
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
            failure_domain=endpoint.failure_domain,
        )]
    discovered_ids = set(parse_models_payload(payload))
    allowed_models = set(endpoint.allowed_models)
    if allowed_models:
        discovered_ids &= allowed_models
    records: list[ModelRecord] = [
        _record(endpoint, model_id, policy, healthy=True, loaded=True, state="ready", error=None, now=now, endpoint_metadata=endpoint_metadata.get(model_id), model_roots=model_roots)
        for model_id in sorted(discovered_ids)
    ]
    external_static_ready = bool(endpoint.auth_header or endpoint.api_key_env or endpoint.api_key_command)
    for model_id in endpoint.static_models:
        if allowed_models and model_id not in allowed_models:
            continue
        if model_id not in discovered_ids:
            records.append(_record(
                endpoint,
                model_id,
                policy,
                healthy=external_static_ready,
                loaded=external_static_ready,
                state="ready" if external_static_ready else "cold",
                error=None if external_static_ready else "not_reported_by_endpoint",
                now=now,
                model_roots=model_roots,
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
            failure_domain=endpoint.failure_domain,
        ))
    return records


def discover_catalog(endpoints: list[EndpointConfig], policies: dict[str, Policy], model_roots: list[Path] | None = None, auth_cache: AuthCache | None = None) -> list[ModelRecord]:
    records: list[ModelRecord] = []
    default = policies.get("default", Policy())
    for endpoint in endpoints:
        endpoint_policy = policies.get(endpoint.name, default)
        # When the endpoint has static_models and any of them have a model-specific
        # policy keyed "<endpoint.name>/<model_id>", discover per-model so each
        # record carries the right context_window/max_output_tokens. Otherwise
        # fall back to the endpoint-level policy for all models on this endpoint.
        if endpoint.static_models:
            allowed = set(endpoint.allowed_models) if endpoint.allowed_models else None
            per_model_overrides = {
                m: policies[f"{endpoint.name}/{m}"]
                for m in endpoint.static_models
                if f"{endpoint.name}/{m}" in policies
                and (allowed is None or m in allowed)
            }
            if per_model_overrides:
                # Discover once for the endpoint-level baseline, then for each
                # overridden model discover with the same endpoint (preserving
                # allowed_models filtering) and pick out the matching record.
                seen_ids: set[str] = set()
                base_records = discover_endpoint(endpoint, endpoint_policy, model_roots, auth_cache)
                records.extend(base_records)
                seen_ids.update(r.id for r in base_records)
                for model_id, model_policy in per_model_overrides.items():
                    target_id = f"{endpoint.name}/{model_id}"
                    recs = discover_endpoint(endpoint, model_policy, model_roots, auth_cache)
                    matched = [r for r in recs if r.id == target_id]
                    if not matched:
                        # Endpoint didn't surface this model in its /models
                        # response; fall back to a static-only record so the
                        # policy override still takes effect.
                        from lmo.catalog import _record  # local import to avoid cycles
                        matched = [_record(
                            replace(endpoint, static_models=[model_id], allowed_models=None),
                            model_id, model_policy,
                            healthy=False, loaded=False, state="cold",
                            error="not_in_upstream_models",
                            now=time.time(), model_roots=model_roots,
                        )]
                    # Replace any duplicate baseline record for the same id
                    records = [r for r in records if r.id != target_id]
                    records.extend(matched)
                    seen_ids.update(r.id for r in matched)
                continue
        records.extend(discover_endpoint(endpoint, endpoint_policy, model_roots, auth_cache))
    return records
