from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Any

from .config import EndpointConfig


def _json_lookup(payload: Any, key: str) -> str | None:
    if isinstance(payload, dict):
        values = payload.get("values")
        if isinstance(values, dict) and values.get(key) is not None:
            return str(values[key])
        if payload.get(key) is not None:
            return str(payload[key])
    return None


def resolve_api_key(endpoint: EndpointConfig) -> str | None:
    """Resolve an endpoint API key without storing it in the catalog/state.

    `api_key_command` may return either a raw token or a JSON object shaped like
    OpenClaw secret-provider output: {"values": {"KEY": "..."}}.
    """
    if endpoint.api_key_env:
        value = os.environ.get(endpoint.api_key_env)
        if value:
            return value
    if not endpoint.api_key_command:
        return None
    try:
        proc = subprocess.run(endpoint.api_key_command, shell=True, text=True, capture_output=True, timeout=15, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("api_key_command_timeout") from exc
    except Exception as exc:
        raise RuntimeError(f"api_key_command_error:{type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"api_key_command_failed:{proc.returncode}")
    raw = proc.stdout.strip()
    if not raw:
        return None
    if endpoint.api_key_json_key:
        parsed = json.loads(raw)
        return _json_lookup(parsed, endpoint.api_key_json_key)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and len(parsed) == 1:
            return str(next(iter(parsed.values())))
    except Exception:
        pass
    return raw


def auth_headers(endpoint: EndpointConfig) -> dict[str, str]:
    headers = dict(endpoint.headers)
    if not (endpoint.auth_header and endpoint.auth_header_name):
        return headers
    key = resolve_api_key(endpoint)
    if not key:
        return headers
    headers[endpoint.auth_header_name] = f"{endpoint.auth_header_prefix}{key}"
    return headers


class AuthCache:
    """Small per-server cache for expensive endpoint auth resolution.

    Many production endpoints resolve credentials via api_key_command. Those
    commands may cross SSH or a secret-provider CLI and cost hundreds of ms.
    Cache only the resolved key in memory, never in catalog/state, and rebuild
    headers from endpoint config on each request so static headers stay current.

    Stats (hits / misses / invalidations) are kept for operator receipts and
    benchmark accounting. They are process-local and reset on process restart.
    """

    def __init__(self, pools: Any = None) -> None:
        self._lock = threading.RLock()
        self._keys: dict[tuple[str, str | None, str | None, str | None], tuple[float, str | None]] = {}
        self._key_locks: dict[tuple[str, str | None, str | None, str | None], threading.Lock] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        # Optional CredentialPoolRegistry. Pooled endpoints resolve through
        # the pool's preferred account here (no rotation); the proxy's
        # request path rotates explicitly via LMOHandler._open_upstream.
        self.pools = pools

    def _cache_key(self, endpoint: EndpointConfig) -> tuple[str, str | None, str | None, str | None]:
        return (endpoint.name, endpoint.api_key_env, endpoint.api_key_command, endpoint.api_key_json_key)

    def pool_for(self, endpoint: EndpointConfig) -> Any | None:
        pool_id = getattr(endpoint, "credential_pool", None)
        if not pool_id or self.pools is None:
            return None
        return self.pools.get(pool_id)

    def _pooled_key(self, endpoint: EndpointConfig) -> str | None:
        pool = self.pool_for(endpoint)
        if pool is None:
            return None
        account = pool.select()
        if account is None:
            return None
        try:
            key = pool.credential(account)
        except Exception:
            pool.report(account, "unavailable", error="credential_unresolved")
            return None
        # A peek is not an upstream attempt: release the active slot without
        # changing account health.
        pool.report(account, "other")
        return key

    def resolve_api_key(self, endpoint: EndpointConfig) -> str | None:
        if getattr(endpoint, "credential_pool", None):
            return self._pooled_key(endpoint)
        ttl = float(endpoint.auth_cache_ttl_seconds or 0)
        if ttl <= 0:
            key = resolve_api_key(endpoint)
            self._misses += 1
            return key
        cache_key = self._cache_key(endpoint)
        now = time.time()
        with self._lock:
            cached = self._keys.get(cache_key)
            if cached and cached[0] > now:
                self._hits += 1
                return cached[1]
            key_lock = self._key_locks.setdefault(cache_key, threading.Lock())
        with key_lock:
            now = time.time()
            with self._lock:
                cached = self._keys.get(cache_key)
                if cached and cached[0] > now:
                    self._hits += 1
                    return cached[1]
            key = resolve_api_key(endpoint)
            with self._lock:
                self._keys[cache_key] = (time.time() + ttl, key)
            self._misses += 1
            return key

    def auth_headers(self, endpoint: EndpointConfig) -> dict[str, str]:
        headers = dict(endpoint.headers)
        if not (endpoint.auth_header and endpoint.auth_header_name):
            return headers
        key = self.resolve_api_key(endpoint)
        if key:
            headers[endpoint.auth_header_name] = f"{endpoint.auth_header_prefix}{key}"
        return headers

    def invalidate(self, endpoint: EndpointConfig) -> None:
        with self._lock:
            self._keys.pop(self._cache_key(endpoint), None)
            self._invalidations += 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
                "cached_endpoints": len(self._keys),
            }

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0
            self._invalidations = 0
