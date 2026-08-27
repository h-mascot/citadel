#!/usr/bin/env python3
"""Run one rapid-mlx server behind a Citadel/launchd lifetime lease.

This is for Enterprise local model control: even one-off benchmark models are
served by launchd and loaded/unloaded through Citadel policy commands instead of
ad-hoc foreground/background shells.
"""
from __future__ import annotations

import argparse
import datetime as _datetime
import fcntl
import ipaddress
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PRELAUNCH_EXIT = 64
SHUTDOWN_TIMEOUT_SECONDS = 20.0


class PrelaunchError(Exception):
    pass


class LeaseBusy(PrelaunchError):
    pass


def _utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _error_text(exc: BaseException) -> str:
    message = str(exc).strip().replace("\n", " ")
    return f"{type(exc).__name__}: {message}"[:500]


def _emit_error(kind: str, exc: BaseException | str) -> None:
    message = exc if isinstance(exc, str) else _error_text(exc)
    print(json.dumps({"error": kind, "message": message}, separators=(",", ":")), file=sys.stderr)


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.is_symlink():
        raise PrelaunchError("receipt path must not be a symlink")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            raise PrelaunchError("receipt must not be a symlink")
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except FileNotFoundError:
        return None
    except PrelaunchError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise PrelaunchError("receipt is malformed") from exc
    return payload if isinstance(payload, dict) else None


