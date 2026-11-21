#!/usr/bin/env python3
"""Checked lifecycle for the local LiquidAI d1-2B llama.cpp service.

The LaunchAgent execs llama-server directly as one process. This helper is
the supported way to stage, verify, start, stop, inspect and roll it back:

* every runtime file, weight, projector and licence is pinned by size and
  SHA-256 in packaging/d1-2b/service.json;
* weights must be read-only, the key directory 0700 and the key file 0600;
* it acts on launchd only through its own label and never signals a PID, so
  a foreign listener on the port is reported and refused, never killed;
* it validates the upstream key file format but never prints the key.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SPEC = REPO_ROOT / "packaging" / "d1-2b" / "service.json"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
LOOPBACK_HOSTS = {"127.0.0.1", "::1"}
KEY_PATTERN = re.compile(r"^[A-Za-z0-9._~+/=-]{32,4096}$")
HELPER_OWNED_FLAGS = {
    "--model", "-m", "--mmproj", "--host", "--port", "--api-key", "--api-key-file",
    "--log-file", "--webui", "--hf-repo", "-hf", "--model-url", "-mu", "--path",
}
REQUIRED_FLAGS = {"--no-webui", "--offline"}

Runner = Callable[[list[str], float], subprocess.CompletedProcess]
HttpProbe = Callable[[str, str], int | None]


class SpecError(ValueError):
    pass


def _run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)


def _http_status(method: str, url: str) -> int | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = b"{}" if method == "POST" else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with opener.open(request, timeout=3) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        exc.close()
        return int(exc.code)
    except (OSError, ValueError):
        return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_spec(path: Path) -> dict[str, Any]:
    spec = json.loads(path.read_text(encoding="utf-8"))
    validate_spec(spec)
    return spec


def validate_spec(spec: dict[str, Any]) -> None:
    if spec.get("host") not in LOOPBACK_HOSTS:
        raise SpecError("host must be loopback")
    if not isinstance(spec.get("port"), int) or not 1024 <= spec["port"] <= 65535:
        raise SpecError("port must be an unprivileged TCP port")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{2,127}", str(spec.get("label") or "")):
        raise SpecError("label is invalid")
    if not Path(str(spec.get("service_root") or "")).is_absolute():
        raise SpecError("service_root must be absolute")
    args = spec.get("server_args")
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise SpecError("server_args must be a list of strings")
    owned = sorted(HELPER_OWNED_FLAGS & set(args))
    if owned:
        raise SpecError(f"server_args must not set helper-owned flags: {owned}")
    missing = sorted(REQUIRED_FLAGS - set(args))
    if missing:
        raise SpecError(f"server_args must include {missing}")
    for kind in ("model", "mmproj", "license"):
        artifact = (spec.get("artifacts") or {}).get(kind) or {}
        if "/" in str(artifact.get("name") or "/") or not isinstance(artifact.get("bytes"), int):
            raise SpecError(f"artifact {kind} is invalid")
        if not re.fullmatch(r"[0-9a-f]{64}", str(artifact.get("sha256") or "")):
            raise SpecError(f"artifact {kind} sha256 is invalid")
    pins = spec.get("runtime_pins")
    if not isinstance(pins, list) or not pins or pins[0].get("path") != spec.get("server_bin"):
        raise SpecError("runtime_pins must start with server_bin")
    limits = spec.get("limits") or {}
    if not limits.get("max_rss_bytes") or not limits.get("min_available_bytes"):
        raise SpecError("limits are required")


class Service:
    def __init__(
        self,
        spec: dict[str, Any],
        *,
        launch_agents: Path = LAUNCH_AGENTS,
        run: Runner = _run,
        http: HttpProbe = _http_status,
        uid: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        validate_spec(spec)
        self.spec = spec
        self.launch_agents = launch_agents
        self.run = run
        self.http = http
        self.uid = os.getuid() if uid is None else uid
        self.sleep = sleep

    # -- layout ---------------------------------------------------------------

    @property
    def label(self) -> str:
        return str(self.spec["label"])

    @property
    def root(self) -> Path:
        return Path(self.spec["service_root"])

    @property
    def models_dir(self) -> Path:
        return self.root / "models"

    @property
    def private_dir(self) -> Path:
        return self.root / "private"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def backup_dir(self) -> Path:
        return self.root / "backup"

    @property
    def key_file(self) -> Path:
        return self.private_dir / "upstream-api-key"

    @property
    def plist_path(self) -> Path:
        return self.launch_agents / f"{self.label}.plist"

    @property
    def base_url(self) -> str:
        host = self.spec["host"]
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{self.spec['port']}"

    def artifact_path(self, kind: str) -> Path:
        return self.models_dir / self.spec["artifacts"][kind]["name"]

    def argv(self) -> list[str]:
        return [
            self.spec["server_bin"],
            "--model", str(self.artifact_path("model")),
            "--mmproj", str(self.artifact_path("mmproj")),
            "--host", self.spec["host"],
            "--port", str(self.spec["port"]),
            "--api-key-file", str(self.key_file),
            "--log-file", str(self.logs_dir / "llama-server.log"),
            *self.spec["server_args"],
        ]

    def plist(self) -> dict[str, Any]:
        return {
            "Label": self.label,
            "ProgramArguments": self.argv(),
            "EnvironmentVariables": {
                "HOME": str(self.root),
                "LANG": "en_US.UTF-8",
                "LLAMA_CACHE": str(self.root / "cache"),
                "PATH": "/usr/bin:/bin",
            },
            "WorkingDirectory": str(self.root),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "ExitTimeOut": 20,
            "Umask": 0o077,
            "StandardOutPath": str(self.logs_dir / "launchd.stdout.log"),
            "StandardErrorPath": str(self.logs_dir / "launchd.stderr.log"),
        }

    def render_plist(self) -> bytes:
        return plistlib.dumps(self.plist(), sort_keys=True)

    # -- verification ---------------------------------------------------------

    def _file_check(self, name: str, path: Path, expected_bytes: int, expected_sha: str, *, owned_readonly: bool) -> dict[str, Any]:
        check: dict[str, Any] = {"name": name, "path": str(path), "ok": False}
        try:
            st = os.lstat(path)
        except OSError as exc:
            check["reason"] = f"missing:{type(exc).__name__}"
            return check
        if not stat.S_ISREG(st.st_mode):
            check["reason"] = "not_regular_file"
            return check
        mode = stat.S_IMODE(st.st_mode)
        check["mode"] = f"{mode:04o}"
        if owned_readonly and (mode & 0o222 or st.st_uid != self.uid):
            check["reason"] = "must_be_read_only_and_owned"
            return check
        if not owned_readonly and mode & 0o022:
            check["reason"] = "group_or_world_writable"
            return check
        if st.st_size != expected_bytes:
            check["reason"] = "size_mismatch"
            check["bytes"] = st.st_size
            return check
        actual = sha256_file(path)
        if actual != expected_sha:
            check["reason"] = "sha256_mismatch"
            return check
        check["ok"] = True
        return check

    def _dir_check(self, name: str, path: Path, *, exact_mode: int | None = None, read_only: bool = False) -> dict[str, Any]:
        check: dict[str, Any] = {"name": name, "path": str(path), "ok": False}
        try:
            st = os.lstat(path)
        except OSError:
            check["reason"] = "missing"
            return check
        mode = stat.S_IMODE(st.st_mode)
        check["mode"] = f"{mode:04o}"
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != self.uid:
            check["reason"] = "not_owned_directory"
        elif exact_mode is not None and mode != exact_mode:
            check["reason"] = f"mode_must_be_{exact_mode:04o}"
        elif read_only and mode & 0o222:
            check["reason"] = "must_be_read_only"
        else:
            check["ok"] = True
        return check

    def _key_check(self) -> dict[str, Any]:
        check: dict[str, Any] = {"name": "upstream_key_file", "path": str(self.key_file), "ok": False}
        try:
            st = os.lstat(self.key_file)
        except OSError:
            check["reason"] = "missing"
            return check
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != self.uid:
            check["reason"] = "must_be_regular_0600_owned"
            return check
        if st.st_size > 4097:
            check["reason"] = "too_large"
            return check
        try:
            fd = os.open(self.key_file, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as fh:
                well_formed = bool(KEY_PATTERN.match(fh.read(4098).decode("ascii").strip()))
        except (OSError, UnicodeDecodeError):
            well_formed = False
        check["ok"] = well_formed
        if not well_formed:
            check["reason"] = "malformed"
        return check

    def verify(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        for pin in self.spec["runtime_pins"]:
            checks.append(self._file_check("runtime", Path(pin["path"]), pin["bytes"], pin["sha256"], owned_readonly=False))
        version = self.run([self.spec["server_bin"], "--version"], 30.0)
        version_text = f"{version.stdout}\n{version.stderr}"
        checks.append({
            "name": "server_version",
            "ok": version.returncode == 0 and self.spec["server_version"] in version_text,
            "expected": self.spec["server_version"],
        })
        checks.append(self._dir_check("models_dir", self.models_dir, read_only=True))
        for kind in ("model", "mmproj", "license"):
            artifact = self.spec["artifacts"][kind]
            checks.append(self._file_check(kind, self.artifact_path(kind), artifact["bytes"], artifact["sha256"], owned_readonly=True))
        checks.append(self._dir_check("private_dir", self.private_dir, exact_mode=0o700))
        checks.append(self._key_check())
        checks.append(self._dir_check("logs_dir", self.logs_dir, exact_mode=0o700))
        return {"ok": all(check["ok"] for check in checks), "action": "verify", "checks": checks}

    # -- staging --------------------------------------------------------------

    def stage(self, source_dir: Path, *, license_file: Path | None = None, link: bool = False) -> dict[str, Any]:
        """Place pinned weights into the service tree read-only; never downloads."""
        sources = {
            "model": source_dir / self.spec["artifacts"]["model"]["name"],
            "mmproj": source_dir / self.spec["artifacts"]["mmproj"]["name"],
            "license": license_file or source_dir / self.spec["artifacts"]["license"]["name"],
        }
        results: list[dict[str, Any]] = []
        for kind, src in sources.items():
            artifact = self.spec["artifacts"][kind]
            check = self._file_check(f"source_{kind}", src, artifact["bytes"], artifact["sha256"], owned_readonly=False)
            results.append(check)
            if not check["ok"]:
                return {"ok": False, "action": "stage", "reason": f"source_{kind}_unverified", "results": results}
        for path, mode in ((self.root, 0o755), (self.private_dir, 0o700), (self.logs_dir, 0o700),
                           (self.root / "cache", 0o700), (self.backup_dir, 0o700)):
            path.mkdir(mode=mode, parents=path == self.root, exist_ok=True)
            os.chmod(path, mode)
        self.models_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.models_dir, 0o700)
        try:
            for kind, src in sources.items():
                artifact = self.spec["artifacts"][kind]
                dst = self.artifact_path(kind)
                if dst.exists() or dst.is_symlink():
                    existing = self._file_check(kind, dst, artifact["bytes"], artifact["sha256"], owned_readonly=False)
                    if not existing["ok"]:
                        return {"ok": False, "action": "stage", "reason": f"existing_{kind}_differs", "results": results}
                    os.chmod(dst, 0o444)
                    results.append({"name": kind, "ok": True, "action": "kept"})
                    continue
                tmp = dst.with_name(f".{dst.name}.staging")
                if link:
                    os.link(src, tmp)
                else:
                    shutil.copyfile(src, tmp)
                os.chmod(tmp, 0o444)
                os.replace(tmp, dst)
                staged = self._file_check(kind, dst, artifact["bytes"], artifact["sha256"], owned_readonly=True)
                staged["action"] = "linked" if link else "copied"
                results.append(staged)
                if not staged["ok"]:
                    return {"ok": False, "action": "stage", "reason": f"staged_{kind}_unverified", "results": results}
        finally:
            os.chmod(self.models_dir, 0o555)
        return {"ok": True, "action": "stage", "results": results}

    # -- launchd --------------------------------------------------------------

    def _domain(self) -> str:
        return f"gui/{self.uid}"

    def job(self) -> dict[str, Any]:
        proc = self.run(["/bin/launchctl", "print", f"{self._domain()}/{self.label}"], 15.0)
        if proc.returncode != 0:
            return {"loaded": False, "pid": None}
        pid_match = re.search(r"^\s*pid = (\d+)\s*$", proc.stdout, re.MULTILINE)
        state_match = re.search(r"^\s*state = (\S+)\s*$", proc.stdout, re.MULTILINE)
        return {
            "loaded": True,
            "pid": int(pid_match.group(1)) if pid_match else None,
            "state": state_match.group(1) if state_match else None,
        }

    def identity(self, pid: int) -> dict[str, Any] | None:
        proc = self.run(["/bin/ps", "-ww", "-o", "ppid=,rss=,command=", "-p", str(pid)], 10.0)
        line = proc.stdout.strip()
        if proc.returncode != 0 or not line:
            return None
        ppid, rss_kb, command = line.split(None, 2)
        command_matches = command.strip() == " ".join(self.argv())
        return {
            "pid": pid,
            "ppid": int(ppid),
            "rss_bytes": int(rss_kb) * 1024,
            "command_matches": command_matches,
            "owned": int(ppid) == 1 and command_matches,
        }

    def listeners(self) -> list[int]:
        proc = self.run(["/usr/sbin/lsof", "-nP", f"-iTCP:{self.spec['port']}", "-sTCP:LISTEN", "-t"], 10.0)
        return sorted({int(line) for line in proc.stdout.split() if line.strip().isdigit()})

    def listen_addresses(self, pid: int) -> list[str]:
        proc = self.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], 10.0)
        return sorted({line[1:] for line in proc.stdout.splitlines() if line.startswith("n")})

    def available_bytes(self) -> int:
        out = self.run(["/usr/bin/vm_stat"], 10.0).stdout
        page_match = re.search(r"page size of (\d+) bytes", out)
        if not page_match:
            return 0
        pages: dict[str, int] = {}
        for line in out.splitlines()[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                try:
                    pages[key.strip()] = int(value.strip().rstrip("."))
                except ValueError:
                    continue
        usable = sum(pages.get(name, 0) for name in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"))
        return int(page_match.group(1)) * usable

    def plist_state(self) -> dict[str, Any]:
        try:
            installed = self.plist_path.read_bytes()
        except OSError:
            return {"installed": False, "matches": False, "path": str(self.plist_path)}
        try:
            matches = plistlib.loads(installed) == self.plist()
        except Exception:  # noqa: BLE001 - malformed plist counts as drift
            matches = False
        return {"installed": True, "matches": matches, "path": str(self.plist_path)}

    def status(self) -> dict[str, Any]:
        job = self.job()
        pid = job.get("pid")
        identity = self.identity(pid) if pid else None
        listeners = self.listeners()
        addresses = self.listen_addresses(pid) if pid and identity else []
        expected_address = f"{self.spec['host']}:{self.spec['port']}"
        health = self.http("GET", f"{self.base_url}/health")
        unauthenticated = self.http("POST", f"{self.base_url}/v1/systemone")
        rss_ok = bool(identity) and identity["rss_bytes"] <= self.spec["limits"]["max_rss_bytes"]
        ok = (
            bool(job["loaded"] and identity and identity["owned"])
            and listeners == [pid]
            and addresses == [expected_address]
            and health == 200
            and unauthenticated == 401
            and rss_ok
        )
        return {
            "ok": ok,
            "action": "status",
            "label": self.label,
            "job": job,
            "identity": identity,
            "listeners": listeners,
            "foreign_listeners": [p for p in listeners if p != pid or not (identity and identity["owned"])],
            "listen_addresses": addresses,
            "health_status": health,
            "unauthenticated_systemone_status": unauthenticated,
            "rss_ok": rss_ok,
            "available_bytes": self.available_bytes(),
            "plist": self.plist_state(),
        }

    def install_plist(self, *, replace: bool = False) -> dict[str, Any]:
        rendered = self.render_plist()
        state = self.plist_state()
        backup = None
        if state["installed"]:
            if state["matches"]:
                return {"ok": True, "action": "install-plist", "changed": False, "path": str(self.plist_path)}
            if not replace:
                return {"ok": False, "action": "install-plist", "reason": "installed_plist_differs", "path": str(self.plist_path)}
            self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            backup = self.backup_dir / f"{self.label}.plist.{time.strftime('%Y%m%dT%H%M%S')}"
            shutil.copy2(self.plist_path, backup)
        self.launch_agents.mkdir(parents=True, exist_ok=True)
        tmp = self.plist_path.with_name(f".{self.plist_path.name}.tmp")
        tmp.write_bytes(rendered)
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.plist_path)
        return {"ok": True, "action": "install-plist", "changed": True, "path": str(self.plist_path), "backup": str(backup) if backup else None}

    def _wait_stopped(self, pid: int | None, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            identity = self.identity(pid) if pid else None
            alive = bool(identity and identity["owned"])
            if not alive and pid not in self.listeners():
                return True
            if time.monotonic() >= deadline:
                return False
            self.sleep(0.25)

    def _bootout(self, timeout: float) -> dict[str, Any]:
        job = self.job()
        if not job["loaded"]:
            return {"ok": True, "already_unloaded": True}
        pid = job.get("pid")
        proc = self.run(["/bin/launchctl", "bootout", f"{self._domain()}/{self.label}"], 30.0)
        stopped = self._wait_stopped(pid, timeout)
        return {"ok": stopped and not self.job()["loaded"], "pid": pid, "returncode": proc.returncode}

    def start(self, *, timeout: float | None = None) -> dict[str, Any]:
        timeout = float(timeout if timeout is not None else self.spec.get("health_timeout_seconds", 120))
        verification = self.verify()
        if not verification["ok"]:
            return {"ok": False, "action": "start", "reason": "verification_failed",
                    "failed": [c for c in verification["checks"] if not c["ok"]]}
        plist_state = self.plist_state()
        if not plist_state["matches"]:
            return {"ok": False, "action": "start", "reason": "plist_not_installed_or_drifted", "plist": plist_state}
        job = self.job()
        if job["loaded"] and job.get("pid"):
            identity = self.identity(job["pid"])
            if not identity or not identity["owned"]:
                return {"ok": False, "action": "start", "reason": "job_pid_identity_mismatch", "job": job}
            current = self.status()
            return {**current, "action": "start", "already_running": True}
        listeners = self.listeners()
        if listeners:
            return {"ok": False, "action": "start", "reason": "port_in_use_by_foreign_process", "listeners": listeners}
        available = self.available_bytes()
        if available < self.spec["limits"]["min_available_bytes"]:
            return {"ok": False, "action": "start", "reason": "insufficient_memory", "available_bytes": available}
        if job["loaded"]:
            launch = self.run(["/bin/launchctl", "kickstart", f"{self._domain()}/{self.label}"], 30.0)
        else:
            launch = self.run(["/bin/launchctl", "bootstrap", self._domain(), str(self.plist_path)], 30.0)
        deadline = time.monotonic() + timeout
        current = self.status()
        while not current["ok"] and time.monotonic() < deadline:
            self.sleep(0.5)
            current = self.status()
        if current["ok"]:
            return {**current, "action": "start", "launch_returncode": launch.returncode}
        rollback = self._bootout(30.0)
        return {"ok": False, "action": "start", "reason": "not_healthy_rolled_back",
                "launch_returncode": launch.returncode, "last_status": current, "rollback": rollback}

    def stop(self, *, timeout: float = 30.0) -> dict[str, Any]:
        result = self._bootout(timeout)
        remaining = self.listeners()
        return {
            "ok": bool(result["ok"]) and not remaining,
            "action": "stop",
            "label": self.label,
            "bootout": result,
            "foreign_listeners": remaining,
        }

    def rollback(self) -> dict[str, Any]:
        stopped = self.stop()
        moved = None
        if self.plist_path.exists():
            self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            moved = self.backup_dir / f"{self.label}.plist.rolled-back.{time.strftime('%Y%m%dT%H%M%S')}"
            os.replace(self.plist_path, moved)
        return {
            "ok": bool(stopped["ok"]) and not self.plist_path.exists(),
            "action": "rollback",
            "stop": stopped,
            "plist_moved_to": str(moved) if moved else None,
            "kept": [str(self.models_dir), str(self.private_dir), str(self.logs_dir)],
        }

    def citadel_config(self, client_key_file: str) -> dict[str, Any]:
        """Config fragments that point at key files; they never contain key values."""
        return {
            "endpoints": [{
                "name": "d1-2b",
                "base_url": self.base_url,
                "kind": "openai",
                "static_only": True,
                "static_models": ["d1-2b"],
                "requires_auth": True,
                "auth_header": True,
                "api_key_command": f"cat {self.key_file}",
                "local_inference": True,
                "capability_profile": "typed_decisions",
            }],
            "policies": {"d1-2b": {"max_concurrent_requests": 1}},
            "decision_clients": [{
                "name": "castlem",
                "api_key_file": client_key_file,
                "allowed_aliases": ["citadel/d1-2b"],
            }],
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--spec", type=Path, default=DEFAULT_SPEC)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("verify")
    sub.add_parser("render-plist")
    stage = sub.add_parser("stage")
    stage.add_argument("--source-dir", type=Path, required=True)
    stage.add_argument("--license-file", type=Path)
    stage.add_argument("--link", action="store_true", help="hard-link instead of copying (same filesystem only)")
    install = sub.add_parser("install-plist")
    install.add_argument("--replace", action="store_true")
    start = sub.add_parser("start")
    start.add_argument("--timeout", type=float)
    sub.add_parser("stop")
    sub.add_parser("status")
    sub.add_parser("rollback")
    config = sub.add_parser("citadel-config")
    config.add_argument("--client-key-file", required=True)
    args = parser.parse_args(argv)

    service = Service(load_spec(args.spec))
    if args.action == "render-plist":
        os.write(1, service.render_plist())
        return 0
    if args.action == "verify":
        result = service.verify()
    elif args.action == "stage":
        result = service.stage(args.source_dir, license_file=args.license_file, link=args.link)
    elif args.action == "install-plist":
        result = service.install_plist(replace=args.replace)
    elif args.action == "start":
        result = service.start(timeout=args.timeout)
    elif args.action == "stop":
        result = service.stop()
    elif args.action == "status":
        result = service.status()
    elif args.action == "rollback":
        result = service.rollback()
    else:
        result = {"ok": True, **service.citadel_config(args.client_key_file)}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
