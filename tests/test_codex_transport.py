from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from lmo.codex_provider import CodexSubprocessTransport, ProtocolError


class CodexTransportSecurityTests(unittest.TestCase):
    def _transport(self, root: Path, source: str, **overrides):
        auth_home = root / "codex-home"
        auth_home.mkdir(exist_ok=True)
        script = root / "fake_app_server.py"
        script.write_text(source)
        executable = str(Path(sys.executable).resolve())
        argv = [executable, "-u", str(script)]
        options = {
            "enabled": True,
            "allowed_executables": [executable],
            "allowed_argv": [argv],
            "response_timeout": 1.0,
            "max_frame_bytes": 4096,
            "auth_home": auth_home,
        }
        options.update(overrides)
        launch_cwd = options.pop("cwd", root)
        return CodexSubprocessTransport(argv, cwd=launch_cwd, **options)

    @staticmethod
    def _echo_source() -> str:
        return (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    print(json.dumps({'id': req['id'], 'result': {'ok': True}}), flush=True)\n"
        )

    def test_disabled_by_default_never_spawns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "spawned"
            script = root / "fake_app_server.py"
            script.write_text(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('spawned')\n"
                "input()\n"
            )
            transport = CodexSubprocessTransport(
                [sys.executable, "-u", str(script)], cwd=root
            )
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertFalse(marker.exists())
            transport.close()

    def test_unapproved_executable_and_argv_are_rejected_before_popen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "spawned"
            script = root / "fake_app_server.py"
            script.write_text(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('spawned')\n"
                "input()\n"
            )
            executable = str(Path(sys.executable).resolve())
            argv = [executable, "-c", "pass"]
            auth_home = root / "codex-home"
            auth_home.mkdir()
            transport = CodexSubprocessTransport(
                argv,
                cwd=root,
                enabled=True,
                allowed_executables=[executable],
                allowed_argv=[[executable, "-u", str(script)]],
                auth_home=auth_home,
            )
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertFalse(marker.exists())
            transport.close()

    def test_cwd_symlink_retargeted_into_worktree_is_rejected_before_popen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            safe_cwd = root / "safe-cwd"
            safe_cwd.mkdir()
            cwd_link = root / "cwd-link"
            cwd_link.symlink_to(safe_cwd, target_is_directory=True)
            transport = self._transport(root, self._echo_source(), cwd=cwd_link)
            cwd_link.unlink()
            cwd_link.symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertIsNone(transport._process)
            transport.close()

    def test_relative_executable_is_rejected(self):
        with self.assertRaises(ValueError):
            CodexSubprocessTransport(
                ["python3", "-c", "pass"],
                enabled=True,
                allowed_executables=["python3"],
                allowed_argv=[["python3", "-c", "pass"]],
            )

    def test_environment_is_explicit_minimal_and_caller_allowlisted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = os.environ.get("OPENAI_API_KEY")
            os.environ["OPENAI_API_KEY"] = "CITADEL_TEST_SENTINEL"
            try:
                transport = self._transport(
                    root,
                    "import json, os, sys\n"
                    "for line in sys.stdin:\n"
                    "    req = json.loads(line)\n"
                    "    result = {'has_secret': 'OPENAI_API_KEY' in os.environ, 'path': bool(os.environ.get('PATH'))}\n"
                    "    print(json.dumps({'id': req['id'], 'result': result}), flush=True)\n",
                    env={"LANG": "C"},
                )
                self.assertIsInstance(transport.env, dict)
                self.assertNotIn("OPENAI_API_KEY", transport.env)
                self.assertEqual(transport.env["CODEX_HOME"], os.path.realpath(root / "codex-home"))
                result = transport.request("initialize")
                self.assertFalse(result["has_secret"])
                self.assertTrue(result["path"])
                transport.close()
            finally:
                if old is None:
                    os.environ.pop("OPENAI_API_KEY", None)
                else:
                    os.environ["OPENAI_API_KEY"] = old
            with self.assertRaises(ValueError):
                self._transport(root, self._echo_source(), env={"OPENAI_API_KEY": "nope"})

    def test_long_host_path_is_normalized_to_bounded_absolute_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = os.environ.get("PATH")
            long_path = os.pathsep.join(
                f"/opt/citadel/toolchain/{index}/" + ("nested/" * 8) + "bin"
                for index in range(48)
            )
            self.assertGreater(len(long_path), CodexSubprocessTransport.MAX_ENV_VALUE_LENGTH)
            os.environ["PATH"] = long_path
            try:
                transport = self._transport(root, self._echo_source())
                normalized = transport.env["PATH"]
                self.assertLessEqual(len(normalized), CodexSubprocessTransport.MAX_PATH_LENGTH)
                self.assertLessEqual(
                    len(normalized.split(os.pathsep)),
                    CodexSubprocessTransport.MAX_PATH_ENTRIES,
                )
                self.assertTrue(all(os.path.isabs(entry) for entry in normalized.split(os.pathsep)))
                self.assertEqual(transport.request("initialize"), {"ok": True})
                transport.close()
            finally:
                if old is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old

    def test_notification_is_demultiplexed_before_matching_response(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys\n"
                "req = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'jsonrpc': '2.0', 'method': 'account/updated', 'params': {'ok': True}}), flush=True)\n"
                "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'ok': True}}), flush=True)\n",
            )
            self.assertEqual(transport.request("account/read"), {"ok": True})
            notes = transport.drain_notifications()
            self.assertEqual(notes, ())
            transport.close()

    def test_server_request_is_denied_without_losing_response(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys\n"
                "req = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'jsonrpc': '2.0', 'id': 99, 'method': 'mcpServer/elicitation/request', 'params': {}}), flush=True)\n"
                "denial = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'denied': denial['error']['code']}}), flush=True)\n",
            )
            self.assertEqual(transport.request("account/read"), {"denied": -32601})
            transport.close()

    def test_unsafe_server_message_fails_closed_and_reaps_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys, time\n"
                "json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'jsonrpc': '2.0', 'id': 99, 'method': 'item/commandExecution/requestApproval', 'params': {}}), flush=True)\n"
                "time.sleep(10)\n",
            )
            with self.assertRaises(Exception):
                transport.request("turn/start")
            self.assertIsNone(transport._process)
            transport.close()

    def test_nested_tool_item_notification_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys, time\n"
                "json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'jsonrpc': '2.0', 'method': 'item/started', 'params': {'threadId': 't', 'turnId': 'u', 'item': {'type': 'commandExecution', 'id': 'i'}}}), flush=True)\n"
                "time.sleep(10)\n",
            )
            with self.assertRaises(Exception):
                transport.request("turn/start")
            self.assertIsNone(transport._process)
            transport.close()

    def test_mismatched_id_terminates_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys, time\n"
                "req = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'id': req['id'] + 1, 'result': {}}), flush=True)\n"
                "time.sleep(10)\n",
            )
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertIsNone(transport._process)
            transport.close()

    def test_duplicate_stale_id_terminates_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    json.loads(line)\n"
                "    print(json.dumps({'id': 1, 'result': {'ok': True}}), flush=True)\n",
            )
            self.assertEqual(transport.request("one"), {"ok": True})
            with self.assertRaises(ProtocolError):
                transport.request("two")
            self.assertIsNone(transport._process)
            transport.close()

    def test_thread_start_uses_extended_response_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys, time\n"
                "request = json.loads(sys.stdin.readline())\n"
                "time.sleep(0.25)\n"
                "print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], "
                "'result': {'thread': {'id': 'thread-1'}}}), flush=True)\n",
                response_timeout=0.1,
            )
            try:
                result = transport.request("thread/start", {})
                self.assertEqual(result["thread"]["id"], "thread-1")
            finally:
                transport.close()

    def test_thread_start_explicit_deadline_bounds_response_and_reaps_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import sys, time\n"
                "sys.stdin.readline()\n"
                "time.sleep(10)\n",
                response_timeout=0.1,
            )
            started = time.monotonic()
            try:
                with self.assertRaises(ProtocolError):
                    transport.request("thread/start", {}, deadline=started + 0.1)
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertIsNone(transport._process)
            finally:
                transport.close()

    def test_metadata_and_turn_start_keep_short_response_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for method in ("account/read", "turn/start"):
                with self.subTest(method=method):
                    transport = self._transport(
                        root,
                        "import json, sys, time\n"
                        "request = json.loads(sys.stdin.readline())\n"
                        "time.sleep(0.25)\n"
                        "print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], "
                        "'result': {'ok': True}}), flush=True)\n",
                        response_timeout=0.1,
                    )
                    try:
                        with self.assertRaises(ProtocolError):
                            transport.request(method, {})
                    finally:
                        transport.close()

    def test_hung_child_times_out_and_is_reaped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import sys, time\n"
                "sys.stdin.readline()\n"
                "time.sleep(10)\n",
                response_timeout=0.1,
            )
            started = time.monotonic()
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertIsNone(transport._process)
            transport.close()

    def test_explicit_deadline_bounds_response_wait(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import sys, time\n"
                "sys.stdin.readline()\n"
                "time.sleep(10)\n",
            )
            started = time.monotonic()
            with self.assertRaises(ProtocolError):
                transport.request("account/read", deadline=started + 0.1)
            self.assertLess(time.monotonic() - started, 1.0)
            transport.close()

    def test_default_transport_accepts_large_user_message_echo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import json, sys\n"
                "request = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'method': 'item/started', 'params': {'threadId': 't', 'turnId': 'u', 'item': "
                "{'type': 'userMessage', 'content': [{'type': 'text', 'text': 'x' * (2 * 1024 * 1024)}]}}}), flush=True)\n"
                "print(json.dumps({'id': request['id'], 'result': {'turn': {'id': 'u'}}}), flush=True)\n",
                max_frame_bytes=inspect.signature(CodexSubprocessTransport).parameters['max_frame_bytes'].default,
                response_timeout=5.0,
            )
            try:
                self.assertEqual(transport.request("turn/start", {"threadId": "t"}), {"turn": {"id": "u"}})
                notifications = transport.drain_notifications()
                self.assertEqual(len(notifications), 1)
                self.assertEqual(len(notifications[0]["params"]["item"]["content"][0]["text"]), 2 * 1024 * 1024)
            finally:
                transport.close()

    def test_giant_no_newline_frame_is_rejected_and_reaped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import sys, time\n"
                "sys.stdin.readline()\n"
                "sys.stdout.write('x' * 10000)\n"
                "sys.stdout.flush()\n"
                "time.sleep(10)\n",
                response_timeout=1.0,
                max_frame_bytes=128,
            )
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertIsNone(transport._process)
            transport.close()

    def test_malformed_frame_is_rejected_and_reaped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transport = self._transport(
                root,
                "import sys\n"
                "sys.stdin.readline()\n"
                "print('not-json', flush=True)\n",
            )
            with self.assertRaises(ProtocolError):
                transport.request("initialize")
            self.assertIsNone(transport._process)
            transport.close()

    def test_timeout_and_frame_bounds_are_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                self._transport(root, self._echo_source(), response_timeout=0.01)
            with self.assertRaises(ValueError):
                self._transport(root, self._echo_source(), max_frame_bytes=32)
            with self.assertRaises(ValueError):
                self._transport(root, self._echo_source(), turn_timeout=0.5)

    def test_reused_transport_retires_notifications_for_600_turns(self):
        source = """
import json, sys
previous = None
def send(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    send({'method': 'account/rateLimits/updated', 'params': {'rateLimits': {'primary': {'usedPercent': 10}}}})
    if previous:
        send({'method': 'item/agentMessage/delta', 'params': {**previous, 'delta': 'obsolete'}})
    if req['method'] == 'turn/start':
        owner = {'threadId': req['params']['threadId'], 'turnId': str(req['id'])}
        send({'method': 'item/agentMessage/delta', 'params': {**owner, 'delta': 'owned'}})
        send({'id': req['id'], 'result': {'turn': {'id': owner['turnId']}}})
        send({'method': 'turn/completed', 'params': {**owner, 'turn': {'id': owner['turnId'], 'status': 'completed'}}})
        previous = owner
    else:
        send({'id': req['id'], 'result': {'ok': True}})
"""
        with tempfile.TemporaryDirectory() as directory:
            transport = self._transport(Path(directory), source)
            try:
                for number in range(600):
                    self.assertEqual(transport.request("account/read"), {"ok": True})
                    thread_id = str(number // 2)
                    turn = transport.request("turn/start", {"threadId": thread_id})
                    events = list(transport.iter_turn_events(thread_id, turn["turn"]["id"]))
                    self.assertEqual(len(events), 2)
                    self.assertEqual(events[0]["params"]["delta"], "owned")
                    self.assertEqual(transport.drain_notifications(), ())
                    self.assertEqual(transport._notification_bytes, 0)
                    self.assertIsNone(transport._notification_thread)
            finally:
                transport.close()

    def test_owned_notification_count_and_byte_bounds(self):
        message = {"method": "item/agentMessage/delta", "params": {"threadId": "t", "turnId": "u", "delta": "x"}}
        for limit in ("count", "bytes"):
            with self.subTest(limit=limit):
                transport = CodexSubprocessTransport(["/bin/echo"])
                transport._notification_thread, transport._notification_turn = "t", "u"
                if limit == "bytes":
                    transport.MAX_PENDING_NOTIFICATION_BYTES = 2 * transport._notification_size(message)
                    count = 2
                else:
                    count = transport.MAX_PENDING_NOTIFICATIONS
                for _ in range(count):
                    transport._queue_notification(message)
                with self.assertRaises(ProtocolError):
                    transport._queue_notification(message)
                transport.close()
                self.assertEqual(transport._notification_bytes, 0)

    def test_closing_iterator_retires_pending_turn_events(self):
        transport = CodexSubprocessTransport(["/bin/echo"])
        transport._ensure_process = lambda: object()
        transport._notification_thread, transport._notification_turn = "t", "u"
        message = {"method": "item/agentMessage/delta", "params": {"threadId": "t", "turnId": "u", "delta": "x"}}
        transport._queue_notification(message)
        transport._queue_notification(message)
        events = transport.iter_turn_events("t", "u")
        self.assertEqual(next(events), message)
        events.close()
        self.assertEqual(transport.drain_notifications(), ())
        self.assertIsNone(transport._notification_turn)


class CodexTransportProcessGroupTests(unittest.TestCase):
    """A respawned child must be reaped as its own process group."""

    class _FakeProcess:
        def __init__(self, pid):
            self.pid = pid
            self.terminated = 0
            self.killed = 0
            self.stdin = self.stdout = self.stderr = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            self.terminated += 1

        def kill(self):
            self.killed += 1

    def _transport_with(self, process):
        transport = CodexSubprocessTransport(["/bin/echo"])
        transport._process = process
        return transport

    def test_close_process_signals_separate_process_group(self):
        process = self._FakeProcess(pid=4321)
        transport = self._transport_with(process)
        before = transport.recovery_generation
        with patch("lmo.codex_provider.os.getpgid", return_value=4321), patch(
            "lmo.codex_provider.os.getpgrp", return_value=1
        ), patch("lmo.codex_provider.os.killpg") as killpg:
            transport._close_process()

        self.assertEqual(
            [call.args for call in killpg.call_args_list],
            [(4321, signal.SIGTERM), (4321, signal.SIGKILL)],
        )
        # The group signal replaces the single-process fallback.
        self.assertEqual(process.terminated, 0)
        self.assertEqual(process.killed, 0)
        self.assertIsNone(transport._process)
        self.assertGreater(transport.recovery_generation, before)

    def test_close_process_never_signals_our_own_group(self):
        process = self._FakeProcess(pid=4321)
        transport = self._transport_with(process)
        with patch("lmo.codex_provider.os.getpgid", return_value=7), patch(
            "lmo.codex_provider.os.getpgrp", return_value=7
        ), patch("lmo.codex_provider.os.killpg") as killpg:
            transport._close_process()

        killpg.assert_not_called()
        self.assertEqual(process.terminated, 1)
        self.assertEqual(process.killed, 1)

    def test_close_process_falls_back_when_group_is_gone(self):
        process = self._FakeProcess(pid=4321)
        transport = self._transport_with(process)
        with patch("lmo.codex_provider.os.getpgid", return_value=4321), patch(
            "lmo.codex_provider.os.getpgrp", return_value=1
        ), patch(
            "lmo.codex_provider.os.killpg", side_effect=ProcessLookupError()
        ):
            transport._close_process()

        self.assertEqual(process.terminated, 1)
        self.assertEqual(process.killed, 1)


if __name__ == "__main__":
    unittest.main()
