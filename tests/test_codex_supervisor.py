import unittest

from lmo.codex_supervisor import (
    CodexProfileSupervisor,
    ProfileProtocolState,
    ProfileState,
    ProtocolMismatch,
)
from lmo.config import CodexProfile, CodexTransport


def profile(*, enabled=True, kind="stdio"):
    transport = (
        CodexTransport(kind="stdio", argv=("/bin/codex", "app-server"), cwd="/tmp")
        if kind == "stdio"
        else CodexTransport(kind="unix", socket_path="/tmp/codex.sock")
    )
    return CodexProfile(
        id="profile-a",
        authorization_group="henry-authorized",
        auth_home="/tmp/codex-profile-a",
        transport=transport,
        enabled=enabled,
    )


class CodexSupervisorTests(unittest.TestCase):
    class Process:
        def __init__(self):
            self.terminated = False
            self.killed = False

        def poll(self):
            return None if not self.terminated and not self.killed else 0

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.killed = True

    def test_disabled_profile_never_starts(self):
        calls = []
        supervisor = CodexProfileSupervisor(profile(enabled=False), launcher=lambda _: calls.append(1))
        self.assertFalse(supervisor.start())
        self.assertEqual(supervisor.state, ProfileState.DISABLED)
        self.assertEqual(calls, [])

    def test_one_process_and_auth_home_per_profile(self):
        handles = []
        supervisor = CodexProfileSupervisor(
            profile(),
            launcher=lambda spec: handles.append(spec) or object(),
            protocol=lambda _handle: ProfileProtocolState({"codexHome": "/tmp/codex-profile-a", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}, {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True}),
        )
        self.assertTrue(supervisor.start())
        self.assertEqual(len(handles), 1)
        self.assertEqual(supervisor.profile.auth_home, "/tmp/codex-profile-a")
        self.assertTrue(supervisor.start())
        self.assertEqual(len(handles), 1)

    def test_missing_auth_never_prompts_or_opens_browser(self):
        prompts = []
        process = self.Process()
        supervisor = CodexProfileSupervisor(
            profile(),
            launcher=lambda _spec: process,
            protocol=lambda _handle: ProfileProtocolState({"codexHome": "/tmp/codex-profile-a", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}, {"account": None, "requiresOpenaiAuth": True}),
            prompt=lambda: prompts.append(1),
        )
        self.assertFalse(supervisor.start())
        self.assertEqual(supervisor.state, ProfileState.ENROLLMENT_REQUIRED)
        self.assertEqual(prompts, [])
        self.assertTrue(process.terminated)

    def test_codex_home_mismatch_fails_closed(self):
        supervisor = CodexProfileSupervisor(
            profile(),
            launcher=lambda _spec: object(),
            protocol=lambda _handle: ProfileProtocolState({"codexHome": "/tmp/wrong-home", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}, {"account": {"type": "chatgpt"}}),
        )
        with self.assertRaises(ProtocolMismatch):
            supervisor.start()
        self.assertEqual(supervisor.state, ProfileState.UNAVAILABLE)

    def test_malformed_initialize_response_fails_closed(self):
        supervisor = CodexProfileSupervisor(
            profile(),
            launcher=lambda _spec: object(),
            protocol=lambda _handle: ProfileProtocolState({"codexHome": "/tmp/codex-profile-a"}, {"account": {"type": "chatgpt"}}),
        )
        with self.assertRaises(ProtocolMismatch):
            supervisor.start()
        self.assertEqual(supervisor.state, ProfileState.UNAVAILABLE)

    def test_restart_delays_are_bounded(self):
        supervisor = CodexProfileSupervisor(profile(), launcher=lambda _spec: object())
        self.assertEqual(supervisor.restart_delays, (1.0, 2.0, 5.0, 30.0))

    def test_stop_terminates_and_reaps_owned_process(self):
        process = self.Process()
        supervisor = CodexProfileSupervisor(
            profile(),
            launcher=lambda _spec: process,
            protocol=lambda _handle: ProfileProtocolState({"codexHome": "/tmp/codex-profile-a", "platformFamily": "unix", "platformOs": "macos", "userAgent": "codex-test"}, {"account": {"type": "chatgpt"}}),
        )
        self.assertTrue(supervisor.start())
        supervisor.stop()
        self.assertTrue(process.terminated)


if __name__ == "__main__":
    unittest.main()
