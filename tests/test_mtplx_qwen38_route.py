from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import plistlib
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "mtplx-qwen38-leased-server.py"
DFLASH_SCRIPT = ROOT / "scripts" / "dflash2-qwen38-leased-server.py"
MANIFEST = ROOT / "config" / "mtplx-qwen38-fast-manifest.json"
PLIST = ROOT / "packaging" / "launchd" / "ai.enterprise.mtplx-qwen38-fast.plist"
CONTROL_PATH = ROOT / "scripts" / "launchd-model-service-control.py"


def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CONTROL = _load_script(CONTROL_PATH, "launchd_model_service_control_mtplx_test")
LAUNCHER = _load_script(SCRIPT, "mtplx_qwen38_leased_server_test")
DFLASH_LAUNCHER = _load_script(DFLASH_SCRIPT, "dflash2_qwen38_leased_server_test")


class _StatusHandler(BaseHTTPRequestHandler):
    payload = {"memory": {"free_gb": 32.0}, "active_lease": None}

    def do_GET(self):  # noqa: N802 - stdlib handler API
        body = json.dumps(type(self).payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class MtplxRouteContractCase(unittest.TestCase):
    def test_checked_in_manifest_pins_verified_provenance_and_artifact(self):
        manifest_bytes = MANIFEST.read_bytes()
        manifest = json.loads(manifest_bytes)
        self.assertEqual(hashlib.sha256(manifest_bytes).hexdigest(), "f96876eaf6db7a77f2848b07216e8c9155a2d4de30233a834b64b8010339743a")
        self.assertEqual(LAUNCHER.EXPECTED_MANIFEST_SHA256, "f96876eaf6db7a77f2848b07216e8c9155a2d4de30233a834b64b8010339743a")
        self.assertEqual(manifest["repository"], "Youssofal/Qwen3.8-27B-MTPLX-Bare-Speed")
        self.assertEqual(manifest["revision"], "645e6c1d87ce8660879296562c358647e721f3cd")
        self.assertEqual(manifest["total_files"], 17)
        self.assertEqual(manifest["total_bytes"], 16_924_164_062)
        files = {item["path"]: item for item in manifest["files"]}
        self.assertEqual(len(files), 17)
        expected = {
            "model-00001-of-00003.safetensors": "075eac5fbba3951bc4870c1ac65d684c32e0abb24284201bd27f49df56735963",
            "model-00002-of-00003.safetensors": "6c99c446987a432beb1f6ef7d6fde6db02682f1ebe1a913760953140e0fa4e47",
            "model-00003-of-00003.safetensors": "0e267246064a1e635077dd05e22181f5eda44a1fa8a67dcf46c903f858bbe35b",
            "model-vision.safetensors": "964bef26c740bdb6fe464b4c7c48840d4c952ea597c181c41cb131c65ea3c5d5",
            "mtp.safetensors": "4468f39621de68a19ffd0bcb2e2e2f352205def7436a625b3427e3752866c287",
            "tokenizer.json": "06b9509352d2af50381ab2247e083b80d32d5c0aba91c272ca9ff729b6a0e523",
            "mtplx_runtime.json": "6f6cdeba9b9a85ddf4a3ab1ba02d609c987c854adf70f3022d7a135a628f6a99",
            "model.safetensors.index.json": "37c5614e4236275ca06350376fd2e37af85322b8210ac4bf75fc84a2649642e1",
        }
        for path, digest in expected.items():
            self.assertEqual(files[path]["sha256"], digest)

    def test_config_and_alias_policy_are_additive_and_fail_closed(self):
        config = json.loads((ROOT / "config" / "enterprise.example.json").read_text())
        endpoint = next(item for item in config["endpoints"] if item["name"] == "mtplx-qwen38")
        self.assertEqual(endpoint["base_url"], "http://127.0.0.1:18086/v1")
        self.assertEqual(endpoint["static_models"], ["qwen3.8-27b-mtp-fast"])
        self.assertEqual(endpoint["allowed_models"], ["qwen3.8-27b-mtp-fast"])
        self.assertFalse(endpoint["static_only"])
        self.assertFalse(endpoint["requires_auth"])
        default_alias = config["model_aliases"]["qwen38/mtp-fast"]
        # Repointed to the Splash lane by 891f65f (2026-09-20, SPEED-Bench evidence);
        # the dflash2 default is preserved as qwen38/dflash2-parked (on-demand).
        self.assertEqual(default_alias["target"], "splash-qwen38-27b/incoai/Qwen3.8-27B-Splash")
        self.assertTrue(default_alias["fail_closed"])
        self.assertTrue(default_alias["expose"])
        self.assertEqual(default_alias["max_concurrent_requests"], 1)
        self.assertIn("Splash", default_alias["description"])

        rollback_alias = config["model_aliases"]["qwen38/mtp-rollback"]
        self.assertEqual(rollback_alias["target"], "mtplx-qwen38/qwen3.8-27b-mtp-fast")
        self.assertTrue(rollback_alias["fail_closed"])
        self.assertTrue(rollback_alias["expose"])
        self.assertEqual(rollback_alias["max_concurrent_requests"], 1)
        self.assertIn("Rollback lane", rollback_alias["description"])
        self.assertIn("MTPLX", rollback_alias["description"])
        policy = config["policies"]["mtplx-qwen38/qwen3.8-27b-mtp-fast"]
        self.assertEqual(policy["context_window"], 262144)
        self.assertEqual(policy["default_max_tokens"], 1024)
        self.assertEqual(policy["max_output_tokens"], 8192)
        self.assertTrue(policy["expose_to_openclaw"])
        self.assertEqual(policy["max_concurrent_requests"], 1)
        self.assertFalse(policy["keep_resident"])
        self.assertEqual(policy["idle_ttl_seconds"], 600)
        self.assertEqual(policy["min_free_ram_gb"], 16.0)
        self.assertEqual(policy["max_resident_models"], 1)
        self.assertEqual(policy["unload_scope"], "endpoint")
        self.assertIn("com.enterprise.mlx.agents-a1", policy["load_command"])
        self.assertEqual(policy["load_command"][0:2], ["/Users/enterprise/Code/citadel/scripts/launchd-model-service-control.py", "load"])
        self.assertEqual(policy["load_command"][policy["load_command"].index("--endpoint") + 1], "http://127.0.0.1:18086/v1")
        self.assertEqual(policy["unload_command"][policy["unload_command"].index("--model") + 1], "qwen3.8-27b-mtp-fast")
        self.assertEqual(policy["warmup_prompt"], "Reply exactly: CITADEL_QWEN38_MTP_FAST_WARMUP_OK")

    def test_plist_is_packaging_only_and_has_no_autostart(self):
        with PLIST.open("rb") as stream:
            plist = plistlib.load(stream)
        self.assertEqual(plist["Label"], "ai.enterprise.mtplx-qwen38-fast")
        self.assertFalse(plist["RunAtLoad"])
        self.assertFalse(plist["KeepAlive"])
        self.assertEqual(plist["ProcessType"], "Background")
        self.assertEqual(plist["StandardOutPath"], "/Users/enterprise/Library/Logs/mtplx-qwen38-fast.out.log")
        self.assertEqual(plist["StandardErrorPath"], "/Users/enterprise/Library/Logs/mtplx-qwen38-fast.err.log")
        argv = [str(value) for value in plist["ProgramArguments"]]
        self.assertEqual(argv[0], "/Users/enterprise/Code/citadel/scripts/mtplx-qwen38-leased-server.py")
        self.assertEqual(argv[argv.index("--model-dir") + 1], "/Users/enterprise/.mtplx/models/Youssofal--Qwen3.8-27B-MTPLX-Bare-Speed")
        self.assertEqual(argv[argv.index("--manifest") + 1], "/Users/enterprise/Code/citadel/config/mtplx-qwen38-fast-manifest.json")
        self.assertEqual(argv[argv.index("--server-bin") + 1], "/Users/enterprise/.local/bin/mtplx")
        self.assertEqual(argv[argv.index("--status-url") + 1], "http://100.104.229.62:18100/admin/status")
        self.assertEqual(argv[argv.index("--min-free-gb") + 1], "16.0")
        self.assertEqual(argv[argv.index("--port") + 1], "18086")
        self.assertNotIn("/Users/enterprise/Library/LaunchAgents/ai.enterprise.mtplx-qwen38-fast.plist", [str(p) for p in ROOT.parents])

    def test_shutdown_timeout_order_outlives_mtplx_watchdog_and_launchd(self):
        with PLIST.open("rb") as stream:
            plist = plistlib.load(stream)
        self.assertGreater(
            LAUNCHER.SHUTDOWN_TIMEOUT_SECONDS,
            LAUNCHER.MTPLX_2_8_3_MAX_SHUTDOWN_SECONDS,
        )
        self.assertGreater(plist["ExitTimeOut"], LAUNCHER.SHUTDOWN_TIMEOUT_SECONDS)


class DflashLauncherIntegrityCase(unittest.TestCase):
    def test_hash_regular_file_uses_no_follow_descriptor(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "model.safetensors"
            content = b"verified bytes\n"
            path.write_bytes(content)
            captured: dict[str, int] = {}
            real_open = os.open

            def fake_open(target, flags, *args, **kwargs):
                captured["flags"] = flags
                return real_open(target, flags, *args, **kwargs)

            with mock.patch.object(DFLASH_LAUNCHER.os, "open", side_effect=fake_open):
                DFLASH_LAUNCHER._hash_regular_file(path, len(content), hashlib.sha256(content).hexdigest())
        self.assertTrue(captured["flags"] & getattr(os, "O_NOFOLLOW", 0))

    def test_hash_regular_file_rejects_symlink_before_hashing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "target.safetensors"
            target.write_bytes(b"trusted bytes\n")
            link = root / "model.safetensors"
            link.symlink_to(target)
            with self.assertRaisesRegex(DFLASH_LAUNCHER.PrelaunchError, "regular file"):
                DFLASH_LAUNCHER._hash_regular_file(link, target.stat().st_size, hashlib.sha256(target.read_bytes()).hexdigest())


class MtplxLauncherCase(unittest.TestCase):
    FILES = {
        ".gitattributes": b"fixture attributes\n",
        "README.md": b"fixture readme\n",
        "chat_template.jinja": b"{{ messages }}\n",
        "config.json": b"{}\n",
        "generation_config.json": b"{}\n",
        "model-00001-of-00003.safetensors": b"model one\n",
        "model-00002-of-00003.safetensors": b"model two\n",
        "model-00003-of-00003.safetensors": b"model three\n",
        "model-vision.safetensors": b"vision\n",
        "model.safetensors.index.json": b"{}\n",
        "mtp.safetensors": b"mtp\n",
        "mtplx_runtime.json": b"{}\n",
        "preprocessor_config.json": b"{}\n",
        "processor_config.json": b"{}\n",
        "tokenizer.json": b"tokenizer\n",
        "tokenizer_config.json": b"{}\n",
        "video_preprocessor_config.json": b"{}\n",
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.model_dir = self.root / "model"
        self.model_dir.mkdir()
        for name, content in self.FILES.items():
            (self.model_dir / name).write_bytes(content)
        manifest_files = []
        for name, content in self.FILES.items():
            manifest_files.append({
                "path": name,
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            })
        self.manifest = self.root / "manifest.json"
        self.manifest.write_text(json.dumps({
            "schema_version": 1,
            "repository": "Youssofal/Qwen3.8-27B-MTPLX-Bare-Speed",
            "revision": "645e6c1d87ce8660879296562c358647e721f3cd",
            "model_dir": str(self.model_dir),
            "total_files": len(self.FILES),
            "total_bytes": sum(len(content) for content in self.FILES.values()),
            "files": manifest_files,
        }))
        self.child_log = self.root / "child.json"
        self.child_env_log = self.root / "child-env.json"
        self.grandchild_pid_log = self.root / "grandchild.pid"
        self.fake_server = self.root / "fake-mtplx.py"
        self.fake_server.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, signal, socket, sys\n"
            "with open(os.environ['FAKE_CHILD_LOG'], 'w', encoding='utf-8') as f: json.dump(sys.argv[1:], f)\n"
            "with open(os.environ['FAKE_CHILD_ENV_LOG'], 'w', encoding='utf-8') as f: json.dump({'parent_pid': os.environ.get('MTPLX_APP_PARENT_PID')}, f)\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "sock = socket.socket(); sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); sock.bind(('127.0.0.1', port)); sock.listen(1)\n"
            "def stop(signum, frame):\n"
            "    sock.close()\n"
            "    mode = os.environ.get('FAKE_CHILD_SIGNAL_EXIT', '0')\n"
            "    if mode == '-11': os.kill(os.getpid(), signal.SIGSEGV)\n"
            "    raise SystemExit(int(mode) if mode else 0)\n"
            "signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)\n"
            "if os.environ.get('FAKE_CHILD_SPONTANEOUS_EXIT'):\n"
            "    raise SystemExit(int(os.environ['FAKE_CHILD_SPONTANEOUS_EXIT']))\n"
            "signal.pause()\n"
        )
        self.fake_server.chmod(0o755)
        self.slow_watchdog = self.root / "slow-watchdog.py"
        self.slow_watchdog.write_text(
            "#!/usr/bin/env python3\n"
            "import os, signal, subprocess, sys\n"
            "with open(os.environ['FAKE_CHILD_LOG'], 'w', encoding='utf-8') as f: f.write('slow-watchdog')\n"
            "grandchild = subprocess.Popen([sys.executable, '-c', \"import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); signal.signal(signal.SIGINT, signal.SIG_IGN); signal.pause()\"])\n"
            "with open(os.environ['FAKE_GRANDCHILD_PID_LOG'], 'w', encoding='utf-8') as f: f.write(str(grandchild.pid))\n"
            "def stop(signum, frame):\n"
            "    try: grandchild.terminate(); grandchild.wait(timeout=5.0)\n"
            "    except subprocess.TimeoutExpired:\n"
            "        try: grandchild.send_signal(signal.SIGINT); grandchild.wait(timeout=0.5)\n"
            "        except subprocess.TimeoutExpired:\n"
            "            try: grandchild.kill()\n"
            "            except ProcessLookupError: pass\n"
            "            grandchild.wait(timeout=1.0)\n"
            "    raise SystemExit(128 + signum)\n"
            "signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop); signal.pause()\n"
        )
        self.slow_watchdog.chmod(0o755)
        self.status = ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
        self.status_thread = threading.Thread(target=self.status.serve_forever, daemon=True)
        self.status_thread.start()

    def tearDown(self):
        self.status.shutdown()
        self.status.server_close()
        self.tmp.cleanup()

    def test_coherent_model_and_manifest_replacement_is_rejected(self):
        trusted_manifest_digest = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        with mock.patch.object(LAUNCHER, "EXPECTED_MANIFEST_SHA256", trusted_manifest_digest, create=True):
            self.assertEqual(LAUNCHER._validate_artifact(str(self.model_dir), self.manifest)["total_files"], 17)

            replacement = b"evilmodel\n"
            (self.model_dir / "tokenizer.json").write_bytes(replacement)
            manifest = json.loads(self.manifest.read_text())
            tokenizer = next(item for item in manifest["files"] if item["path"] == "tokenizer.json")
            tokenizer["bytes"] = len(replacement)
            tokenizer["sha256"] = hashlib.sha256(replacement).hexdigest()
            self.manifest.write_text(json.dumps(manifest))

            with self.assertRaisesRegex(LAUNCHER.PrelaunchError, "manifest SHA-256"):
                LAUNCHER._validate_artifact(str(self.model_dir), self.manifest)

    def args(self, *, server_bin: Path | None = None, port: int = 0):
        if port == 0:
            with __import__("socket").socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        harness = (
            "import hashlib, importlib.util, pathlib, sys; "
            f"spec=importlib.util.spec_from_file_location('mtplx_test_launcher', {str(SCRIPT)!r}); "
            "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
            "module.EXPECTED_MANIFEST_SHA256=hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest(); "
            "raise SystemExit(module.main(sys.argv[2:]))"
        )
        return [
            sys.executable, "-c", harness, str(self.manifest),
            "--lease-name", "fixture-mtplx",
            "--model-id", "qwen3.8-27b-mtp-fast",
            "--model-dir", str(self.model_dir),
            "--manifest", str(self.manifest),
            "--min-free-gb", "16.0",
            "--host", "127.0.0.1",
            "--port", str(port),
            "--server-bin", str(server_bin or self.fake_server),
            "--state-dir", str(self.root / "leases"),
            "--status-url", f"http://127.0.0.1:{self.status.server_port}/admin/status",
        ]

    def run_args(self, *, server_bin: Path | None = None, port: int = 0):
        if port == 0:
            with __import__("socket").socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        return SimpleNamespace(
            lease_name="fixture-mtplx",
            model_id="qwen3.8-27b-mtp-fast",
            model_dir=str(self.model_dir),
            manifest=str(self.manifest),
            min_free_gb=16.0,
            host="127.0.0.1",
            port=port,
            server_bin=str(server_bin or self.fake_server),
            state_dir=str(self.root / "leases"),
            status_url=f"http://127.0.0.1:{self.status.server_port}/admin/status",
            status_api_key_env="CITADEL_ADMIN_API_KEY",
        )

    def wait_for(self, path: Path):
        deadline = time.time() + 5
        while time.time() < deadline:
            if path.exists():
                return
            time.sleep(0.02)
        self.fail(f"path did not appear: {path}")

    def start(self, *, child_signal_exit: str | None = None, server_bin: Path | None = None):
        process = subprocess.Popen(
            self.args(server_bin=server_bin),
            env={
                **os.environ,
                "FAKE_CHILD_LOG": str(self.child_log),
                "FAKE_CHILD_ENV_LOG": str(self.child_env_log),
                "FAKE_GRANDCHILD_PID_LOG": str(self.grandchild_pid_log),
                **({"FAKE_CHILD_SIGNAL_EXIT": child_signal_exit} if child_signal_exit else {}),
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.wait_for(self.root / "leases" / "fixture-mtplx.active.json")
        self.wait_for(self.child_log)
        return process

    def test_outer_shutdown_waits_for_slow_nested_watchdog_and_reaps_grandchild(self):
        process = self.start(server_bin=self.slow_watchdog)
        self.wait_for(self.grandchild_pid_log)
        grandchild_pid = int(self.grandchild_pid_log.read_text())
        try:
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=9), 0)
            process.communicate(timeout=1)
            with self.assertRaises(ProcessLookupError):
                os.kill(grandchild_pid, 0)
            last = json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())
            self.assertEqual(last["child_return_code"], 143)
            self.assertTrue(last["controlled_shutdown"])
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            try:
                os.kill(grandchild_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate(timeout=1)

    def stop(self, process):
        process.terminate()
        process.wait(timeout=5)
        process.communicate(timeout=1)

    def test_controlled_mtplx_mapped_exit_releases_same_lease_and_preserves_raw_rc(self):
        sentinel = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
        process = self.start(child_signal_exit="143")
        try:
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=5), 0)
            process.communicate(timeout=1)
            self.assertFalse((self.root / "leases" / "fixture-mtplx.active.json").exists())
            last = json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())
            self.assertEqual(last["state"], "released")
            self.assertEqual(last["child_return_code"], 143)
            self.assertEqual(last["shutdown_signal"], signal.SIGTERM)
            self.assertTrue(last["controlled_shutdown"])
            self.assertIsNone(sentinel.poll())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            sentinel.terminate()
            sentinel.wait(timeout=5)

    def test_spontaneous_mapped_exit_143_remains_failed(self):
        env = {
            **os.environ,
            "FAKE_CHILD_LOG": str(self.child_log),
            "FAKE_CHILD_ENV_LOG": str(self.child_env_log),
            "FAKE_CHILD_SPONTANEOUS_EXIT": "143",
        }
        result = subprocess.run(self.args(), env=env, text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        last = json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())
        self.assertEqual(last["state"], "failed")
        self.assertEqual(last["child_return_code"], 143)
        self.assertFalse(last.get("controlled_shutdown", False))

    def test_wrapper_signal_with_sigsegv_child_remains_failed(self):
        process = self.start(child_signal_exit="-11")
        process.send_signal(signal.SIGTERM)
        self.assertNotEqual(process.wait(timeout=5), 0)
        process.communicate(timeout=1)
        last = json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())
        self.assertEqual(last["state"], "failed")
        self.assertEqual(last["child_return_code"], -11)
        self.assertEqual(last["shutdown_signal"], signal.SIGTERM)
        self.assertFalse(last.get("controlled_shutdown", False))

    def test_controlled_shutdown_requires_signal_forwarding(self):
        self.assertFalse(LAUNCHER._is_controlled_shutdown(None, 143, None))
        self.assertFalse(LAUNCHER._is_controlled_shutdown(signal.SIGTERM, 130, None))
        self.assertTrue(LAUNCHER._is_controlled_shutdown(signal.SIGTERM, 143, None))

    def test_repeated_signal_cannot_relabel_first_forwarded_signal(self):
        class Child:
            def __init__(self):
                self.running = True
                self.sent = []

            def poll(self):
                return None if self.running else 0

            def send_signal(self, signum):
                self.sent.append(signum)
                self.running = False

        child = Child()
        signal_state = {"received": None, "forwarded_signal": None}
        installed = {}

        def install(signum, handler):
            installed[signum] = handler
            return signal.SIG_DFL

        with mock.patch.object(LAUNCHER.signal, "signal", side_effect=install):
            LAUNCHER._install_signal_handlers({"child": child}, signal_state)
        installed[signal.SIGTERM](signal.SIGTERM, None)
        installed[signal.SIGINT](signal.SIGINT, None)

        self.assertEqual(child.sent, [signal.SIGTERM])
        self.assertEqual(signal_state["forwarded_signal"], signal.SIGTERM)
        self.assertFalse(LAUNCHER._is_controlled_shutdown(signal_state["forwarded_signal"], 130, None))
        self.assertTrue(LAUNCHER._is_controlled_shutdown(signal_state["forwarded_signal"], 143, None))

    def test_popen_child_environment_names_this_wrapper_as_mtplx_parent(self):
        process = self.start()
        try:
            child_environment = json.loads(self.child_env_log.read_text())
            self.assertEqual(child_environment["parent_pid"], str(process.pid))
        finally:
            self.stop(process)

    def test_launcher_uses_exact_safe_mtplex_argv(self):
        process = self.start()
        try:
            argv = json.loads(self.child_log.read_text())
            self.assertEqual(argv[0], "serve")
            self.assertEqual(argv[argv.index("--model") + 1], str(self.model_dir))
            self.assertEqual(argv[argv.index("--profile") + 1], "turbo")
            self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")
            self.assertEqual(argv[argv.index("--model-id") + 1], "qwen3.8-27b-mtp-fast")
            self.assertIn("--mtp", argv)
            self.assertIn("--load-mtp", argv)
            self.assertEqual(argv[argv.index("--generation-mode") + 1], "mtp")
            self.assertEqual(argv[argv.index("--scheduler-mode") + 1], "serial")
            self.assertEqual(argv[argv.index("--batching-preset") + 1], "agent")
            self.assertEqual(argv[argv.index("--ssd-session-cache") + 1], "on")
            self.assertEqual(argv[argv.index("--reasoning") + 1], "auto")
            self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "medium")
            self.assertEqual(argv[argv.index("--fan-mode") + 1], "default")
            self.assertIn("--no-auth", argv)
            self.assertIn("--no-stats-footer", argv)
        finally:
            self.stop(process)

    def test_starting_receipt_is_published_before_popen(self):
        active_path = self.root / "leases" / "fixture-mtplx.active.json"
        observed: dict = {}
        promoted: dict = {}
        run_args = self.run_args()

        class FakeChild:
            pid = 4242
            returncode = 0

            def wait(self, timeout=None):
                promoted.update(json.loads(active_path.read_text()))
                return 0

        def fake_popen(argv, **_kwargs):
            observed.update(json.loads(active_path.read_text()))
            observed["popen_argv"] = argv
            return FakeChild()

        with (
            mock.patch.object(LAUNCHER, "EXPECTED_MANIFEST_SHA256", hashlib.sha256(self.manifest.read_bytes()).hexdigest()),
            mock.patch.object(LAUNCHER.subprocess, "Popen", side_effect=fake_popen),
        ):
            self.assertEqual(LAUNCHER.run(run_args), 0)

        self.assertEqual(observed["state"], "starting")
        self.assertEqual(observed["lease_name"], "fixture-mtplx")
        self.assertEqual(observed["model_id"], "qwen3.8-27b-mtp-fast")
        self.assertEqual(observed["port"], run_args.port)
        self.assertEqual(observed["wrapper_pid"], os.getpid())
        self.assertEqual(observed["wrapper_start_identity"].split(":", 1)[0], str(observed["wrapper_pid"]))
        self.assertIsNone(observed["child_pid"])
        self.assertIsNone(observed["child_start_identity"])
        self.assertEqual(observed["planned_argv"], observed["popen_argv"])
        self.assertEqual(observed["artifact"]["repository"], "Youssofal/Qwen3.8-27B-MTPLX-Bare-Speed")
        self.assertTrue(observed["acquired_at"])
        self.assertTrue(observed["starting_at"])
        self.assertEqual(promoted["state"], "active")
        self.assertEqual(promoted["child_pid"], 4242)
        self.assertEqual(promoted["child_start_identity"].split(":", 1)[0], "4242")
        self.assertFalse(active_path.exists())
        self.assertEqual(json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())["state"], "released")

    def test_popen_failure_removes_starting_receipt_and_releases_with_error(self):
        active_path = self.root / "leases" / "fixture-mtplx.active.json"

        def fail_popen(_argv, **_kwargs):
            self.assertTrue(active_path.exists())
            self.assertEqual(json.loads(active_path.read_text())["state"], "starting")
            raise OSError("fixture Popen failure")

        with (
            mock.patch.object(LAUNCHER, "EXPECTED_MANIFEST_SHA256", hashlib.sha256(self.manifest.read_bytes()).hexdigest()),
            mock.patch.object(LAUNCHER.subprocess, "Popen", side_effect=fail_popen),
            self.assertRaisesRegex(LAUNCHER.PrelaunchError, "OSError: fixture Popen failure"),
        ):
            LAUNCHER.run(self.run_args())

        self.assertFalse(active_path.exists())
        last = json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())
        self.assertEqual(last["state"], "released")
        self.assertIn("OSError: fixture Popen failure", last["error"])

    def test_preflight_failures_start_no_child_and_write_failed_receipt(self):
        cases = {
            "missing": lambda: (self.model_dir / "tokenizer.json").unlink(),
            "mismatch": lambda: (self.model_dir / "tokenizer.json").write_bytes(b"changed"),
            "low_ram": lambda: setattr(_StatusHandler, "payload", {"memory": {"free_gb": 1.0}, "active_lease": None}),
            "malformed_status": lambda: setattr(_StatusHandler, "payload", {"memory": {"free_gb": "unknown"}, "active_lease": None}),
            "remote_busy_lease": lambda: setattr(_StatusHandler, "payload", {"memory": {"free_gb": 32.0}, "active_lease": {"model_id": "other"}}),
            "bad_executable": lambda: None,
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                mutate()
                server_bin = self.root / "missing-executable" if name == "bad_executable" else self.fake_server
                result = subprocess.run(
                    self.args(server_bin=server_bin),
                    env={**os.environ, "FAKE_CHILD_LOG": str(self.child_log)},
                    text=True,
                    capture_output=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 64)
                self.assertFalse(self.child_log.exists())
                last = self.root / "leases" / "fixture-mtplx.last.json"
                self.wait_for(last)
                self.assertEqual(json.loads(last.read_text())["state"], "failed")
                if name in {"low_ram", "malformed_status", "remote_busy_lease"}:
                    _StatusHandler.payload = {"memory": {"free_gb": 32.0}, "active_lease": None}
                if name == "missing":
                    (self.model_dir / "tokenizer.json").write_bytes(self.FILES["tokenizer.json"])
                if name == "mismatch":
                    (self.model_dir / "tokenizer.json").write_bytes(self.FILES["tokenizer.json"])

    def test_busy_lease_starts_no_second_child_and_writes_failed_receipt(self):
        first = self.start()
        try:
            second = subprocess.run(
                self.args(),
                env={**os.environ, "FAKE_CHILD_LOG": str(self.child_log)},
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(second.returncode, 64)
            self.assertEqual(json.loads(second.stderr)["error"], "lease_busy")
            self.assertEqual(len(json.loads(self.child_log.read_text())), 29)
            self.assertEqual(json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())["state"], "failed")
        finally:
            self.stop(first)

    def test_active_receipt_matches_controller_ownership_contract(self):
        process = self.start()
        try:
            active = json.loads((self.root / "leases" / "fixture-mtplx.active.json").read_text())
            self.assertTrue({"state", "model_id", "child_pid", "port"} <= set(active))
            with (
                mock.patch.object(CONTROL, "plist_program_arguments", return_value=[
                    "wrapper", "--lease-name", "fixture-mtplx", "--model-id", "qwen3.8-27b-mtp-fast", "--state-dir", str(self.root / "leases"),
                ]),
                mock.patch.object(CONTROL, "port_listener_pids", return_value=[active["child_pid"]]),
            ):
                ownership = CONTROL.active_lease_receipt("ai.enterprise.mtplx-qwen38-fast", active["port"])
            self.assertTrue(ownership["ok"])
            self.assertEqual(ownership["model_id"], "qwen3.8-27b-mtp-fast")
        finally:
            self.stop(process)

    def test_term_forwards_to_owned_child_only_and_cleans_active_receipt(self):
        process = self.start()
        sentinel = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.pause()"])
        try:
            active = json.loads((self.root / "leases" / "fixture-mtplx.active.json").read_text())
            self.assertNotEqual(active["child_pid"], sentinel.pid)
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=5), 0)
            process.communicate(timeout=1)
            self.assertFalse((self.root / "leases" / "fixture-mtplx.active.json").exists())
            self.assertEqual(json.loads((self.root / "leases" / "fixture-mtplx.last.json").read_text())["state"], "released")
            self.assertIsNone(sentinel.poll())
        finally:
            sentinel.terminate()
            sentinel.wait(timeout=5)

    def test_parser_and_process_launch_reject_injection_and_broad_kill(self):
        result = subprocess.run(
            self.args() + ["--", "--shell", "echo PWNED"],
            env={**os.environ, "FAKE_CHILD_LOG": str(self.child_log)},
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 64)
        self.assertFalse(self.child_log.exists())
        source = SCRIPT.read_text()
        self.assertNotIn("shell=True", source)
        self.assertNotIn("pkill", source)
        self.assertNotIn("killall", source)
        self.assertNotIn("os.system", source)


if __name__ == "__main__":
    unittest.main()
