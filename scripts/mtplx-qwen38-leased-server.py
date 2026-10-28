#!/usr/bin/env python3
"""Run the pinned Qwen3.8 MTPLX directory behind a Citadel lease.

The manifest is checked before the child is created.  Verification hashes each
file through an O_NOFOLLOW descriptor and checks the directory inventory,
sizes, and total bytes.  A directory cannot be atomically snapshot while the
server is starting, so a privileged actor that replaces a file after its hash
check could still create a TOCTOU race; the wrapper rejects symlinks and the
checked-in manifest makes that residual limitation explicit rather than
pretending the directory is immutable.
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import fcntl
import hashlib
import ipaddress
import json
import math
import os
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
# MTPLX 2.8.3's parent watchdog waits 5.0s after SIGTERM, then 0.5s after
# SIGINT, then 1.0s after SIGKILL.  The wrapper and launchd must outlive it.
MTPLX_2_8_3_TERMINATE_GRACE_SECONDS = 5.0
MTPLX_2_8_3_INTERRUPT_GRACE_SECONDS = 0.5
MTPLX_2_8_3_KILL_GRACE_SECONDS = 1.0
MTPLX_2_8_3_MAX_SHUTDOWN_SECONDS = (
    MTPLX_2_8_3_TERMINATE_GRACE_SECONDS
    + MTPLX_2_8_3_INTERRUPT_GRACE_SECONDS
    + MTPLX_2_8_3_KILL_GRACE_SECONDS
)
SHUTDOWN_TIMEOUT_SECONDS = 10.0
MANIFEST_SCHEMA_VERSION = 1
EXPECTED_REPOSITORY = "Youssofal/Qwen3.8-27B-MTPLX-Bare-Speed"
EXPECTED_REVISION = "645e6c1d87ce8660879296562c358647e721f3cd"
EXPECTED_MANIFEST_SHA256 = "f96876eaf6db7a77f2848b07216e8c9155a2d4de30233a834b64b8010339743a"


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
    if path.is_symlink():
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


def _read_active_receipt(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            raise PrelaunchError("active receipt must not be a symlink")
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except FileNotFoundError:
        return None
    except PrelaunchError:
        raise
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
    if not lease_name or lease_name in {".", ".."} or Path(lease_name).name != lease_name:
        raise PrelaunchError("lease-name must be a single path component")
    return lease_name


def _validate_absolute_path(value: str, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise PrelaunchError(f"{label} must be absolute")
    return path


def _validate_state_dir(value: str) -> Path:
    path = _validate_absolute_path(value, "state-dir")
    if path.exists() and path.is_symlink():
        raise PrelaunchError("state-dir must not be a symlink")
    try:
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    except OSError as exc:
        raise PrelaunchError("state-dir is not usable") from exc
    if not path.is_dir() or path.is_symlink():
        raise PrelaunchError("state-dir must be a directory")
    return path


def _validate_manifest_path(value: str) -> Path:
    path = _validate_absolute_path(value, "manifest")
    try:
        info = path.lstat()
    except OSError as exc:
        raise PrelaunchError("manifest must be an existing regular file") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise PrelaunchError("manifest must be an existing regular file")
    return path


def _validate_server(server_bin: str) -> str:
    path = _validate_absolute_path(server_bin, "server-bin")
    try:
        info = path.lstat()
    except OSError as exc:
        raise PrelaunchError("server-bin must be an executable regular file") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or not os.access(path, os.X_OK):
        raise PrelaunchError("server-bin must be an executable regular file")
    return str(path)


def _validate_min_free_gb(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise PrelaunchError("min-free-gb must be finite and nonnegative")
    return value


def _load_manifest(path: Path) -> dict[str, Any]:
    try:
        manifest_bytes = path.read_bytes()
        if hashlib.sha256(manifest_bytes).hexdigest() != EXPECTED_MANIFEST_SHA256:
            raise PrelaunchError("manifest SHA-256 does not match the pinned manifest")
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except PrelaunchError:
        raise
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise PrelaunchError("manifest is unavailable or malformed") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise PrelaunchError("manifest schema is unsupported")
    if manifest.get("repository") != EXPECTED_REPOSITORY or manifest.get("revision") != EXPECTED_REVISION:
        raise PrelaunchError("manifest provenance does not match the pinned model")
    files = manifest.get("files")
    if not isinstance(files, list) or not isinstance(manifest.get("total_files"), int) or not isinstance(manifest.get("total_bytes"), int):
        raise PrelaunchError("manifest inventory is malformed")
    if len(files) != manifest["total_files"] or manifest["total_files"] != 17:
        raise PrelaunchError("manifest file count does not match the pinned model")
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise PrelaunchError("manifest inventory is malformed")
        relative = item.get("path")
        digest = item.get("sha256")
        size = item.get("bytes")
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or len(Path(relative).parts) != 1:
            raise PrelaunchError("manifest contains an unsafe file path")
        if relative in seen or not isinstance(size, int) or size < 0 or not isinstance(digest, str) or len(digest) != 64:
            raise PrelaunchError("manifest inventory is malformed")
        if any(char not in "0123456789abcdefABCDEF" for char in digest):
            raise PrelaunchError("manifest inventory is malformed")
        seen.add(relative)
    if manifest["total_bytes"] <= 0:
        raise PrelaunchError("manifest total bytes must be positive")
    return manifest


def _hash_regular_file(path: Path, expected_bytes: int, expected_sha256: str) -> None:
    try:
        initial = path.lstat()
    except OSError as exc:
        raise PrelaunchError("model artifact is missing") from exc
    if stat.S_ISLNK(initial.st_mode) or not stat.S_ISREG(initial.st_mode):
        raise PrelaunchError("model artifact must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PrelaunchError("model artifact cannot be opened safely") from exc
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_size != expected_bytes:
            raise PrelaunchError("model artifact byte count does not match manifest")
        try:
            fcntl.fcntl(stream.fileno(), fcntl.F_NOCACHE, 1)
        except (AttributeError, OSError, ValueError):
            pass
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        if digest.hexdigest() != expected_sha256.lower():
            raise PrelaunchError("model artifact SHA-256 does not match manifest")
        final = os.fstat(stream.fileno())
        if (final.st_dev, final.st_ino, final.st_size) != (opened.st_dev, opened.st_ino, opened.st_size):
            raise PrelaunchError("model artifact changed while being hashed")


def _validate_artifact(model_dir_value: str, manifest_path: Path) -> dict[str, Any]:
    model_dir = _validate_absolute_path(model_dir_value, "model-dir")
    manifest = _load_manifest(manifest_path)
    if manifest.get("model_dir") != str(model_dir):
        raise PrelaunchError("model-dir does not match manifest")
    try:
        model_info = model_dir.lstat()
    except OSError as exc:
        raise PrelaunchError("model-dir must be an existing directory") from exc
    if stat.S_ISLNK(model_info.st_mode) or not stat.S_ISDIR(model_info.st_mode):
        raise PrelaunchError("model-dir must be an existing directory")
    inventory = {str(item["path"]): item for item in manifest["files"]}
    try:
        children = list(model_dir.iterdir())
    except OSError as exc:
        raise PrelaunchError("model-dir cannot be enumerated") from exc
    if {child.name for child in children} != set(inventory):
        raise PrelaunchError("model directory inventory does not match manifest")
    for relative, item in inventory.items():
        _hash_regular_file(model_dir / relative, int(item["bytes"]), str(item["sha256"]))
    actual_bytes = sum(int(item["bytes"]) for item in inventory.values())
    if actual_bytes != manifest["total_bytes"]:
        raise PrelaunchError("model byte total does not match manifest")
    return {
        "model_dir": str(model_dir),
        "repository": manifest["repository"],
        "revision": manifest["revision"],
        "total_files": manifest["total_files"],
        "total_bytes": actual_bytes,
        "manifest": str(manifest_path),
    }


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


def _server_argv(args: argparse.Namespace, server_bin: str, artifact: dict[str, Any]) -> list[str]:
    return [
        server_bin,
        "serve",
        "--model",
        artifact["model_dir"],
        "--profile",
        "turbo",
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--model-id",
        args.model_id,
        "--mtp",
        "--load-mtp",
        "--generation-mode",
        "mtp",
        "--scheduler-mode",
        "serial",
        "--batching-preset",
        "agent",
        "--ssd-session-cache",
        "on",
        "--reasoning",
        "auto",
        "--reasoning-effort",
        "medium",
        "--fan-mode",
        "default",
        "--no-auth",
        "--no-stats-footer",
    ]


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
                if signal_state["forwarded_signal"] is None:
                    signal_state["forwarded_signal"] = signum
            except ProcessLookupError:
                pass

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.signal(signum, forward)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _is_controlled_shutdown(
    forwarded_signal: int | None,
    child_rc: int | None,
    fatal_error: str | None,
) -> bool:
    if forwarded_signal not in (signal.SIGTERM, signal.SIGINT) or fatal_error is not None:
        return False
    return child_rc in (0, 128 + forwarded_signal)


def _release_receipt(
    last_path: Path,
    lease_id: str,
    child_rc: int | None,
    error: str | None,
    released_at: str,
    state: str | None = None,
    shutdown_signal: int | None = None,
    controlled_shutdown: bool = False,
) -> None:
    _atomic_json_write(
        last_path,
        {
            "schema_version": 1,
            "lease_id": lease_id,
            "state": state or ("released" if child_rc == 0 and error is None else "failed"),
            "child_return_code": child_rc,
            "error": error,
            "released_at": released_at,
            "shutdown_signal": shutdown_signal,
            "controlled_shutdown": controlled_shutdown,
        },
    )


def run(args: argparse.Namespace) -> int:
    wrapper_started_at = _utc_now()
    args.host = _validate_loopback_host(args.host)
    args.lease_name = _validate_lease_name(args.lease_name)
    args.min_free_gb = _validate_min_free_gb(args.min_free_gb)
    if args.port < 1 or args.port > 65535:
        raise PrelaunchError("port must be between 1 and 65535")
    state_dir = _validate_state_dir(args.state_dir)
    manifest_path = _validate_manifest_path(args.manifest)
    lock_path = state_dir / f"{args.lease_name}.lock"
    active_path = state_dir / f"{args.lease_name}.active.json"
    last_path = state_dir / f"{args.lease_name}.last.json"
    lease_id = uuid.uuid4().hex
    child_ref: dict[str, subprocess.Popen[bytes] | None] = {"child": None}
    signal_state: dict[str, int | None] = {"received": None, "forwarded_signal": None}
    previous_handlers: dict[int, Any] = {}
    lock_stream = lock_path.open("a+")
    acquired = False
    active_written = False
    child_rc: int | None = None
    error: str | None = None
    fatal_error: str | None = None
    popen_attempted = False
    popen_failed = False
    controlled_shutdown = False
    try:
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            try:
                _release_receipt(last_path, lease_id, None, "LeaseBusy: lease is busy", _utc_now())
            except BaseException:
                pass
            raise LeaseBusy("lease is busy") from exc
        acquired = True
        _clear_stale_active(active_path)
        previous_handlers = _install_signal_handlers(child_ref, signal_state)
        artifact = _validate_artifact(args.model_dir, manifest_path)
        server_bin = _validate_server(args.server_bin)
        ram_gate = _status_gate(args.status_url, args.min_free_gb, args.status_api_key_env)
        if signal_state["received"] is not None:
            raise PrelaunchError("termination requested before launch")
        argv = _server_argv(args, server_bin, artifact)
        acquired_at = _utc_now()
        starting_payload = {
            "schema_version": 1,
            "lease_id": lease_id,
            "lease_name": args.lease_name,
            "holder": f"{socket.gethostname()}:{os.getpid()}",
            "model_id": args.model_id,
            "model_path": artifact["model_dir"],
            "artifact": artifact,
            "wrapper_pid": os.getpid(),
            "wrapper_started_at": wrapper_started_at,
            "wrapper_start_identity": f"{os.getpid()}:{wrapper_started_at}",
            "child_pid": None,
            "child_started_at": None,
            "child_start_identity": None,
            "host": args.host,
            "port": args.port,
            "ram_gate": ram_gate,
            "profile": "turbo",
            "planned_argv": argv,
            "acquired_at": acquired_at,
            "starting_at": _utc_now(),
            "active_at": None,
            "state": "starting",
        }
        _atomic_json_write(active_path, starting_payload)
        active_written = True
        popen_attempted = True
        child_env = os.environ.copy()
        child_env["MTPLX_APP_PARENT_PID"] = str(os.getpid())
        child = subprocess.Popen(
            argv,
            env=child_env,
            shell=False,
            close_fds=True,
            pass_fds=(lock_stream.fileno(),),
        )
        child_ref["child"] = child
        child_started_at = _utc_now()
        starting_payload.update(
            {
                "child_pid": child.pid,
                "child_started_at": child_started_at,
                "child_start_identity": f"{child.pid}:{child_started_at}",
                "active_at": _utc_now(),
                "state": "active",
            }
        )
        _atomic_json_write(active_path, starting_payload)
        child_rc = _forwarding_wait(child, signal_state)
        if child_rc != 0:
            error = f"child exited with code {child_rc}"
    except LeaseBusy:
        raise
    except BaseException as exc:
        error = _error_text(exc)
        fatal_error = error
        popen_failed = popen_attempted and child_ref["child"] is None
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
            controlled_shutdown = _is_controlled_shutdown(
                signal_state["forwarded_signal"],
                child_rc,
                fatal_error,
            )
            try:
                _release_receipt(
                    last_path,
                    lease_id,
                    child_rc,
                    None if controlled_shutdown else error,
                    _utc_now(),
                    state="released" if popen_failed or controlled_shutdown else None,
                    shutdown_signal=signal_state["forwarded_signal"],
                    controlled_shutdown=controlled_shutdown,
                )
            except BaseException as exc:
                receipt_error = _error_text(exc)
                if error is None:
                    error = receipt_error
                if fatal_error is None:
                    fatal_error = receipt_error
            if previous_handlers:
                _restore_signal_handlers(previous_handlers)
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
        lock_stream.close()
    if fatal_error is not None:
        raise PrelaunchError(fatal_error)
    if controlled_shutdown:
        return 0
    return child_rc if child_rc is not None and child_rc >= 0 else 128 + abs(child_rc or 1)


def _parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(description=__doc__)
    parser.add_argument("--lease-name", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-dir", default="/Users/enterprise/.mtplx/models/Youssofal--Qwen3.8-27B-MTPLX-Bare-Speed")
    parser.add_argument("--manifest", default="/Users/enterprise/Code/citadel/config/mtplx-qwen38-fast-manifest.json")
    parser.add_argument("--min-free-gb", required=True, type=float)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=18086, type=int)
    parser.add_argument("--server-bin", default="/Users/enterprise/.local/bin/mtplx")
    parser.add_argument("--state-dir", default="/Users/enterprise/.citadel/leases")
    parser.add_argument("--status-url", default="http://100.104.229.62:18100/admin/status")
    parser.add_argument("--status-api-key-env", default="CITADEL_ADMIN_API_KEY")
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