def _pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _port_listener_pids(port: int) -> list[int]:
    proc = subprocess.run(
        ["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        text=True,
        capture_output=True,
        check=False,
    )
    out: list[int] = []
    for line in proc.stdout.splitlines():
        try:
            out.append(int(line.strip()))
        except ValueError:
            pass
    return out


def _clear_stale_active(path: Path, port: int) -> None:
    payload = _read_json(path)
    if payload is None:
        return
    child_pid = payload.get("child_pid")
    if isinstance(child_pid, int) and child_pid in _port_listener_pids(port) and _pid_running(child_pid):
        raise LeaseBusy(f"active receipt points at live listener pid {child_pid}")
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _remove_active_if_owned(path: Path, lease_id: str) -> None:
    payload = _read_json(path)
    if payload is None:
        return
    if payload.get("lease_id") != lease_id:
        raise PrelaunchError("active receipt is owned by another lease")
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _validate_loopback_host(host: str) -> str:
    if host == "localhost":
        return host
    try:
        if ipaddress.ip_address(host).is_loopback:
            return host
    except ValueError:
        pass
    raise PrelaunchError("host must be loopback-only")


def _validate_lease_name(lease_name: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", lease_name) is None:
        raise PrelaunchError("lease-name must contain only ASCII letters, digits, dot, underscore, or hyphen")
    return lease_name


def _validate_model_id(model_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,191}", model_id) is None:
        raise PrelaunchError("model-id contains unsupported characters")
    return model_id


def _validate_state_dir(value: str) -> Path:
    path = Path(value).expanduser()
    if path.exists() and path.is_symlink():
        raise PrelaunchError("state-dir must not be a symlink")
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    if not path.is_dir() or path.is_symlink():
        raise PrelaunchError("state-dir must be a directory")
    return path


def _validate_model_dir(value: str) -> dict[str, Any]:
    path = Path(value).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise PrelaunchError("model-dir must be an existing absolute directory, not a symlink")
    required = ["config.json", "tokenizer_config.json"]
    missing = [name for name in required if not (path / name).is_file()]
    if missing:
        raise PrelaunchError(f"model-dir missing required files: {', '.join(missing)}")
    files = [p for p in path.iterdir() if p.is_file() and not p.name.startswith(".")]
    total_bytes = sum(p.stat().st_size for p in files)
    return {"model_dir": str(path), "file_count": len(files), "total_bytes": total_bytes}


def _validate_server_bin(value: str) -> str:
    path = Path(value).expanduser()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise PrelaunchError("server-bin must be an executable file")
    return str(path)


def _validate_min_free_gb(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise PrelaunchError("min-free-gb must be finite and nonnegative")
    return value


def _memory_gate(min_free_gb: float) -> dict[str, Any]:
    vm = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, check=False)
    pages_free = pages_inactive = pages_purgeable = pages_speculative = 0
    page_size = 16384
    m = subprocess.run(["/usr/sbin/sysctl", "hw.pagesize"], capture_output=True, text=True, check=False)
    try:
        page_size = int(m.stdout.split()[-1])
    except (IndexError, ValueError):
        pass
    for line in vm.stdout.splitlines():
        if "Pages free" in line:
            pages_free = int(line.split()[-1].rstrip("."))
        elif "Pages inactive" in line:
            pages_inactive = int(line.split()[-1].rstrip("."))
        elif "Pages purgeable" in line:
            pages_purgeable = int(line.split()[-1].rstrip("."))
        elif "Pages speculative" in line:
            pages_speculative = int(line.split()[-1].rstrip("."))
    free_gb = (pages_free + pages_inactive + pages_purgeable + pages_speculative) * page_size / 1e9
    if free_gb < min_free_gb:
        raise PrelaunchError(f"insufficient free memory: {free_gb:.1f}GB < {min_free_gb}GB")
    return {"observed_free_gb": round(free_gb, 2), "min_free_gb": min_free_gb, "checked_at": _utc_now()}


def _server_argv(args: argparse.Namespace, server_bin: str) -> list[str]:
    argv = [
        server_bin,
        "serve",
        args.model_dir,
        "--served-model-name",
        args.model_id,
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--max-tokens",
        str(args.max_tokens),
        "--default-temperature",
        str(args.default_temperature),
        "--default-top-p",
        str(args.default_top_p),
        "--reasoning-parser",
        args.reasoning_parser,
        "--tool-call-parser",
        args.tool_call_parser,
        "--log-level",
        args.log_level,
    ]
    if args.no_thinking:
        argv.append("--no-thinking")
    if args.enable_auto_tool_choice:
        argv.append("--enable-auto-tool-choice")
    return argv


def _signal_child_group(child: subprocess.Popen[bytes], signum: int) -> None:
    try:
        os.killpg(os.getpgid(child.pid), signum)
    except ProcessLookupError:
        pass


def _stop_child(child: subprocess.Popen[bytes]) -> int | None:
    if child.poll() is not None:
        return child.returncode
    _signal_child_group(child, signal.SIGTERM)
    try:
        return child.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _signal_child_group(child, signal.SIGKILL)
        return child.wait()


def _forwarding_wait(child: subprocess.Popen[bytes], signal_state: dict[str, int | None]) -> int:
    deadline: float | None = None
    kill_sent = False
    while True:
        try:
            return child.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            if signal_state["received"] is not None and deadline is None:
                deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS
            if deadline is not None and time.monotonic() >= deadline and not kill_sent:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                kill_sent = True


def _install_signal_handlers(child_ref: dict[str, subprocess.Popen[bytes] | None], signal_state: dict[str, int | None]) -> dict[int, Any]:
    previous: dict[int, Any] = {}

    def forward(signum: int, _frame: Any) -> None:
        signal_state["received"] = signum
        if signal_state.get("forwarded") is None:
            signal_state["forwarded"] = signum
        child = child_ref["child"]
        if child is not None and child.poll() is None:
            _signal_child_group(child, signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, forward)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _controlled_shutdown(signum: int | None, child_rc: int | None, fatal_error: str | None) -> bool:
    if signum not in (signal.SIGTERM, signal.SIGINT) or fatal_error is not None:
        return False
    return child_rc in (0, -signal.SIGTERM, -signal.SIGINT, 143, 130)


def _release_receipt(path: Path, payload: dict[str, Any]) -> None:
    _atomic_json_write(path, payload)


def run(args: argparse.Namespace) -> int:
    args.host = _validate_loopback_host(args.host)
    args.lease_name = _validate_lease_name(args.lease_name)
    args.model_id = _validate_model_id(args.model_id)
    args.min_free_gb = _validate_min_free_gb(args.min_free_gb)
    if args.port < 1 or args.port > 65535:
        raise PrelaunchError("port must be between 1 and 65535")
    state_dir = _validate_state_dir(args.state_dir)
    model_artifact = _validate_model_dir(args.model_dir)
    server_bin = _validate_server_bin(args.server_bin)
    if args.verify_only:
        print(json.dumps({"ok": True, "model": model_artifact, "server_bin": server_bin}, indent=2))
        return 0

    lock_path = state_dir / f"{args.lease_name}.lock"
    active_path = state_dir / f"{args.lease_name}.active.json"
    last_path = state_dir / f"{args.lease_name}.last.json"
    lease_id = os.urandom(16).hex()
    wrapper_started_at = _utc_now()
    child_ref: dict[str, subprocess.Popen[bytes] | None] = {"child": None}
    signal_state: dict[str, int | None] = {"received": None, "forwarded": None}
    previous_handlers: dict[int, Any] = {}
    child_rc: int | None = None
    error: str | None = None
    fatal_error: str | None = None
    active_written = False
    lock_stream = lock_path.open("a+")
    try:
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LeaseBusy("lease is busy") from exc
        _clear_stale_active(active_path, args.port)
        listeners = _port_listener_pids(args.port)
        if listeners:
            raise PrelaunchError(f"port {args.port} already has listeners: {listeners}")
        previous_handlers = _install_signal_handlers(child_ref, signal_state)
        ram_gate = _memory_gate(args.min_free_gb)
        if signal_state["received"] is not None:
            raise PrelaunchError("termination requested before launch")
        argv = _server_argv(args, server_bin)
        starting_payload = {
            "schema_version": 1,
            "lease_id": lease_id,
            "lease_name": args.lease_name,
            "holder": f"{socket.gethostname()}:{os.getpid()}",
            "model_id": args.model_id,
            "model": model_artifact,
            "wrapper_pid": os.getpid(),
            "wrapper_started_at": wrapper_started_at,
            "child_pid": None,
            "child_started_at": None,
            "host": args.host,
            "port": args.port,
            "ram_gate": ram_gate,
            "planned_argv": argv,
            "state": "starting",
            "acquired_at": _utc_now(),
        }
        _atomic_json_write(active_path, starting_payload)
        active_written = True
        child = subprocess.Popen(argv, shell=False, close_fds=True, start_new_session=True)
        child_ref["child"] = child
        active_payload = dict(starting_payload)
        active_payload.update({"child_pid": child.pid, "child_started_at": _utc_now(), "state": "active"})
        _atomic_json_write(active_path, active_payload)
        child_rc = _forwarding_wait(child, signal_state)
        if child_rc != 0:
            error = f"child exited with code {child_rc}"
    except LeaseBusy:
        raise
    except BaseException as exc:
        error = _error_text(exc)
        fatal_error = error
        if child_ref["child"] is not None:
            child_rc = _stop_child(child_ref["child"])
    finally:
        try:
            if active_written:
                _remove_active_if_owned(active_path, lease_id)
        except BaseException as exc:
            cleanup_error = _error_text(exc)
            if error is None:
                error = cleanup_error
            if fatal_error is None:
                fatal_error = cleanup_error
        controlled = _controlled_shutdown(signal_state.get("forwarded"), child_rc, fatal_error)
        try:
            _release_receipt(last_path, {
                "schema_version": 1,
                "lease_id": lease_id,
                "lease_name": args.lease_name,
                "model_id": args.model_id,
                "released_at": _utc_now(),
                "child_rc": child_rc,
                "error": None if controlled else error,
                "shutdown_signal": signal_state.get("forwarded"),
                "controlled_shutdown": controlled,
                "state": "released" if controlled or fatal_error is None else "failed",
            })
        except BaseException as exc:
            if fatal_error is None:
                fatal_error = _error_text(exc)
        if previous_handlers:
            _restore_signal_handlers(previous_handlers)
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
        finally:
            lock_stream.close()
    if fatal_error is not None:
        raise PrelaunchError(fatal_error)
    if _controlled_shutdown(signal_state.get("forwarded"), child_rc, fatal_error):
        return 0
    return child_rc if child_rc is not None and child_rc >= 0 else 128 + abs(child_rc or 1)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--lease-name", required=True)
    p.add_argument("--model-id", required=True)
    p.add_argument("--model-dir", required=True)
    p.add_argument("--server-bin", default="/Users/enterprise/.local/bin/rapid-mlx")
    p.add_argument("--state-dir", default="/Users/enterprise/.citadel/leases")
    p.add_argument("--min-free-gb", type=float, default=0.0)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--max-tokens", type=int, default=16000)
    p.add_argument("--default-temperature", default="0.2")
    p.add_argument("--default-top-p", default="0.95")
    p.add_argument("--reasoning-parser", default="qwen3")
    p.add_argument("--tool-call-parser", default="qwen3_coder_xml")
    p.add_argument("--no-thinking", action="store_true", default=True)
    p.add_argument(
        "--thinking",
        action="store_false",
        dest="no_thinking",
        help="Serve with the model's thinking template enabled; opt-out of the wrapper's default --no-thinking rapid-mlx flag.",
    )
    p.add_argument("--enable-auto-tool-choice", action="store_true", default=True)
    p.add_argument("--log-level", default="INFO")
    p.add_argument("--verify-only", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run(args)
    except LeaseBusy as exc:
        _emit_error("lease_busy", exc)
        return 75
    except PrelaunchError as exc:
        _emit_error("prelaunch_failed", exc)
        return PRELAUNCH_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
