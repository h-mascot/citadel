#!/usr/bin/env python3
"""Run one llama-server instance behind a lifetime-exclusive model lease."""

from __future__ import annotations

import argparse
import ctypes
import datetime as _datetime
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any


PRELAUNCH_EXIT = 64
SHUTDOWN_TIMEOUT_SECONDS = 2.0


class PrelaunchError(Exception):
    pass


class LeaseBusy(PrelaunchError):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        print(json.dumps({"error": "invalid_arguments", "message": message}, separators=(",", ":")), file=sys.stderr)
        raise SystemExit(PRELAUNCH_EXIT)


def _utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _error_text(exc: BaseException) -> str:
    message = str(exc).strip().replace("\n", " ")
    return f"{type(exc).__name__}: {message}"[:300]


def _emit_error(kind: str, exc: BaseException | str) -> None:
    message = exc if isinstance(exc, str) else _error_text(exc)
    print(json.dumps({"error": kind, "message": message}, separators=(",", ":")), file=sys.stderr)


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _read_active_receipt(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        raise PrelaunchError("active receipt cleanup failed") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("lease_id"), str) or not payload["lease_id"]:
        raise PrelaunchError("active receipt cleanup failed")
    return payload


def _clear_stale_active(path: Path) -> None:
    if _read_active_receipt(path) is not None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _remove_active_if_owned(path: Path, lease_id: str) -> None:
    payload = _read_active_receipt(path)
    if payload is None:
        return
    if payload.get("lease_id") != lease_id:
        raise PrelaunchError("active receipt cleanup failed")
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


def _clone_open_file(source_fd: int, pin_path: Path) -> None:
    directory_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    directory_fd = os.open(pin_path.parent, directory_flags)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            clone = libc.fclonefileat
        except AttributeError as exc:
            raise PrelaunchError("model snapshot creation requires fclonefileat") from exc
        clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
        clone.restype = ctypes.c_int
        if clone(source_fd, directory_fd, os.fsencode(pin_path.name), 0) != 0:
            error_number = ctypes.get_errno()
            raise PrelaunchError(f"model snapshot creation failed: {os.strerror(error_number)}")
    finally:
        os.close(directory_fd)


def _validate_artifact(args: argparse.Namespace, state_dir: Path, lease_id: str) -> tuple[dict[str, Any], Any, Path]:
    model_path = Path(args.model_path).expanduser()
    if not model_path.is_absolute():
        raise PrelaunchError("model-path must be absolute")
    if args.expected_bytes < 0:
        raise PrelaunchError("expected-bytes must be nonnegative")
    expected_sha = args.expected_sha256.lower()
    if len(expected_sha) != 64 or any(char not in "0123456789abcdef" for char in expected_sha):
        raise PrelaunchError("expected-sha256 must be a SHA-256 hex digest")

    open_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    try:
        source_fd = os.open(model_path, open_flags)
    except (OSError, ValueError) as exc:
        raise PrelaunchError("model-path must be an existing regular file") from exc
    source_stream = os.fdopen(source_fd, "rb")
    try:
        source_stat = os.fstat(source_stream.fileno())
        if not stat.S_ISREG(source_stat.st_mode):
            raise PrelaunchError("model-path must be an existing regular file")
        fcntl.flock(source_stream.fileno(), fcntl.LOCK_SH)
        actual_bytes = source_stat.st_size
        if actual_bytes != args.expected_bytes:
            raise PrelaunchError("model byte count does not match expected-bytes")
        pin_path = state_dir / f".{args.lease_name}.{lease_id}.model.pin"
        try:
            _clone_open_file(source_stream.fileno(), pin_path)
        except (OSError, ValueError) as exc:
            raise PrelaunchError("model pin creation failed") from exc
        pin_stream: Any | None = None
        try:
            pin_fd = os.open(pin_path, open_flags)
            pin_stream = os.fdopen(pin_fd, "rb")
            pin_stat = os.fstat(pin_stream.fileno())
            if not stat.S_ISREG(pin_stat.st_mode) or pin_stat.st_size != source_stat.st_size:
                raise PrelaunchError("model pin does not match hashed model")
            if (pin_stat.st_dev, pin_stat.st_ino) == (source_stat.st_dev, source_stat.st_ino):
                raise PrelaunchError("model pin must be a separate copy-on-write snapshot")
            os.fchmod(pin_stream.fileno(), 0o400)
            digest = hashlib.sha256()
            try:
                fcntl.fcntl(pin_stream.fileno(), fcntl.F_NOCACHE, 1)
            except (AttributeError, OSError, ValueError):
                pass
            for block in iter(lambda: pin_stream.read(1024 * 1024), b""):
                digest.update(block)
            actual_sha = digest.hexdigest()
            if actual_sha != expected_sha:
                raise PrelaunchError("model SHA-256 does not match expected-sha256")
            final_stat = os.fstat(pin_stream.fileno())
            if (final_stat.st_dev, final_stat.st_ino, final_stat.st_size) != (
                pin_stat.st_dev,
                pin_stat.st_ino,
                pin_stat.st_size,
            ):
                raise PrelaunchError("model snapshot changed while being hashed")
            source_stream.close()
        except BaseException:
            if pin_stream is not None:
                pin_stream.close()
            try:
                pin_path.unlink()
            except FileNotFoundError:
                pass
            raise
        return {
            "path": str(pin_path),
            "source_path": str(model_path),
            "expected_bytes": args.expected_bytes,
            "actual_bytes": actual_bytes,
            "expected_sha256": expected_sha,
            "actual_sha256": actual_sha,
            "device": pin_stat.st_dev,
            "inode": pin_stat.st_ino,
            "source_device": source_stat.st_dev,
            "source_inode": source_stat.st_ino,
        }, pin_stream, pin_path
    except BaseException:
        source_stream.close()
        raise


