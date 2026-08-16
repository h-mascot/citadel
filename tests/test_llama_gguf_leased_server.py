from __future__ import annotations

import json
import os
import ast
import hashlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "llama-gguf-leased-server.py"


class _StatusHandler(BaseHTTPRequestHandler):
    payload = {"memory": {"free_gb": 32.0}, "active_lease": None}
    authorization = None

    def do_GET(self):  # noqa: N802 - stdlib handler API
        type(self).authorization = self.headers.get("Authorization")
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


class LlamaGGUFLeasedServerCase(unittest.TestCase):
    def setUp(self):
        _StatusHandler.payload = {"memory": {"free_gb": 32.0}, "active_lease": None}
        _StatusHandler.authorization = None
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.model = self.root / "tiny.gguf"
        self.model.write_bytes(b"tiny model fixture")
        self.log = self.root / "children.log"
        self.fake_server = self.root / "fake-llama-server.py"
        self.fake_server.write_text(
            "#!/usr/bin/env python3\n"
            "import os, signal, sys, time\n"
            "with open(os.environ['FAKE_CHILD_LOG'], 'a', encoding='utf-8') as f:\n"
            "    f.write(repr(sys.argv[1:]) + '\\n')\n"
            "def stop(signum, frame):\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "signal.signal(signal.SIGINT, stop)\n"
            "while True:\n"
            "    time.sleep(0.05)\n"
        )
        self.fake_server.chmod(0o755)
        self.status_server = ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
        self.status_thread = threading.Thread(target=self.status_server.serve_forever, daemon=True)
        self.status_thread.start()

    def tearDown(self):
        self.status_server.shutdown()
        self.status_server.server_close()
        self.tmp.cleanup()

    def _wrapper_args(self):
        return [
            sys.executable,
            str(SCRIPT),
            "--lease-name",
            "qwen-shared",
            "--model-id",
            "qwen-test",
            "--model-path",
            str(self.model),
            "--expected-bytes",
            str(self.model.stat().st_size),
            "--expected-sha256",
            hashlib.sha256(self.model.read_bytes()).hexdigest(),
            "--min-free-gb",
            "1",
            "--server-bin",
            str(self.fake_server),
            "--state-dir",
            str(self.root / "leases"),
            "--status-url",
            f"http://127.0.0.1:{self.status_server.server_port}/admin/status",
        ]

    def _wait_for_lines(self, expected: int):
        deadline = time.time() + 5
        while time.time() < deadline:
            if self.log.exists() and len(self.log.read_text().splitlines()) >= expected:
                return
            time.sleep(0.02)
        self.fail(f"fake child did not start; stderr={getattr(self, 'first', None)!r}")

    def _wait_for_path(self, path: Path):
        deadline = time.time() + 5
        while time.time() < deadline:
            if path.exists():
                return
            time.sleep(0.02)
        self.fail(f"path did not appear: {path}")

    def _wait_for_pid_gone(self, pid: int):
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        self.fail(f"process did not exit: {pid}")

    def _start_wrapper(self, draft_mtp: bool = False):
        env = {**os.environ, "FAKE_CHILD_LOG": str(self.log)}
        args = self._wrapper_args()
        if draft_mtp:
            args.append("--draft-mtp")
        process = subprocess.Popen(args, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._wait_for_lines(1)
        return process

    def _stop_wrapper(self, process: subprocess.Popen[str]):
        process.terminate()
        returncode = process.wait(timeout=5)
        process.communicate(timeout=1)
        return returncode

    def test_lifetime_exclusivity_blocks_second_wrapper_before_child_start(self):
        env = {**os.environ, "FAKE_CHILD_LOG": str(self.log)}
        self.first = subprocess.Popen(self._wrapper_args(), env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self._wait_for_lines(1)
            self._wait_for_path(self.root / "leases" / "qwen-shared.active.json")
            second = subprocess.run(self._wrapper_args(), env=env, text=True, capture_output=True, timeout=5)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(json.loads(second.stderr)["error"], "lease_busy")
            self.assertEqual(len(self.log.read_text().splitlines()), 1)
        finally:
            self.first.terminate()
            self.first.wait(timeout=5)
            self.first.communicate(timeout=1)

    def test_sigkill_wrapper_does_not_release_child_lease(self):
        env = {**os.environ, "FAKE_CHILD_LOG": str(self.log)}
        first = subprocess.Popen(self._wrapper_args(), env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child_pid = None
        replacement = None
        try:
            self._wait_for_lines(1)
            active_path = self.root / "leases" / "qwen-shared.active.json"
            self._wait_for_path(active_path)
            child_pid = json.loads(active_path.read_text())["child_pid"]
            first.kill()
            first.wait(timeout=5)
            # The surviving child intentionally inherits the wrapper's stdio
            # descriptors.  Do not wait for pipe EOF while proving that the
            # child still owns the lease after the wrapper is gone.
            if first.stdout is not None:
                first.stdout.close()
            if first.stderr is not None:
                first.stderr.close()

            busy = subprocess.run(self._wrapper_args(), env=env, text=True, capture_output=True, timeout=5)
            self.assertEqual(busy.returncode, 64)
            self.assertEqual(json.loads(busy.stderr)["error"], "lease_busy")
            self.assertEqual(len(self.log.read_text().splitlines()), 1)

            os.kill(child_pid, signal.SIGTERM)
            self._wait_for_pid_gone(child_pid)

            replacement = self._start_wrapper()
            self._wait_for_lines(2)
        finally:
            if replacement is not None:
                self._stop_wrapper(replacement)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if first.poll() is None:
                first.kill()
                first.wait(timeout=5)
            for stream in (first.stdout, first.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    def test_exact_server_argv_includes_draft_flag_only_when_requested(self):
        process = self._start_wrapper(draft_mtp=True)
        try:
            argv = ast.literal_eval(self.log.read_text().splitlines()[0])
            pinned_model = Path(argv[argv.index("--model") + 1])
            original_inode = self.model.stat().st_ino
            pinned_inode = pinned_model.stat().st_ino
            original_bytes = self.model.read_bytes()
            self.assertEqual(pinned_model.parent, self.root / "leases")
            self.assertNotEqual(pinned_model, self.model)
            self.assertNotEqual(pinned_inode, original_inode)
            self.assertEqual(pinned_model.read_bytes(), original_bytes)
            replacement = self.root / "replacement.gguf"
            replacement.write_bytes(b"replaced model fixture")
            os.replace(replacement, self.model)
            self.assertEqual(self.model.read_bytes(), b"replaced model fixture")
            self.assertEqual(pinned_model.stat().st_ino, pinned_inode)
            self.assertEqual(pinned_model.read_bytes(), original_bytes)
            self.assertEqual(
                argv,
                [
                    "--model",
                    str(pinned_model),
                    "--alias",
                    "qwen-test",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "18090",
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
                    "--spec-type",
                    "draft-mtp",
                ],
            )
        finally:
            self._stop_wrapper(process)
        self.assertFalse(pinned_model.exists())
        self.log.write_text("")
        process = self._start_wrapper(draft_mtp=False)
        try:
            argv = ast.literal_eval(self.log.read_text().splitlines()[0])
            self.assertNotIn("--spec-type", argv)
        finally:
            self._stop_wrapper(process)

    def test_pinned_model_is_immutable_snapshot_of_validated_bytes(self):
        process = self._start_wrapper()
        try:
            argv = ast.literal_eval(self.log.read_text().splitlines()[0])
            pinned_model = Path(argv[argv.index("--model") + 1])
            original_bytes = self.model.read_bytes()
            self.model.write_bytes(b"X" * len(original_bytes))
            self.assertNotEqual(self.model.read_bytes(), original_bytes)
            self.assertEqual(pinned_model.read_bytes(), original_bytes)
            self.assertNotEqual(pinned_model.stat().st_ino, self.model.stat().st_ino)
        finally:
            self._stop_wrapper(process)

    def test_glob_lease_name_cannot_delete_unrelated_pin(self):
        state_dir = self.root / "leases"
        state_dir.mkdir()
        unrelated_pin = state_dir / ".other.dead.model.pin"
        unrelated_pin.write_bytes(b"unrelated")
        args = self._wrapper_args()
        args[args.index("--lease-name") + 1] = "*"
        args[args.index("--model-path") + 1] = str(self.root / "missing.gguf")
        result = subprocess.run(
            args,
            env={**os.environ, "FAKE_CHILD_LOG": str(self.log)},
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 64)
        self.assertTrue(unrelated_pin.exists())
        self.assertIn("lease-name", result.stderr)

    def test_ram_status_and_artifact_failures_start_no_child(self):
        cases = [
            ("ram", {"memory": {"free_gb": 0.5}, "active_lease": None}, None),
            ("status", {"memory": {"free_gb": "unknown"}, "active_lease": None}, None),
            ("artifact", _StatusHandler.payload, str(self.model.stat().st_size + 1)),
        ]
        for name, payload, expected_bytes in cases:
            with self.subTest(name=name):
                active_path = self.root / "leases" / "qwen-shared.active.json"
                last_path = self.root / "leases" / "qwen-shared.last.json"
                active_path.unlink(missing_ok=True)
                last_path.unlink(missing_ok=True)
                _StatusHandler.payload = payload
                args = self._wrapper_args()
                if expected_bytes is not None:
                    args[args.index("--expected-bytes") + 1] = expected_bytes
                result = subprocess.run(
                    args,
                    env={**os.environ, "FAKE_CHILD_LOG": str(self.log)},
                    text=True,
                    capture_output=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 64)
                self.assertTrue(result.stderr.startswith('{"error":"'))
                self.assertFalse(self.log.exists())
                self.assertFalse(active_path.exists())
                self.assertEqual(json.loads(last_path.read_text())["state"], "failed")
        _StatusHandler.payload = {"memory": {"free_gb": 32.0}, "active_lease": None}

    def test_signal_cleanup_removes_active_and_writes_last_receipt(self):
        process = self._start_wrapper()
        state_dir = self.root / "leases"
        active_path = state_dir / "qwen-shared.active.json"
        last_path = state_dir / "qwen-shared.last.json"
        self._wait_for_path(active_path)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=5), 0)
        process.communicate(timeout=1)
        self.assertFalse(active_path.exists())
        last = json.loads(last_path.read_text())
        self.assertEqual(last["state"], "released")
        self.assertEqual(last["child_return_code"], 0)
        self.assertIsNotNone(last["released_at"])

    def test_status_gate_uses_bearer_token_from_named_environment_variable(self):
        with mock.patch.dict(os.environ, {"CITADEL_ADMIN_API_KEY": "fixture-admin-token"}):
            process = self._start_wrapper()
        try:
            self.assertEqual(_StatusHandler.authorization, "Bearer fixture-admin-token")
        finally:
            self._stop_wrapper(process)


if __name__ == "__main__":
    unittest.main()
