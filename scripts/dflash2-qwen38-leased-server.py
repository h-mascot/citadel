#!/usr/bin/env python3
"""Run the pinned Qwen3.8 DFlash 2 (oMLX) server behind a Citadel lease.

Mirrors the mtplx-qwen38-leased-server.py contract: manifest hash-pin,
lease lock, active/last receipts, RAM gate, signal forwarding, controlled
shutdown accounting. The server is the signed oMLX 0.6.2-dflash2 app's
headless `serve` command (loopback, no auth per local-MLX fleet convention).
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import fcntl
import hashlib
import json
import math
import os
import signal
import socket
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
SHUTDOWN_TIMEOUT_SECONDS = 15.0
MANIFEST_SCHEMA_VERSION = 1
EXPECTED_MANIFEST_SHA256 = "3845cd27bf0b6f48a22f05f34011e7395d5dbfd142847eb73de59d44f14c0073"
EXPECTED_TARGET_REPO = "mlx-community/Qwen3.8-27B-4bit"
EXPECTED_DRAFT_REPO = "incoai/Qwen3.8-27B-DFlash2"


class PrelaunchError(Exception):
    pass


class LeaseBusy(PrelaunchError):
    pass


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
    import ipaddress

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


def _validate_state_dir(value: str) -> Path:
    path = Path(value).expanduser()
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
    return manifest


def _hash_regular_file(path: Path, expected_bytes: int, expected_sha256: str) -> None:
    import stat as _stat

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PrelaunchError(f"model file {path.name} must be a regular file") from exc
    try:
        info = os.fstat(fd)
        if not _stat.S_ISREG(info.st_mode):
            raise PrelaunchError(f"model file {path.name} must be a regular file")
        if info.st_size != expected_bytes:
            raise PrelaunchError(f"model file {path.name} size mismatch")
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        before_identity = (
            info.st_dev,
            info.st_ino,
            info.st_size,
            getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000)),
            getattr(info, "st_ctime_ns", int(info.st_ctime * 1_000_000_000)),
        )
        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            getattr(after, "st_mtime_ns", int(after.st_mtime * 1_000_000_000)),
            getattr(after, "st_ctime_ns", int(after.st_ctime * 1_000_000_000)),
        )
        if after_identity != before_identity:
            raise PrelaunchError(f"model file {path.name} changed during verification")
        if digest.hexdigest() != expected_sha256:
            raise PrelaunchError(f"model file {path.name} SHA-256 mismatch")
    finally:
        if fd >= 0:
            os.close(fd)


def _verify_component(manifest: dict[str, Any], key: str, expected_repo: str, label: str) -> dict[str, Any]:
    comp = manifest.get(key)
    if not isinstance(comp, dict):
        raise PrelaunchError(f"manifest {label} section is malformed")
    if comp.get("repository") != expected_repo:
        raise PrelaunchError(f"manifest {label} repository does not match pin")
    model_dir = Path(str(comp.get("model_dir")))
    if not model_dir.is_absolute():
        raise PrelaunchError(f"manifest {label} model_dir must be absolute")
    if model_dir.is_symlink() or not model_dir.is_dir():
        raise PrelaunchError(f"manifest {label} model_dir must be an existing directory")
    inventory = {str(i["path"]): i for i in comp.get("files", []) if isinstance(i, dict)}
    children = {child.name for child in model_dir.iterdir() if not child.name.startswith(".") and child.is_file()}
    if children != set(inventory):
        raise PrelaunchError(f"{label} directory inventory does not match manifest")
    for relative, item in inventory.items():
        _hash_regular_file(model_dir / relative, int(item["bytes"]), str(item["sha256"]))
    return {
        "repository": comp["repository"],
        "revision": comp.get("revision"),
        "model_dir": str(model_dir),
        "total_files": len(inventory),
        "total_bytes": sum(int(i["bytes"]) for i in inventory.values()),
    }


def _verify_artifact(manifest_path: Path) -> dict[str, Any]:
    manifest = _load_manifest(manifest_path)
    target = _verify_component(manifest, "target", EXPECTED_TARGET_REPO, "target")
    drafter = _verify_component(manifest, "drafter", EXPECTED_DRAFT_REPO, "drafter")
    return {"manifest": str(manifest_path), "target": target, "drafter": drafter}


def _memory_gate(min_free_gb: float) -> dict[str, Any]:
    subprocess.run(["/usr/sbin/sysctl", "hw.memsize"], capture_output=True)
    vm = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True)
    pages_free = pages_inactive = pages_purgeable = pages_speculative = 0
    page_size = 16384
    m = subprocess.run(["/usr/sbin/sysctl", "hw.pagesize"], capture_output=True, text=True)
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


def _server_argv(args: argparse.Namespace, artifact: dict[str, Any]) -> list[str]:
    # Serve the verified target, never the shared model roots persisted by
    # another oMLX session. oMLX names models after their directory basename.
    target_dir = Path(artifact["target"]["model_dir"])
    if target_dir.name != args.model_id:
        raise PrelaunchError("verified target directory does not match model-id")
    return [
        args.server_bin,
        "serve",
        "--base-path", "/Users/enterprise/.omlx-dflash2-exact",
        "--model-dir", str(target_dir.parent),
        "--no-hf-cache",
        "--host", args.host,
        "--port", str(args.port),
        "--max-concurrent-requests", "1",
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
        previous[signum] = signal.signal(signum, handler=forward)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _is_controlled_shutdown(forwarded_signal: int | None, child_rc: int | None, fatal_error: str | None) -> bool:
    if forwarded_signal not in (signal.SIGTERM, signal.SIGINT) or fatal_error is not None:
        return False
    return child_rc in (0, -signal.SIGTERM, -signal.SIGINT, 143, 130)


def _release_receipt(path: Path, lease_id: str, child_rc: int | None, error: str | None, released_at: str, **extra: Any) -> None:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "lease_id": lease_id,
        "lease_name": path.name.replace(".last.json", ""),
        "released_at": released_at,
        "child_rc": child_rc,
        "error": error,
    }
    payload.update(extra)
    _atomic_json_write(path, payload)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--lease-name", default="qwen38-dflash2")
    p.add_argument("--model-id", default="Qwen3.8-27B-4bit")
    p.add_argument("--manifest", required=True)
    verify = p.add_mutually_exclusive_group()
    verify.add_argument("--verify-manifest-only", action="store_true")
    p.add_argument("--server-bin", default="/Applications/oMLX.app/Contents/MacOS/omlx-cli")
    p.add_argument("--state-dir", default="/Users/enterprise/.citadel/leases")
    p.add_argument("--min-free-gb", type=float, default=16.0)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18085)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    wrapper_started_at = _utc_now()
    try:
        lease_name = _validate_lease_name(args.lease_name)
        host = _validate_loopback_host(args.host)
        state_dir = _validate_state_dir(args.state_dir)
        manifest_path = Path(args.manifest)
        artifact = _verify_artifact(manifest_path)
    except PrelaunchError as exc:
        _emit_error("prelaunch_failed", exc)
        return PRELAUNCH_EXIT
    if getattr(args, "verify_manifest_only", False):
        print(json.dumps({"ok": True, "artifact": artifact}, indent=2))
        return 0
    lock_path = state_dir / f"{lease_name}.lock"
    active_path = state_dir / f"{lease_name}.active.json"
    last_path = state_dir / f"{lease_name}.last.json"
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
        artifact_full = _verify_artifact(manifest_path)
        ram_gate = _memory_gate(args.min_free_gb)
        if signal_state["received"] is not None:
            raise PrelaunchError("termination requested before launch")
        argv = _server_argv(args, artifact_full)
        acquired_at = _utc_now()
        starting_payload: dict[str, Any] = {
            "schema_version": 1,
            "lease_id": lease_id,
            "lease_name": args.lease_name,
            "holder": f"{socket.gethostname()}:{os.getpid()}",
            "model_id": args.model_id,
            "artifact": artifact_full,
            "wrapper_pid": os.getpid(),
            "wrapper_started_at": wrapper_started_at,
            "wrapper_start_identity": f"{os.getpid()}:{wrapper_started_at}",
            "child_pid": None,
            "child_started_at": None,
            "child_start_identity": None,
            "host": args.host,
            "port": args.port,
        "ram_gate": ram_gate,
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


if __name__ == "__main__":
    raise SystemExit(main())
