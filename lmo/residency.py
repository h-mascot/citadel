from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from typing import Any

from .catalog import parse_models_payload, parse_ollama_ps
from .config import Policy


def run_command(command: list[str], timeout: int = 120) -> dict[str, Any]:
    if not command:
        return {"ok": False, "reason": "no_command_configured"}
    try:
        proc = subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout[-4000:],
            "stderr": proc.stderr[-4000:],
        }
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "reason": "command_timeout", "timeout_seconds": timeout, "stdout": (exc.stdout or "")[-4000:], "stderr": (exc.stderr or "")[-4000:]}


def is_ollama_record(record: dict[str, Any]) -> bool:
    return record.get("provider") == "ollama" or str(record.get("endpoint", "")).rstrip("/").endswith(":11434/v1")


def ollama_api_base(endpoint: str) -> str:
    base = endpoint.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _read_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def ollama_ps(endpoint: str, timeout: float = 5.0) -> dict[str, Any]:
    try:
        payload = _read_json(ollama_api_base(endpoint) + "/api/ps", timeout=timeout)
        return {"ok": True, "models": parse_ollama_ps(payload), "payload": payload}
    except Exception as exc:  # noqa: BLE001 - operator diagnostics
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}", "models": []}


def ollama_generate(endpoint: str, route_model: str, *, prompt: str, keep_alive: str | int, timeout: int) -> dict[str, Any]:
    payload = {"model": route_model, "prompt": prompt, "stream": False, "keep_alive": keep_alive}
    try:
        req = urllib.request.Request(
            ollama_api_base(endpoint) + "/api/generate",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "ignore")
            return {"ok": 200 <= r.status < 300, "status": r.status, "body_preview": body[:1000]}
    except Exception as exc:  # noqa: BLE001 - operator diagnostics
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def load_model(policy: Policy) -> dict[str, Any]:
    return run_command(policy.load_command, timeout=policy.load_timeout_seconds)


def unload_model(policy: Policy) -> dict[str, Any]:
    return run_command(policy.unload_command, timeout=policy.unload_timeout_seconds)


def unload_scope_key(record: dict[str, Any], policy: Policy) -> tuple[str, str]:
    scope = str(getattr(policy, "unload_scope", "model") or "model").lower()
    if scope in {"endpoint", "service", "provider"}:
        return ("endpoint", f"{record.get('provider')}|{record.get('endpoint')}")
    return ("model", str(record.get("id") or ""))


def records_in_unload_scope(catalog: list[dict[str, Any]], record: dict[str, Any], policy: Policy) -> list[dict[str, Any]]:
    key = unload_scope_key(record, policy)
    if key[0] == "endpoint":
        return [
            item for item in catalog
            if item.get("provider") == record.get("provider")
            and item.get("endpoint") == record.get("endpoint")
        ]
    return [record]


def prepare_load_scope(store: Any, catalog: list[dict[str, Any]], record: dict[str, Any], policy: Policy) -> dict[str, Any]:
    """Fail closed on active peers, then make a shared endpoint cold before switching it."""
    target_id = str(record.get("id") or "")
    scoped_records = records_in_unload_scope(catalog, record, policy)
    conflicts = [
        {
            "model_id": str(peer.get("id") or ""),
            "active_requests": int(peer.get("active_requests", 0) or 0),
        }
        for peer in scoped_records
        if str(peer.get("id") or "") != target_id and int(peer.get("active_requests", 0) or 0) > 0
    ]
    if conflicts:
        return {
            "ok": False,
            "reason": "residency_scope_busy",
            "target_model_id": target_id,
            "conflicts": conflicts,
        }

    transitioned: list[str] = []
    previous_peers: list[dict[str, Any]] = []
    for peer in scoped_records:
        peer_id = str(peer.get("id") or "")
        if not peer_id or peer_id == target_id:
            continue
        previous_peers.append(
            {
                "model_id": peer_id,
                "provider": peer.get("provider"),
                "endpoint": peer.get("endpoint"),
                "route_model": peer.get("route_model"),
            }
        )
        store.update_model_payload(
            peer_id,
            healthy=False,
            loaded=False,
            state="cold",
            error=None,
            last_unload_reason=f"exclusive_scope_switch_to:{target_id}",
        )
        transitioned.append(peer_id)
    return {
        "ok": True,
        "target_model_id": target_id,
        "scope": unload_scope_key(record, policy)[0],
        "transitioned_to_cold": transitioned,
        "previous_peers": previous_peers,
    }


def unload_record(record: dict[str, Any], policy: Policy, *, reason: str = "manual") -> dict[str, Any]:
    if is_ollama_record(record):
        result = ollama_generate(record["endpoint"], record["route_model"], prompt="", keep_alive=0, timeout=policy.unload_timeout_seconds)
        ps = ollama_ps(record["endpoint"], timeout=min(5, policy.health_timeout_seconds))
        result["verification"] = ps
        result["reason"] = reason
        if result.get("ok") and ps.get("ok"):
            result["ok"] = record["route_model"] not in set(ps.get("models", []))
            if not result["ok"]:
                result["reason"] = "ollama_model_still_resident_after_unload"
        return result
    result = unload_model(policy)
    result["reason"] = reason
    return result


