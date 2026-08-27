#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import plistlib
import signal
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


def expected_model_from_plist(label: str) -> str | None:
    args = plist_program_arguments(label)
    for flag in ("--model-id", "--model"):
        if flag in args and args.index(flag) + 1 < len(args):
            return args[args.index(flag) + 1]
    return None


def active_lease_receipt(label: str, port: int | None) -> dict[str, Any]:
    try:
        args = plist_program_arguments(label)
        required = {"--lease-name", "--model-id", "--state-dir"}
        if not required.issubset(args):
            return {"ok": False, "reason": "lease_metadata_missing"}
        lease_name = args[args.index("--lease-name") + 1]
        model_id = args[args.index("--model-id") + 1]
        state_dir = Path(args[args.index("--state-dir") + 1]).expanduser()
        receipt_path = state_dir / f"{lease_name}.active.json"
        with receipt_path.open("r", encoding="utf-8") as stream:
            receipt = json.load(stream)
        child_pid = int(receipt.get("child_pid"))
        receipt_port = int(receipt.get("port"))
        listeners = port_listener_pids(port if port is not None else receipt_port)
        ok = (
            receipt.get("state") == "active"
            and receipt.get("model_id") == model_id
            and (port is None or receipt_port == port)
            and child_pid in listeners
        )
        return {
            "ok": ok,
            "path": str(receipt_path),
            "model_id": model_id,
            "child_pid": child_pid,
            "port": receipt_port,
            "listener_pids": listeners,
        }
    except (OSError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError) as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:500]}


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
    # Some MLX servers list local snapshot/cache paths while callers route by
    # repo id. Match only the exact final repo/model name so a sibling or
    # attacker-controlled superset cannot satisfy the health gate.
    return bool(expected_name and discovered_name and expected_name == discovered_name)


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


