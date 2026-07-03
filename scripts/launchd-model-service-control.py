#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any


LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"


def run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)


def gui_domain() -> str:
    return f"gui/{os.getuid()}"


def launchctl_print(label: str) -> dict[str, Any]:
    proc = run(["/bin/launchctl", "print", f"{gui_domain()}/{label}"])
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout_tail": proc.stdout[-4000:],
        "stderr_tail": proc.stderr[-4000:],
    }


def plist_path(label: str) -> Path:
    return LAUNCH_AGENTS / f"{label}.plist"


def plist_program_arguments(label: str) -> list[str]:
    path = plist_path(label)
    with path.open("rb") as f:
        data = plistlib.load(f)
    args = data.get("ProgramArguments") or []
    return [str(arg) for arg in args]


def expected_port_from_plist(label: str) -> int | None:
    args = plist_program_arguments(label)
    for idx, arg in enumerate(args):
        if arg == "--port" and idx + 1 < len(args):
            try:
                return int(args[idx + 1])
            except ValueError:
                return None
    return None


def endpoint_healthy(endpoint: str, route_model: str, timeout: float = 5.0) -> dict[str, Any]:
    try:
        req = urllib.request.Request(endpoint.rstrip("/") + "/models", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
        ids: list[str] = []
        data = payload.get("data", payload.get("models", []))
        if isinstance(data, list):
            for item in data:
                if isinstance(item, str):
                    ids.append(item)
                elif isinstance(item, dict):
                    mid = item.get("id") or item.get("name") or item.get("model")
                    if mid:
                        ids.append(str(mid))
        route_ok = route_model in set(ids)
        if not route_ok:
            route_ok = any(_model_alias_match(route_model, mid) for mid in ids)
        return {"ok": route_ok, "models": ids, "status": getattr(r, "status", 200)}
    except Exception as exc:  # noqa: BLE001 - operator-facing script
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _model_alias_match(expected: str, discovered: str) -> bool:
    expected_name = str(expected).rstrip("/").rsplit("/", 1)[-1]
    discovered_name = str(discovered).rstrip("/").rsplit("/", 1)[-1]
    if expected_name == discovered_name:
        return True
    # Some MLX servers list local snapshot/cache paths while callers route by
    # repo id. Treat matching final repo/model names as a health signal, not a
    # catalog rewrite.
    return bool(expected_name and discovered_name and expected_name in discovered_name)


def wait_healthy(endpoint: str, route_model: str, timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {"ok": False, "error": "not_checked"}
    while time.time() <= deadline:
        last = endpoint_healthy(endpoint, route_model, timeout=min(5.0, max(0.5, deadline - time.time())))
        if last.get("ok"):
            return {"ok": True, "health": last}
        time.sleep(0.5)
    return {"ok": False, "reason": "health_timeout", "last_health": last}


def wait_unhealthy(endpoint: str, route_model: str, timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {"ok": True, "error": "not_checked"}
    while time.time() <= deadline:
        last = endpoint_healthy(endpoint, route_model, timeout=min(5.0, max(0.5, deadline - time.time())))
        if not last.get("ok"):
            return {"ok": True, "health": last}
        time.sleep(0.5)
    return {"ok": False, "reason": "endpoint_still_healthy", "last_health": last}


def port_listener_pids(port: int) -> list[int]:
    proc = run(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"])
    pids: list[int] = []
    for line in proc.stdout.splitlines():
        try:
            pids.append(int(line.strip()))
        except ValueError:
            pass
    return pids


def action_load(args: argparse.Namespace) -> dict[str, Any]:
    before = launchctl_print(args.label)
    bootstrap: dict[str, Any] | None = None
    if not before.get("ok"):
        bootstrap_proc = run(["/bin/launchctl", "bootstrap", gui_domain(), str(plist_path(args.label))], timeout=args.command_timeout)
        bootstrap = {"returncode": bootstrap_proc.returncode, "stdout_tail": bootstrap_proc.stdout[-2000:], "stderr_tail": bootstrap_proc.stderr[-2000:]}
    proc = run(["/bin/launchctl", "kickstart", "-k", f"{gui_domain()}/{args.label}"], timeout=args.command_timeout)
    health = wait_healthy(args.endpoint, args.model, args.timeout)
    return {
        "ok": (bootstrap is None or bootstrap["returncode"] == 0) and proc.returncode == 0 and bool(health.get("ok")),
        "action": "load",
        "label": args.label,
        "before": before,
        "bootstrap": bootstrap,
        "kickstart": {"returncode": proc.returncode, "stdout_tail": proc.stdout[-2000:], "stderr_tail": proc.stderr[-2000:]},
        "health": health,
        "after": launchctl_print(args.label),
    }


def action_unload(args: argparse.Namespace) -> dict[str, Any]:
    before = launchctl_print(args.label)
    proc = run(["/bin/launchctl", "bootout", gui_domain(), str(plist_path(args.label))], timeout=args.command_timeout)
    health = wait_unhealthy(args.endpoint, args.model, args.timeout)
    port = args.port if args.port is not None else expected_port_from_plist(args.label)
    listeners = port_listener_pids(port) if port is not None else []
    after = launchctl_print(args.label)
    endpoint_stopped = bool(health.get("ok")) and not listeners
    command_ok = proc.returncode == 0 or endpoint_stopped
    return {
        "ok": command_ok and endpoint_stopped,
        "action": "unload",
        "label": args.label,
        "before": before,
        "command": {"returncode": proc.returncode, "stdout_tail": proc.stdout[-2000:], "stderr_tail": proc.stderr[-2000:]},
        "health": health,
        "port": port,
        "listeners_after": listeners,
        "after": after,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Load/unload a known macOS LaunchAgent-backed local model endpoint.")
    parser.add_argument("action", choices=["load", "unload"])
    parser.add_argument("--label", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--port", type=int)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--command-timeout", type=float, default=30.0)
    args = parser.parse_args()
    result = action_load(args) if args.action == "load" else action_unload(args)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