def health_check(endpoint: str, route_model: str, timeout: float = 5.0, *, provider: str | None = None) -> dict[str, Any]:
    if provider == "ollama" or endpoint.rstrip("/").endswith(":11434/v1"):
        ps = ollama_ps(endpoint, timeout=timeout)
        return {"ok": ps.get("ok") and route_model in set(ps.get("models", [])), "models": ps.get("models", []), "ps": ps}
    try:
        req = urllib.request.Request(endpoint.rstrip("/") + "/models", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8", "ignore"))
        models = parse_models_payload(payload)
        return {"ok": route_model in models, "models": models, "status": getattr(r, "status", 200)}
    except Exception as exc:  # noqa: BLE001 - operator diagnostics
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def wait_until_healthy(endpoint: str, route_model: str, timeout: int, *, provider: str | None = None) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {"ok": False, "reason": "not_checked"}
    while time.time() <= deadline:
        last = health_check(endpoint, route_model, timeout=min(5.0, max(0.5, deadline - time.time())), provider=provider)
        if last.get("ok"):
            return {"ok": True, "health": last}
        time.sleep(0.5)
    return {"ok": False, "reason": "health_timeout", "timeout_seconds": timeout, "last_health": last}


def warm_model(
    endpoint: str,
    route_model: str,
    prompt: str = "Return OK",
    timeout: int = 120,
    *,
    provider: str | None = None,
    keep_alive: str = "20m",
    extra_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not str(prompt or "").strip():
        return {"ok": True, "skipped": True, "reason": "warmup_prompt_empty"}
    if provider == "ollama" or endpoint.rstrip("/").endswith(":11434/v1"):
        return ollama_generate(endpoint, route_model, prompt=prompt, keep_alive=keep_alive, timeout=timeout)
    payload = {
        "model": route_model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 16,
        "stream": False,
    }
    if extra_params:
        payload.update(extra_params)
    try:
        req = urllib.request.Request(
            endpoint.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "ignore")
            return {"ok": 200 <= r.status < 300, "status": r.status, "body_preview": body[:1000]}
    except Exception as exc:  # noqa: BLE001 - operator diagnostics
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def ensure_ready(record: dict[str, Any], policy: Policy) -> dict[str, Any]:
    if record.get("healthy") and record.get("loaded") and record.get("state") == "ready":
        return {"ok": True, "stage": "already_ready"}
    steps: dict[str, Any] = {}
    if is_ollama_record(record):
        steps["load"] = ollama_generate(record["endpoint"], record["route_model"], prompt="", keep_alive=policy.ollama_keep_alive, timeout=policy.load_timeout_seconds)
    else:
        if not policy.load_command:
            return {"ok": False, "stage": "load", "reason": "no_load_command_configured"}
        steps["load"] = load_model(policy)
    if not steps["load"].get("ok"):
        return {"ok": False, "stage": "load", "steps": steps}
    steps["health"] = wait_until_healthy(record["endpoint"], record["route_model"], policy.health_timeout_seconds, provider=record.get("provider"))
    if not steps["health"].get("ok"):
        return {"ok": False, "stage": "health", "steps": steps}
    steps["warmup"] = warm_model(
        record["endpoint"],
        record["route_model"],
        policy.warmup_prompt,
        timeout=policy.warmup_timeout_seconds,
        provider=record.get("provider"),
        keep_alive=policy.ollama_keep_alive,
        extra_params=policy.warmup_params,
    )
    if not steps["warmup"].get("ok"):
        return {"ok": False, "stage": "warmup", "steps": steps}
    return {"ok": True, "stage": "ready", "steps": steps}


def ensure_ready_in_scope(store: Any, record: dict[str, Any], policy: Policy) -> dict[str, Any]:
    if not is_ollama_record(record) and not policy.load_command:
        return ensure_ready(record, policy)
    scope = prepare_load_scope(store, store.load_catalog(), record, policy)
    if not scope.get("ok"):
        return {"ok": False, "stage": "exclusive_scope", "scope": scope}
    try:
        result = ensure_ready(record, policy)
    except Exception as exc:  # noqa: BLE001 - preserve scope state on operator command failures
        result = {
            "ok": False,
            "stage": "load_exception",
            "reason": f"{type(exc).__name__}: {exc}"[:1000],
        }
    result["exclusive_scope"] = scope
    if result.get("ok"):
        return result

    reconciliation: list[dict[str, Any]] = []
    for peer in scope.get("previous_peers", []):
        probe = health_check(
            str(peer.get("endpoint") or ""),
            str(peer.get("route_model") or ""),
            timeout=min(5.0, float(policy.health_timeout_seconds)),
            provider=peer.get("provider"),
        )
        peer_id = str(peer.get("model_id") or "")
        if probe.get("ok"):
            store.update_model_payload(peer_id, healthy=True, loaded=True, state="ready", error=None, last_probe=probe)
        else:
            store.update_model_payload(peer_id, healthy=False, loaded=False, state="cold", last_probe=probe)
        reconciliation.append({"model_id": peer_id, "restored_ready": bool(probe.get("ok")), "probe": probe})
    result["exclusive_scope_reconciliation"] = reconciliation
    return result
