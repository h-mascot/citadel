from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import plistlib
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


service_mod = _load("d1_2b_service", "d1-2b-service.py")
secret_mod = _load("init_secret_file", "init-secret-file.py")

UPSTREAM_KEY = "upstream-key-0123456789abcdef0123456789abcdef"
VERSION = "version: 0.8.0 (build 11960, commit 8642541b2)"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeSystem:
    """Stands in for launchctl/ps/lsof/vm_stat; it can never signal a process."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.loaded = False
        self.pid: int | None = None
        self.procs: dict[int, tuple[int, int, str]] = {}
        self.listening: dict[int, str] = {}
        self.free_pages = 2_000_000
        self.health = None
        self.unauthenticated = None
        self.on_bootstrap = None

    def run(self, argv, timeout=30.0):
        self.calls.append(list(argv))
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "", VERSION + "\n")
        if argv[:2] == ["/bin/launchctl", "print"]:
            if not self.loaded:
                return subprocess.CompletedProcess(argv, 113, "", "Could not find service")
            pid_line = f"\tpid = {self.pid}\n" if self.pid else ""
            return ok(f"gui/501/x = {{\n\tstate = running\n{pid_line}}}\n")
        if argv[:2] == ["/bin/launchctl", "bootstrap"]:
            if self.on_bootstrap:
                self.on_bootstrap(self)
            return ok()
        if argv[:2] == ["/bin/launchctl", "bootout"]:
            if self.pid is not None:
                self.procs.pop(self.pid, None)
                self.listening.pop(self.pid, None)
            self.loaded, self.pid = False, None
            return ok()
        if argv[:2] == ["/bin/launchctl", "kickstart"]:
            return ok()
        if argv[0] == "/bin/ps":
            pid = int(argv[-1])
            if pid not in self.procs:
                return subprocess.CompletedProcess(argv, 1, "", "")
            ppid, rss_kb, command = self.procs[pid]
            return ok(f"{ppid} {rss_kb} {command}\n")
        if argv[0] == "/usr/sbin/lsof" and argv[-1] == "-t":
            return ok("".join(f"{pid}\n" for pid in sorted(self.listening)))
        if argv[0] == "/usr/sbin/lsof" and argv[-1] == "-Fn":
            pid = int(argv[argv.index("-p") + 1])
            return ok(f"p{pid}\nn{self.listening[pid]}\n" if pid in self.listening else "")
        if argv[0] == "/usr/bin/vm_stat":
            return ok(
                "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                f"Pages free: {self.free_pages}.\nPages inactive: 0.\nPages speculative: 0.\n"
            )
        raise AssertionError(f"unexpected command {argv}")

    def http(self, method, url):
        return self.health if url.endswith("/health") else self.unauthenticated


class ServiceFixture(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tempdir.name)
        runtime = self.tmp / "runtime"
        runtime.mkdir()
        self.server_bin = runtime / "llama-server"
        self.server_bin.write_bytes(b"fake llama-server")
        os.chmod(self.server_bin, 0o555)
        self.source = self.tmp / "source"
        self.source.mkdir()
        payloads = {"model": b"model-bytes" * 10, "mmproj": b"mmproj-bytes" * 5, "license": b"licence text"}
        names = {"model": "d1-2B-Q8_0.gguf", "mmproj": "mmproj-d1-2B-Q8_0.gguf", "license": "LICENSE"}
        artifacts = {}
        for kind, data in payloads.items():
            (self.source / names[kind]).write_bytes(data)
            artifacts[kind] = {"name": names[kind], "bytes": len(data), "sha256": _sha(data)}
        repo_spec = json.loads((REPO / "packaging" / "d1-2b" / "service.json").read_text())
        self.spec = {
            **repo_spec,
            "service_root": str(self.tmp / "svc"),
            "server_bin": str(self.server_bin),
            "runtime_pins": [{"path": str(self.server_bin), "bytes": self.server_bin.stat().st_size,
                              "sha256": _sha(self.server_bin.read_bytes())}],
            "artifacts": artifacts,
            "health_timeout_seconds": 2,
        }
        self.fake = FakeSystem()
        self.agents = self.tmp / "LaunchAgents"
        self.service = service_mod.Service(
            self.spec, launch_agents=self.agents, run=self.fake.run, http=self.fake.http, uid=os.getuid(),
            sleep=lambda _s: None,
        )

    def tearDown(self):
        for path in (self.tmp / "svc" / "models",):
            if path.exists():
                os.chmod(path, 0o700)
                for child in path.iterdir():
                    os.chmod(child, 0o600)
        self.tempdir.cleanup()

    def _provision(self):
        result = self.service.stage(self.source)
        self.assertTrue(result["ok"], result)
        self.service.key_file.write_text(UPSTREAM_KEY + "\n")
        os.chmod(self.service.key_file, 0o600)

    def _launch_owned(self, system: FakeSystem):
        system.loaded, system.pid = True, 4242
        system.procs[4242] = (1, 2_200_000, " ".join(self.service.argv()))
        system.listening[4242] = "127.0.0.1:18650"
        system.health, system.unauthenticated = 200, 401

    def _launchctl_calls(self, verb: str) -> list[list[str]]:
        return [call for call in self.fake.calls if call[:2] == ["/bin/launchctl", verb]]


class SpecAndPlistTests(ServiceFixture):
    def test_checked_in_plist_is_rendered_from_the_pinned_spec(self):
        repo_service = service_mod.Service(service_mod.load_spec(service_mod.DEFAULT_SPEC))
        checked_in = (REPO / "packaging" / "launchd" / "ai.enterprise.d1-2b.plist").read_bytes()
        self.assertEqual(checked_in, repo_service.render_plist())
        plist = plistlib.loads(checked_in)
        args = plist["ProgramArguments"]
        self.assertEqual(args[0], "/opt/homebrew/Cellar/llama.cpp/0.8.0/bin/llama-server")
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertEqual(args[args.index("--port") + 1], "18650")
        self.assertIn("--api-key-file", args)
        self.assertNotIn("--api-key", args)
        self.assertTrue({"--no-webui", "--offline", "--no-slots"} <= set(args))
        self.assertEqual(set(plist["EnvironmentVariables"]), {"HOME", "LANG", "LLAMA_CACHE", "PATH"})
        self.assertEqual(plist["Umask"], 0o077)

    def test_spec_rejects_public_hosts_and_helper_owned_flags(self):
        for patch in (
            {"host": "0.0.0.0"},
            {"host": "100.104.229.62"},
            {"server_args": [*self.spec["server_args"], "--webui"]},
            {"server_args": [*self.spec["server_args"], "--api-key", "inline"]},
            {"server_args": [*self.spec["server_args"], "--hf-repo", "x/y"]},
            {"server_args": [a for a in self.spec["server_args"] if a != "--offline"]},
        ):
            with self.subTest(patch=sorted(patch)):
                with self.assertRaises(service_mod.SpecError):
                    service_mod.validate_spec({**self.spec, **patch})


class VerifyAndStageTests(ServiceFixture):
    def test_stage_installs_read_only_copies_and_verify_passes(self):
        self._provision()
        for kind in ("model", "mmproj", "license"):
            self.assertEqual(self.service.artifact_path(kind).stat().st_mode & 0o777, 0o444)
        self.assertEqual(self.service.models_dir.stat().st_mode & 0o777, 0o555)
        result = self.service.verify()
        self.assertTrue(result["ok"], [c for c in result["checks"] if not c["ok"]])
        self.assertTrue((self.source / "d1-2B-Q8_0.gguf").exists())

    def test_stage_refuses_unverified_source_and_differing_existing_file(self):
        (self.source / "d1-2B-Q8_0.gguf").write_bytes(b"tampered" * 14)
        self.assertEqual(self.service.stage(self.source)["reason"], "source_model_unverified")
        self.tearDown()
        self.setUp()
        self._provision()
        os.chmod(self.service.models_dir, 0o700)
        target = self.service.artifact_path("mmproj")
        os.chmod(target, 0o600)
        target.write_bytes(b"x" * target.stat().st_size)
        self.assertEqual(self.service.stage(self.source)["reason"], "existing_mmproj_differs")

    def test_verify_fails_closed_on_tampering_permissions_and_key_rules(self):
        def writable_model():
            os.chmod(self.service.artifact_path("model"), 0o644)

        def tampered_runtime():
            os.chmod(self.server_bin, 0o755)
            self.server_bin.write_bytes(b"other llama-server")

        def loose_key():
            os.chmod(self.service.key_file, 0o644)

        def malformed_key():
            self.service.key_file.write_text("short\n")

        def symlinked_key():
            real = self.tmp / "elsewhere-key"
            real.write_text(UPSTREAM_KEY)
            os.chmod(real, 0o600)
            self.service.key_file.unlink()
            self.service.key_file.symlink_to(real)

        def loose_private_dir():
            os.chmod(self.service.private_dir, 0o755)

        cases = [
            (writable_model, "model", "must_be_read_only_and_owned"),
            (tampered_runtime, "runtime", "size_mismatch"),
            (loose_key, "upstream_key_file", "must_be_regular_0600_owned"),
            (malformed_key, "upstream_key_file", "malformed"),
            (symlinked_key, "upstream_key_file", "must_be_regular_0600_owned"),
            (loose_private_dir, "private_dir", "mode_must_be_0700"),
        ]
        for mutate, check_name, reason in cases:
            with self.subTest(check=check_name, reason=reason):
                self.tearDown()
                self.setUp()
                self._provision()
                mutate()
                result = self.service.verify()
                self.assertFalse(result["ok"])
                failed = {(c["name"], c.get("reason")) for c in result["checks"] if not c["ok"]}
                self.assertIn((check_name, reason), failed)

    def test_verify_requires_pinned_server_version(self):
        self._provision()
        self.service.spec = {**self.spec, "server_version": "version: 9.9.9"}
        result = self.service.verify()
        self.assertIn("server_version", {c["name"] for c in result["checks"] if not c["ok"]})


class LifecycleTests(ServiceFixture):
    def test_start_refuses_before_launchd_when_verification_or_plist_fails(self):
        result = self.service.start()
        self.assertEqual(result["reason"], "verification_failed")
        self._provision()
        result = self.service.start()
        self.assertEqual(result["reason"], "plist_not_installed_or_drifted")
        self.assertEqual(self._launchctl_calls("bootstrap"), [])

    def test_start_refuses_foreign_listener_and_never_signals_it(self):
        self._provision()
        self.service.install_plist()
        self.fake.procs[999] = (1, 1000, "/usr/bin/python3 -m http.server 18650")
        self.fake.listening[999] = "127.0.0.1:18650"
        result = self.service.start()
        self.assertEqual(result["reason"], "port_in_use_by_foreign_process")
        self.assertEqual(result["listeners"], [999])
        self.assertEqual(self._launchctl_calls("bootstrap"), [])
        self.assertIn(999, self.fake.procs)

    def test_start_refuses_loaded_job_whose_pid_is_not_the_pinned_command(self):
        self._provision()
        self.service.install_plist()
        self.fake.loaded, self.fake.pid = True, 555
        self.fake.procs[555] = (1, 1000, "/opt/homebrew/bin/llama-server --host 0.0.0.0")
        result = self.service.start()
        self.assertEqual(result["reason"], "job_pid_identity_mismatch")

    def test_start_refuses_when_memory_headroom_is_short(self):
        self._provision()
        self.service.install_plist()
        self.fake.free_pages = 100
        self.assertEqual(self.service.start()["reason"], "insufficient_memory")

    def test_start_bootstraps_and_reports_owned_healthy_loopback_service(self):
        self._provision()
        self.service.install_plist()
        self.fake.on_bootstrap = self._launch_owned
        result = self.service.start()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["listen_addresses"], ["127.0.0.1:18650"])
        self.assertEqual(result["unauthenticated_systemone_status"], 401)
        self.assertEqual(len(self._launchctl_calls("bootstrap")), 1)
        again = self.service.start()
        self.assertTrue(again["already_running"])
        self.assertEqual(len(self._launchctl_calls("bootstrap")), 1)

    def test_start_rolls_back_when_service_is_unhealthy_or_oversized(self):
        def oversized(system):
            self._launch_owned(system)
            system.procs[4242] = (1, 6 * 1024 * 1024, " ".join(self.service.argv()))

        def unauthenticated_open(system):
            self._launch_owned(system)
            system.unauthenticated = 200

        for launcher in (oversized, unauthenticated_open):
            with self.subTest(launcher=launcher.__name__):
                self.tearDown()
                self.setUp()
                self._provision()
                self.service.install_plist()
                self.fake.on_bootstrap = launcher
                result = self.service.start(timeout=0)
                self.assertEqual(result["reason"], "not_healthy_rolled_back")
                self.assertTrue(result["rollback"]["ok"])
                self.assertEqual(len(self._launchctl_calls("bootout")), 1)

    def test_stop_uses_launchd_only_and_reports_foreign_listeners(self):
        self._provision()
        self.service.install_plist()
        self._launch_owned(self.fake)
        self.fake.procs[999] = (1, 1000, "foreign")
        result = self.service.stop()
        self.assertTrue(result["bootout"]["ok"])
        self.assertEqual(result["foreign_listeners"], [])
        self.fake.listening[999] = "127.0.0.1:18650"
        result = self.service.stop()
        self.assertFalse(result["ok"])
        self.assertEqual(result["foreign_listeners"], [999])
        self.assertIn(999, self.fake.procs)

    def test_install_plist_refuses_drift_and_rollback_keeps_weights(self):
        self._provision()
        self.assertTrue(self.service.install_plist()["changed"])
        self.assertFalse(self.service.install_plist()["changed"])
        self.service.plist_path.write_bytes(b"drifted")
        self.assertEqual(self.service.install_plist()["reason"], "installed_plist_differs")
        replaced = self.service.install_plist(replace=True)
        self.assertTrue(Path(replaced["backup"]).exists())
        self._launch_owned(self.fake)
        result = self.service.rollback()
        self.assertTrue(result["ok"], result)
        self.assertFalse(self.service.plist_path.exists())
        self.assertTrue(Path(result["plist_moved_to"]).exists())
        self.assertTrue(self.service.artifact_path("model").exists())

    def test_citadel_config_points_at_files_without_values(self):
        self._provision()
        fragment = self.service.citadel_config("/Users/operator/.citadel/secrets/decision-client-castlem")
        rendered = json.dumps(fragment)
        self.assertNotIn(UPSTREAM_KEY, rendered)
        self.assertEqual(fragment["decision_clients"][0]["allowed_aliases"], ["citadel/d1-2b"])
        self.assertTrue(fragment["endpoints"][0]["local_inference"])
        self.assertEqual(fragment["endpoints"][0]["base_url"], "http://127.0.0.1:18650")


class InitSecretFileTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tempdir.name)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_creates_private_file_without_printing_value_and_refuses_overwrite(self):
        target = self.tmp / "secrets" / "decision-client-castlem"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(secret_mod.main(["--out", str(target)]), 0)
        value = target.read_text().strip()
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
        self.assertGreaterEqual(len(value), 32)
        self.assertNotIn(value, out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(secret_mod.main(["--out", str(target)]), 1)
        self.assertEqual(target.read_text().strip(), value)

    def test_refuses_git_checkouts_loose_parents_and_symlinks(self):
        checkout = self.tmp / "repo"
        (checkout / ".git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "git checkout"):
            secret_mod.create_secret_file(checkout / "secrets" / "key")
        loose = self.tmp / "loose"
        loose.mkdir(mode=0o755)
        os.chmod(loose, 0o755)
        with self.assertRaisesRegex(ValueError, "0700"):
            secret_mod.create_secret_file(loose / "key")
        private = self.tmp / "private"
        private.mkdir(mode=0o700)
        (private / "key").symlink_to(self.tmp / "target")
        with self.assertRaises(OSError):
            secret_mod.create_secret_file(private / "key")
        self.assertFalse((self.tmp / "target").exists())


if __name__ == "__main__":
    unittest.main()
