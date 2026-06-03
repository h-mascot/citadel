from __future__ import annotations

import json
import os
import subprocess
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
    proc = subprocess.run(endpoint.api_key_command, shell=True, text=True, capture_output=True, timeout=15, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"api_key_command_failed:{proc.returncode}:{proc.stderr.strip()[:200]}")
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
    key = resolve_api_key(endpoint)
    if not key:
        return headers
    if endpoint.auth_header_name:
        headers[endpoint.auth_header_name] = f"{endpoint.auth_header_prefix}{key}"
    return headers