def wait_port_closed(port: int, timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    listeners = port_listener_pids(port)
    while listeners and time.time() <= deadline:
        time.sleep(0.1)
        listeners = port_listener_pids(port)
    return {"ok": not listeners, "port": port, "listeners": listeners}


def terminate_port_listeners(port: int, timeout: float) -> dict[str, Any]:
    listeners = port_listener_pids(port)
    result: dict[str, Any] = {"port": port, "initial_listeners": listeners, "sigterm": [], "sigkill": []}
    for pid in listeners:
        try:
            os.kill(pid, signal.SIGTERM)
            result["sigterm"].append({"pid": pid, "ok": True})
        except ProcessLookupError:
            result["sigterm"].append({"pid": pid, "ok": True, "already_gone": True})
        except OSError as exc:
            result["sigterm"].append({"pid": pid, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    gate = wait_port_closed(port, min(timeout, 5.0))
    if not gate.get("ok"):
        for pid in gate.get("listeners", []):
            try:
                os.kill(pid, signal.SIGKILL)
                result["sigkill"].append({"pid": pid, "ok": True})
            except ProcessLookupError:
                result["sigkill"].append({"pid": pid, "ok": True, "already_gone": True})
            except OSError as exc:
                result["sigkill"].append({"pid": pid, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        gate = wait_port_closed(port, timeout)
    result["final_gate"] = gate
    result["ok"] = bool(gate.get("ok"))
    return result


def action_load(args: argparse.Namespace) -> dict[str, Any]:
    before = launchctl_print(args.label)
    initial_health = endpoint_healthy(args.endpoint, args.model)
    ownership = active_lease_receipt(args.label, args.port)
    if initial_health.get("ok") and before.get("ok") and ownership.get("ok"):
        return {
            "ok": True,
            "action": "load",
            "label": args.label,
            "before": before,
            "already_healthy": True,
            "health": initial_health,
            "ownership": ownership,
            "after": before,
        }

    exclusive: list[dict[str, Any]] = []
    for label in dict.fromkeys(args.exclusive_label):
        if label == args.label:
            continue
        sibling_before = launchctl_print(label)
        sibling: dict[str, Any] = {"label": label, "before": sibling_before}
        if sibling_before.get("ok"):
            proc = run(["/bin/launchctl", "bootout", gui_domain(), str(plist_path(label))], timeout=args.command_timeout)
            sibling["bootout"] = {
                "returncode": proc.returncode,
                "stdout_tail": proc.stdout[-2000:],
                "stderr_tail": proc.stderr[-2000:],
            }
        exclusive.append(sibling)

    port_gate: dict[str, Any] | None = None
    if args.exclusive_label:
        if args.port is None:
            return {
                "ok": False,
                "action": "load",
                "label": args.label,
                "reason": "exclusive_label_requires_port",
                "exclusive": exclusive,
            }
        port_gate = wait_port_closed(args.port, min(args.timeout, args.command_timeout))
        if not port_gate.get("ok"):
            return {
                "ok": False,
                "action": "load",
                "label": args.label,
                "reason": "exclusive_endpoint_still_listening",
                "exclusive": exclusive,
                "port_gate": port_gate,
            }

    before = launchctl_print(args.label)
    bootstrap: dict[str, Any] | None = None
    if not before.get("ok"):
        bootstrap_proc = run(["/bin/launchctl", "bootstrap", gui_domain(), str(plist_path(args.label))], timeout=args.command_timeout)
        bootstrap = {"returncode": bootstrap_proc.returncode, "stdout_tail": bootstrap_proc.stdout[-2000:], "stderr_tail": bootstrap_proc.stderr[-2000:]}
    proc = run(["/bin/launchctl", "kickstart", "-k", f"{gui_domain()}/{args.label}"], timeout=args.command_timeout)
    health = wait_healthy(args.endpoint, args.model, args.timeout)
    ok = (bootstrap is None or bootstrap["returncode"] == 0) and proc.returncode == 0 and bool(health.get("ok"))
    rollback: list[dict[str, Any]] = []
    if not ok:
        stop_target = run(["/bin/launchctl", "bootout", gui_domain(), str(plist_path(args.label))], timeout=args.command_timeout)
        target_port_gate = wait_port_closed(args.port, args.command_timeout) if args.port is not None else {"ok": True}
        for sibling in exclusive:
            if not sibling.get("before", {}).get("ok"):
                continue
            label = str(sibling["label"])
            model = expected_model_from_plist(label)
            restored: dict[str, Any] = {
                "label": label,
                "model": model,
                "target_bootout_returncode": stop_target.returncode,
                "target_port_gate": target_port_gate,
            }
            if not target_port_gate.get("ok") or not model:
                restored["ok"] = False
                restored["reason"] = "target_port_not_closed" if not target_port_gate.get("ok") else "sibling_model_unknown"
                rollback.append(restored)
                continue
            restore_bootstrap = run(["/bin/launchctl", "bootstrap", gui_domain(), str(plist_path(label))], timeout=args.command_timeout)
            restore_kickstart = run(["/bin/launchctl", "kickstart", "-k", f"{gui_domain()}/{label}"], timeout=args.command_timeout)
            restore_health = wait_healthy(args.endpoint, model, args.timeout)
            restored.update(
                {
                    "ok": restore_bootstrap.returncode == 0 and restore_kickstart.returncode == 0 and bool(restore_health.get("ok")),
                    "bootstrap_returncode": restore_bootstrap.returncode,
                    "kickstart_returncode": restore_kickstart.returncode,
                    "health": restore_health,
                }
            )
            rollback.append(restored)
            if restored["ok"]:
                break
    return {
        "ok": ok,
        "action": "load",
        "label": args.label,
        "before": before,
        "initial_health": initial_health,
        "initial_ownership": ownership,
        "exclusive": exclusive,
        "port_gate": port_gate,
        "bootstrap": bootstrap,
        "kickstart": {"returncode": proc.returncode, "stdout_tail": proc.stdout[-2000:], "stderr_tail": proc.stderr[-2000:]},
        "health": health,
        "rollback": rollback,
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
    orphan_kill: dict[str, Any] | None = None
    if (
        not endpoint_stopped
        and args.allow_orphan_port_kill
        and port is not None
        and listeners
        and health.get("reason") == "endpoint_still_healthy"
    ):
        orphan_kill = terminate_port_listeners(port, args.command_timeout)
        health = wait_unhealthy(args.endpoint, args.model, args.timeout)
        listeners = port_listener_pids(port)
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
        "orphan_kill": orphan_kill,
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
    parser.add_argument("--exclusive-label", action="append", default=[])
    parser.add_argument("--allow-orphan-port-kill", action="store_true")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--command-timeout", type=float, default=30.0)
    args = parser.parse_args()
    result = action_load(args) if args.action == "load" else action_unload(args)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
