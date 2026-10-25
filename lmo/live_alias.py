"""Request-time discovery for aliases following changing serving endpoints."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import http.client
import socket
import time
import urllib.error
import urllib.request

from .catalog import _record
from .config import Policy


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _LaneUnavailable(Exception):
    """Transport-level failure on one lane; only that lane is skipped."""


def _read(url, headers):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(urllib.request.Request(url, headers=headers), timeout=2) as response:
        raw = response.read(262145)
        declared = response.headers.get("Content-Length")
    if len(raw) > 262144:
        raise ValueError("discovery payload too large")
    if declared is not None and declared.strip().isdigit() and int(declared) != len(raw):
        # The body ended early (for example a lane reset partway through the
        # response): read(amt) returns the fragment silently, so compare the
        # advertised and received sizes before trusting the bytes.
        raise _LaneUnavailable("truncated discovery body")
    if not raw.strip():
        raise _LaneUnavailable("empty discovery body")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("discovery payload must be an object")
    return payload


def _probe(endpoint, auth_cache):
    headers = auth_cache.auth_headers(endpoint)
    try:
        payload = _read(endpoint.base_url.rstrip("/") + "/models", headers)
    except _LaneUnavailable:
        return []
    except urllib.error.HTTPError:
        # An HTTP error can mean a running but unready server.
        raise ValueError("live model listing unavailable")
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException):
        # Transport failed before a usable body: the lane is unavailable.
        return []
    data = payload.get("data")
    if not isinstance(data, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
        for row in data
    ):
        raise ValueError("invalid live model listing")
    models = list(dict.fromkeys(row["id"] for row in data))
    if len(models) != 1:
        return [(endpoint, None, None, "ambiguous")] if models else []
    model = models[0]
    if endpoint.allowed_models and model not in endpoint.allowed_models:
        raise ValueError("live model is outside endpoint allowlist")
    health_url = endpoint.base_url.rstrip("/")
    if health_url.endswith("/v1"):
        health_url = health_url[:-3]
    capacity, source = 1, "conservative"
    try:
        health = _read(health_url + "/health", headers)
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 405):
            raise ValueError("live health unavailable") from exc
    except _LaneUnavailable:
        return []
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException):
        # Transport failed partway through the health probe: skip the lane.
        return []
    except (OSError, ValueError) as exc:
        raise ValueError("live health unavailable") from exc
    else:
        if health.get("warming") is True or health.get("status") not in (None, "ok", "healthy"):
            raise ValueError("live backend not ready")
        health_models = health.get("model_ids")
        if health_models is not None and health_models != [model]:
            raise ValueError("models and health disagree")
        if health.get("model") is not None and health["model"] != model:
            raise ValueError("models and health disagree")
        reported = health.get("max_batch_size")
        if (health.get("model") == model or health_models == [model]) and type(reported) is int and 1 <= reported <= 1024:
            capacity, source = reported, "health.max_batch_size"
    return [(endpoint, model, capacity, source)]


def discover_live_alias(alias, config, auth_cache):
    endpoints = {endpoint.name: endpoint for endpoint in config.endpoints}
    selected = [endpoints[name] for name in alias.live_endpoints]
    unavailable = replace(alias, target="live:unavailable", max_concurrent_requests=1)
    try:
        with ThreadPoolExecutor(max_workers=len(selected)) as pool:
            candidates = [candidate for batch in pool.map(lambda endpoint: _probe(endpoint, auth_cache), selected) for candidate in batch]
    except (OSError, ValueError, http.client.HTTPException):
        return None, unavailable
    if len(candidates) != 1 or candidates[0][1] is None:
        return None, replace(unavailable, target="live:ambiguous" if candidates else "live:unavailable")
    endpoint, model, capacity, source = candidates[0]
    policy = config.policies.get(f"{endpoint.name}/{model}") or config.policies.get(endpoint.name) or config.policies.get("default", Policy())
    limit = max(1, min(capacity, alias.max_concurrent_requests or capacity, policy.max_concurrent_requests))
    record = _record(endpoint, model, policy, healthy=True, loaded=True, state="ready",
                     error=None, now=time.time()).to_dict()
    record.update(live_capacity=limit, capacity_source=source)
    return record, replace(alias, target=record["id"], max_concurrent_requests=limit)