def _clear_stale_pins(state_dir: Path, lease_name: str) -> None:
    for pin_path in state_dir.glob(f".{lease_name}.*.model.pin"):
        try:
            pin_path.unlink()
        except FileNotFoundError:
            pass


def _validate_server(server_bin: str) -> str:
    path = Path(server_bin).expanduser()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise PrelaunchError("server-bin must be an executable regular file")
    return str(path)


def _validate_min_free_gb(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise PrelaunchError("min-free-gb must be finite and nonnegative")
    return value


def _status_gate(status_url: str, min_free_gb: float, api_key_env: str) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    api_key = os.environ.get(api_key_env, "") if api_key_env else ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(status_url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:
            if getattr(response, "status", response.getcode()) != 200:
                raise PrelaunchError("status endpoint did not return HTTP 200")
            payload = json.loads(response.read().decode("utf-8"))
    except PrelaunchError:
        raise
    except (OSError, urllib.error.URLError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise PrelaunchError("status endpoint unavailable or malformed") from exc
    if not isinstance(payload, dict):
        raise PrelaunchError("status response must be a JSON object")
    memory = payload.get("memory")
    free_gb = memory.get("free_gb") if isinstance(memory, dict) else None
    if isinstance(free_gb, bool) or not isinstance(free_gb, (int, float)) or not math.isfinite(float(free_gb)):
        raise PrelaunchError("status memory.free_gb must be numeric")
    if float(free_gb) < min_free_gb:
        raise PrelaunchError("insufficient free memory")
    if "active_lease" not in payload or payload["active_lease"] is not None:
        raise PrelaunchError("another active lease is reported")
    return {
        "status_url": status_url,
        "min_free_gb": min_free_gb,
        "observed_free_gb": float(free_gb),
        "active_lease": None,
        "authenticated": bool(api_key),
        "checked_at": _utc_now(),
    }


def _server_argv(args: argparse.Namespace, server_bin: str, model_path: str) -> list[str]:
    argv = [
        server_bin,
        "--model",
        model_path,
        "--alias",
        args.model_id,
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--ctx-size",
        "8192",
        "--parallel",
        "1",
        "--n-gpu-layers",
        "99",
        "--flash-attn",
        "on",
        "--seed",
        "42",
        "--temp",
        "0",
        "--offline",
        "--no-webui",
        "--metrics",
        "--perf",
        "--chat-template-kwargs",
        '{"enable_thinking":false}',
    ]
    if args.draft_mtp:
        argv.extend(["--spec-type", "draft-mtp"])
    return argv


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


def _stop_child(child: subprocess.Popen[bytes]) -> int | None:
    if child.poll() is not None:
        return child.returncode
    try:
        child.terminate()
    except ProcessLookupError:
        return child.poll()
    try:
        return child.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            child.kill()
        except ProcessLookupError:
            pass
        return child.wait()


def _install_signal_handlers(child_ref: dict[str, subprocess.Popen[bytes] | None], signal_state: dict[str, int | None]) -> dict[int, Any]:
    previous: dict[int, Any] = {}

    def forward(signum: int, _frame: Any) -> None:
        signal_state["received"] = signum
        child = child_ref["child"]
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, forward)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _release_receipt(
    last_path: Path,
    lease_id: str,
    child_rc: int | None,
    error: str | None,
    released_at: str,
) -> None:
    _atomic_json_write(
        last_path,
        {
            "schema_version": 1,
            "lease_id": lease_id,
            "state": "released" if child_rc == 0 and error is None else "failed",
            "child_return_code": child_rc,
            "error": error,
            "released_at": released_at,
        },
    )


def run(args: argparse.Namespace) -> int:
    args.host = _validate_loopback_host(args.host)
    args.lease_name = _validate_lease_name(args.lease_name)
    args.min_free_gb = _validate_min_free_gb(args.min_free_gb)
    if args.port < 1 or args.port > 65535:
        raise PrelaunchError("port must be between 1 and 65535")
    state_dir = Path(args.state_dir).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)
    lock_path = state_dir / f"{args.lease_name}.lock"
    active_path = state_dir / f"{args.lease_name}.active.json"
    last_path = state_dir / f"{args.lease_name}.last.json"
    lease_id = uuid.uuid4().hex
    child_ref: dict[str, subprocess.Popen[bytes] | None] = {"child": None}
    signal_state: dict[str, int | None] = {"received": None}
    previous_handlers: dict[int, Any] = {}
    lock_stream = lock_path.open("a+")
    acquired = False
    active_written = False
    child_rc: int | None = None
    error: str | None = None
    fatal_error: str | None = None
    source_stream: Any | None = None
    pin_path: Path | None = None
    try:
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LeaseBusy("lease is busy") from exc
        acquired = True
        _clear_stale_active(active_path)
        _clear_stale_pins(state_dir, args.lease_name)
        previous_handlers = _install_signal_handlers(child_ref, signal_state)
        artifact, source_stream, pin_path = _validate_artifact(args, state_dir, lease_id)
        server_bin = _validate_server(args.server_bin)
        ram_gate = _status_gate(args.status_url, args.min_free_gb, args.status_api_key_env)
        if signal_state["received"] is not None:
            raise PrelaunchError("termination requested before launch")
        argv = _server_argv(args, server_bin, artifact["path"])
        child = subprocess.Popen(argv, shell=False, close_fds=True, pass_fds=(lock_stream.fileno(),))
        child_ref["child"] = child
        active_payload = {
            "schema_version": 1,
            "lease_id": lease_id,
            "holder": f"{socket.gethostname()}:{os.getpid()}",
            "model_id": args.model_id,
            "model_path": artifact["path"],
            "artifact": artifact,
            "wrapper_pid": os.getpid(),
            "child_pid": child.pid,
            "host": args.host,
            "port": args.port,
            "ram_gate": ram_gate,
            "draft_mtp": bool(args.draft_mtp),
            "acquired_at": _utc_now(),
            "state": "active",
        }
        _atomic_json_write(active_path, active_payload)
        active_written = True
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
        if acquired:
            try:
                if active_written:
                    _remove_active_if_owned(active_path, lease_id)
            except BaseException as exc:
                cleanup_error = _error_text(exc)
                if error is None:
                    error = cleanup_error
                if fatal_error is None:
                    fatal_error = cleanup_error
            try:
                _release_receipt(last_path, lease_id, child_rc, error, _utc_now())
            except BaseException as exc:
                receipt_error = _error_text(exc)
                if error is None:
                    error = receipt_error
                if fatal_error is None:
                    fatal_error = receipt_error
            if pin_path is not None:
                try:
                    pin_path.unlink()
                except FileNotFoundError:
                    pass
                except BaseException as exc:
                    pin_error = _error_text(exc)
                    if error is None:
                        error = pin_error
                    if fatal_error is None:
                        fatal_error = pin_error
            if source_stream is not None:
                try:
                    source_stream.close()
                except BaseException as exc:
                    source_error = _error_text(exc)
                    if error is None:
                        error = source_error
                    if fatal_error is None:
                        fatal_error = source_error
            if previous_handlers:
                _restore_signal_handlers(previous_handlers)
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
        lock_stream.close()
    if fatal_error is not None:
        raise PrelaunchError(fatal_error)
    return child_rc if child_rc is not None and child_rc >= 0 else 128 + abs(child_rc or 1)


def _parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(description=__doc__)
    parser.add_argument("--lease-name", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--expected-bytes", required=True, type=int)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--min-free-gb", required=True, type=float)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=18090, type=int)
    parser.add_argument("--server-bin", default="/opt/homebrew/bin/llama-server")
    parser.add_argument("--state-dir", default="~/.citadel/leases")
    parser.add_argument("--status-url", default="http://100.104.229.62:18100/admin/status")
    parser.add_argument("--status-api-key-env", default="CITADEL_ADMIN_API_KEY")
    parser.add_argument("--draft-mtp", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return run(args)
    except LeaseBusy as exc:
        _emit_error("lease_busy", exc)
        return PRELAUNCH_EXIT
    except PrelaunchError as exc:
        _emit_error("prelaunch_failed", exc)
        return PRELAUNCH_EXIT
    except OSError as exc:
        _emit_error("prelaunch_failed", exc)
        return PRELAUNCH_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
