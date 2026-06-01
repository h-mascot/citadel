from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from typing import Any

from .catalog import parse_models_payload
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


def load_model(policy: Policy) -> dict[str, Any]:
    return run_command(policy.load_command, timeout=policy.load_timeout_seconds)


def unload_model(policy: Policy) -> dict[str, Any]:
    return run_command(policy.unload_command, timeout=policy.unload_timeout_seconds)


def health_check(endpoint: str, route_model: str, timeout: float = 5.0) -> dict[str, Any]:
    try:
        req = urllib.request.Request(endpoint.rstrip("/") + "/models", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8", "ignore"))
        models = parse_models_payload(payload)
        return {"ok": route_model in models, "models": models, "status": getattr(r, "status", 200)}
    except Exception as exc:  # noqa: BLE001 - operator diagnostics
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def wait_until_healthy(endpoint: str, route_model: str, timeout: int) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {"ok": False, "reason": "not_checked"}
    while time.time() <= deadline:
        last = health_check(endpoint, route_model, timeout=min(5.0, max(0.5, deadline - time.time())))
        if last.get("ok"):
            return {"ok": True, "health": last}
        time.sleep(0.5)
    return {"ok": False, "reason": "health_timeout", "timeout_seconds": timeout, "last_health": last}


def warm_model(endpoint: str, route_model: str, prompt: str = "Return OK", timeout: int = 120) -> dict[str, Any]:
    payload = {
        "model": route_model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 16,
        "stream": False,
    }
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
    if not policy.load_command:
        return {"ok": False, "stage": "load", "reason": "no_load_command_configured"}
    steps["load"] = load_model(policy)
    if not steps["load"].get("ok"):
        return {"ok": False, "stage": "load", "steps": steps}
    steps["health"] = wait_until_healthy(record["endpoint"], record["route_model"], policy.health_timeout_seconds)
    if not steps["health"].get("ok"):
        return {"ok": False, "stage": "health", "steps": steps}
    steps["warmup"] = warm_model(record["endpoint"], record["route_model"], policy.warmup_prompt, timeout=policy.warmup_timeout_seconds)
    if not steps["warmup"].get("ok"):
        return {"ok": False, "stage": "warmup", "steps": steps}
    return {"ok": True, "stage": "ready", "steps": steps}
