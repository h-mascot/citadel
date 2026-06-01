from __future__ import annotations

import json
import subprocess
import urllib.request
from typing import Any

from .config import Policy


def run_command(command: list[str], timeout: int = 120) -> dict[str, Any]:
    if not command:
        return {"ok": False, "reason": "no_command_configured"}
    proc = subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-4000:],
    }


def load_model(policy: Policy) -> dict[str, Any]:
    return run_command(policy.load_command)


def unload_model(policy: Policy) -> dict[str, Any]:
    return run_command(policy.unload_command)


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
