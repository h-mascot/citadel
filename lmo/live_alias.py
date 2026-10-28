"""Request-time discovery for aliases following changing serving endpoints."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import json
import http.client
import socket
import threading
import time
import urllib.error
import urllib.request

from .catalog import _record
from .config import Policy

# State is scoped to a configuration and alias, so another server/configuration
# cannot reuse a route or in-flight probe from this one.
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_INFLIGHT: dict = {}
_DISCOVERY_LASTGOOD: dict = {}
_DISCOVERY_LASTFAIL: dict = {}
_STALE_RETRY_BACKOFF = 5.0


@dataclass
class _DiscoveryRound:
    done: threading.Event = field(default_factory=threading.Event)
    result: tuple | None = None
    error: BaseException | None = None
    expires: float = 0.0


class _DiscoveryTimeout(Exception):
    """A probe deadline expired without an explicit backend rejection."""


def _is_timeout(exc):
    return isinstance(exc, (TimeoutError, socket.timeout)) or (
        isinstance(exc, urllib.error.URLError)
        and isinstance(exc.reason, (TimeoutError, socket.timeout))
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _LaneUnavailable(Exception):
    """Transport-level failure on one lane; only that lane is skipped."""


def _read(url, headers, timeout: float = 2.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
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


def _probe(endpoint, auth_cache, timeout: float = 2.0):
    headers = auth_cache.auth_headers(endpoint)
    try:
        payload = _read(endpoint.base_url.rstrip("/") + "/models", headers, timeout)
    except _LaneUnavailable:
        return []
    except urllib.error.HTTPError:
        # An HTTP error can mean a running but unready server.
        raise ValueError("live model listing unavailable")
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
        if _is_timeout(exc):
            raise _DiscoveryTimeout() from exc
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
        health = _read(health_url + "/health", headers, timeout)
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 405):
            raise ValueError("live health unavailable") from exc
    except _LaneUnavailable:
        return []
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
        if _is_timeout(exc):
            raise _DiscoveryTimeout() from exc
        return []
    except ValueError as exc:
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


def _run_discovery(alias, config, auth_cache, timeout):
    endpoints = {endpoint.name: endpoint for endpoint in config.endpoints}
    selected = [endpoints[name] for name in alias.live_endpoints]
    unavailable = replace(alias, target="live:unavailable", max_concurrent_requests=1)
    candidates, timed_out, rejected = [], False, False
    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = [pool.submit(_probe, endpoint, auth_cache, timeout) for endpoint in selected]
        for future in futures:
            try:
                candidates.extend(future.result())
            except _DiscoveryTimeout:
                timed_out = True
            except (OSError, ValueError, http.client.HTTPException):
                rejected = True
    # A positive rejection always wins over a timeout on another lane.
    if rejected:
        return None, unavailable
    if len(candidates) > 1 or any(candidate[1] is None for candidate in candidates):
        return None, replace(unavailable, target="live:ambiguous")
    if timed_out:
        # A lane may have switched while another lane timed out. Never reuse
        # its previous model if discovery has supplied contrary evidence.
        raise _DiscoveryTimeout()
    if len(candidates) != 1 or candidates[0][1] is None:
        return None, replace(unavailable, target="live:ambiguous" if candidates else "live:unavailable")
    endpoint, model, capacity, source = candidates[0]
    policy = config.policies.get(f"{endpoint.name}/{model}") or config.policies.get(endpoint.name) or config.policies.get("default", Policy())
    limit = max(1, min(capacity, alias.max_concurrent_requests or capacity, policy.max_concurrent_requests))
    record = _record(endpoint, model, policy, healthy=True, loaded=True, state="ready",
                     error=None, now=time.time()).to_dict()
    record.update(live_capacity=limit, capacity_source=source)
    return record, replace(alias, target=record["id"], max_concurrent_requests=limit)



def _stale_route(alias, config):
    window = alias.live_discovery_stale_seconds
    if window is None:
        window = config.live_discovery_stale_seconds
    window = max(0.0, float(window))
    with _DISCOVERY_LOCK:
        lastgood = _DISCOVERY_LASTGOOD.get((id(config), alias.id))
    if window <= 0 or lastgood is None or time.monotonic() - lastgood[0] >= window:
        return window, None
    return window, lastgood


def discover_live_alias(alias, config, auth_cache):
    timeout = alias.live_discovery_timeout_seconds
    if timeout is None:
        timeout = config.live_discovery_timeout_seconds
    timeout = max(0.05, float(timeout))
    cache = alias.live_discovery_cache_seconds
    if cache is None:
        cache = config.live_discovery_cache_seconds
    cache = max(0.0, float(cache))
    key = (id(config), alias.id)
    with _DISCOVERY_LOCK:
        entry = _DISCOVERY_INFLIGHT.get(key)
        if entry is not None and entry.done.is_set() and time.monotonic() >= entry.expires:
            _DISCOVERY_INFLIGHT.pop(key)
            entry = None
        leader = entry is None
        if leader:
            entry = _DiscoveryRound()
            _DISCOVERY_INFLIGHT[key] = entry
    if not leader:
        entry.done.wait()
        if entry.error is not None:
            raise entry.error
        return entry.result

    try:
        window, stale = _stale_route(alias, config)
        with _DISCOVERY_LOCK:
            lastfail = _DISCOVERY_LASTFAIL.get(key)
        if stale is not None and lastfail is not None and time.monotonic() - lastfail < min(_STALE_RETRY_BACKOFF, window):
            result = stale[1], stale[2]
        else:
            result = None
            for attempt in range(1 + alias.discovery_retries):
                try:
                    result = _run_discovery(alias, config, auth_cache, timeout)
                except _DiscoveryTimeout:
                    # Recheck age after waiting: a route can expire during a probe.
                    window, stale = _stale_route(alias, config)
                    with _DISCOVERY_LOCK:
                        _DISCOVERY_LASTFAIL[key] = time.monotonic()
                    if stale is not None:
                        result = stale[1], stale[2]
                        break
                    if attempt < alias.discovery_retries:
                        continue
                    result = None, replace(alias, target="live:unavailable", max_concurrent_requests=1)
                else:
                    with _DISCOVERY_LOCK:
                        _DISCOVERY_LASTFAIL.pop(key, None)
                        if result[0] is None:
                            _DISCOVERY_LASTGOOD.pop(key, None)
                        else:
                            _DISCOVERY_LASTGOOD[key] = (time.monotonic(), *result)
                break
        with _DISCOVERY_LOCK:
            entry.result = result
            entry.expires = time.monotonic() + (cache if result[0] is not None else 0.0)
        return result
    except BaseException as exc:
        with _DISCOVERY_LOCK:
            entry.error = exc
        raise
    finally:
        # Followers retain this round even if a new caller starts another one.
        # Release them on success, timeout fallback, rejection and exceptions.
        entry.done.set()
