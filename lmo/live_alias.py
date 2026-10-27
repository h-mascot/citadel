"""Request-time discovery for aliases following changing serving endpoints."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import http.client
import socket
import threading
import time
import urllib.error
import urllib.request

from .catalog import _record
from .config import Policy

# Single-flight discovery (2026-10-27): concurrent requests resolving the same
# live alias previously each ran their own /models + /health probe round over
# the lane transport (an SSH port forward for the DGX lanes). Under queue
# pressure every caller re-probed simultaneously, multiplying tunnel latency
# past the per-probe deadline and failing the whole route closed. Callers now
# join the in-flight round for the same alias id and share its result.
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_INFLIGHT: dict = {}
# Stale-while-revalidate (2026-10-27): a saturated inference node can make
# /models + /health slower than any sane per-probe deadline, which used to
# convert a merely busy lane into "route unavailable". A route discovered
# within the configured stale window is served while probes fail; the route
# still fails closed once the window lapses or the backend answers clearly
# (ambiguous listings, allowlist violations and health disagreements keep
# failing immediately).
_DISCOVERY_LASTGOOD: dict = {}
_DISCOVERY_LASTFAIL: dict = {}
_STALE_RETRY_BACKOFF = 5.0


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
        health = _read(health_url + "/health", headers, timeout)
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


def _run_discovery(alias, config, auth_cache, timeout):
    endpoints = {endpoint.name: endpoint for endpoint in config.endpoints}
    selected = [endpoints[name] for name in alias.live_endpoints]
    unavailable = replace(alias, target="live:unavailable", max_concurrent_requests=1)
    try:
        with ThreadPoolExecutor(max_workers=len(selected)) as pool:
            candidates = [candidate for batch in pool.map(lambda endpoint: _probe(endpoint, auth_cache, timeout), selected) for candidate in batch]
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


def _evict_shared(alias_id):
    with _DISCOVERY_LOCK:
        entry = _DISCOVERY_INFLIGHT.get(alias_id)
        if entry is not None and isinstance(entry[1], tuple) and entry[1][0] == "_shared_result":
            _DISCOVERY_INFLIGHT.pop(alias_id, None)


def _stale_route(alias, config):
    window = alias.live_discovery_stale_seconds
    if window is None:
        window = getattr(config, "live_discovery_stale_seconds", 0.0)
    window = float(window)
    if window <= 0:
        return 0.0, None
    with _DISCOVERY_LOCK:
        lastgood = _DISCOVERY_LASTGOOD.get(alias.id)
        lastfail = _DISCOVERY_LASTFAIL.get(alias.id)
    if lastgood is None or time.time() - lastgood[0] > window:
        return window, None
    return window, lastgood


def discover_live_alias(alias, config, auth_cache):
    timeout = alias.live_discovery_timeout_seconds
    if timeout is None:
        timeout = getattr(config, "live_discovery_timeout_seconds", 2.0)
    timeout = max(0.05, float(timeout))

    stale_window, stale = _stale_route(alias, config)
    if stale is not None:
        # A recent route exists. Skip re-probing for a short backoff after the
        # last failure so a degraded-but-alive lane is not hammered (each miss
        # costs the full discovery deadline in request latency).
        with _DISCOVERY_LOCK:
            lastfail = _DISCOVERY_LASTFAIL.get(alias.id)
        if lastfail is not None and time.time() - lastfail < min(_STALE_RETRY_BACKOFF, stale_window):
            return stale[1], stale[2]

    with _DISCOVERY_LOCK:
        entry = _DISCOVERY_INFLIGHT.get(alias.id)
        done = None
        if entry is not None:
            done = entry[0]
            shared = entry[1]
        else:
            shared = None
    if done is not None:
        # Either a probe round is in flight (join it) or a shared result is
        # still inside its cache window (reuse it verbatim).
        if isinstance(shared, tuple) and shared[0] == "_shared_result":
            return shared[1], shared[2]
        done.wait()

    with _DISCOVERY_LOCK:
        entry = _DISCOVERY_INFLIGHT.get(alias.id)
        if entry is not None:
            done = entry[0]
            shared = entry[1]
        else:
            done = threading.Event()
            _DISCOVERY_INFLIGHT[alias.id] = (done, None)
            leader = True
        leader = entry is None
    if not leader:
        done.wait()
        with _DISCOVERY_LOCK:
            entry = _DISCOVERY_INFLIGHT.get(alias.id)
        if entry is not None and isinstance(entry[1], tuple) and entry[1][0] == "_shared_result":
            shared = entry[1]
            return shared[1], shared[2]
        return _run_discovery(alias, config, auth_cache, timeout)

    try:
        attempts = 1 + max(0, int(getattr(alias, "discovery_retries", 0) or 0))
        record, resolved = None, None
        for _attempt in range(attempts):
            record, resolved = _run_discovery(alias, config, auth_cache, timeout)
            if record is not None:
                break
        now = time.time()
        with _DISCOVERY_LOCK:
            if record is not None:
                _DISCOVERY_LASTGOOD[alias.id] = (now, record, resolved)
                _DISCOVERY_LASTFAIL.pop(alias.id, None)
            else:
                _DISCOVERY_LASTFAIL[alias.id] = now
        if record is None and stale is not None:
            # Probe round failed while a fresh-enough route exists: serve it
            # instead of failing closed. Model switches are still caught on
            # the next successful probe round (backoff-bounded).
            return stale[1], stale[2]
        window = alias.live_discovery_cache_seconds
        if window is None:
            window = getattr(config, "live_discovery_cache_seconds", 0.0)
        window = float(window)
        if window > 0 and record is not None:
            _DISCOVERY_INFLIGHT[alias.id] = (done, ("_shared_result", record, resolved))
            done.set()
            timer = threading.Timer(window, _evict_shared, args=(alias.id,))
            timer.daemon = True
            timer.start()
        else:
            _DISCOVERY_INFLIGHT.pop(alias.id, None)
            done.set()
        return record, resolved
    except BaseException:
        with _DISCOVERY_LOCK:
            entry = _DISCOVERY_INFLIGHT.get(alias.id)
            if entry is not None and entry[0] is done:
                _DISCOVERY_INFLIGHT.pop(alias.id, None)
                done.set()
        raise
