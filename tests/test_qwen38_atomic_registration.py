from __future__ import annotations

import argparse
import importlib.util
import json
import plistlib
import stat
import subprocess
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

import lmo.residency as residency
from lmo.config import Policy
from lmo.residency import prepare_load_scope
from lmo.server import LMOHandler


ROOT = Path(__file__).parents[1]
CONTROL_PATH = ROOT / "scripts" / "launchd-model-service-control.py"
SPEC = importlib.util.spec_from_file_location("launchd_model_service_control", CONTROL_PATH)
assert SPEC is not None and SPEC.loader is not None
CONTROL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONTROL)


class _Store:
    def __init__(self) -> None:
        self.updates: list[tuple[str, dict]] = []

    def update_model_payload(self, model_id: str, **fields) -> None:
        self.updates.append((model_id, fields))


class _MutableStore:
    def __init__(self, records: list[dict]) -> None:
        self.records = {record["id"]: dict(record) for record in records}

    def load_catalog(self) -> list[dict]:
        return [dict(record) for record in self.records.values()]

    def update_model_payload(self, model_id: str, **fields) -> None:
        self.records[model_id].update(fields)

    def try_begin_request(self, model_id: str, _max_concurrent: int, **_kwargs) -> dict:
        record = self.records[model_id]
        record["active_requests"] = int(record.get("active_requests", 0) or 0) + 1
        record["state"] = "busy"
        return {"ok": True, "active_requests": record["active_requests"]}


class AtomicScopeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.target = {
            "id": "llama-qwen38/qwen38-27b-ad-iq3s",
            "provider": "llama-qwen38",
            "endpoint": "http://127.0.0.1:18090/v1",
            "route_model": "qwen38-27b-ad-iq3s",
            "active_requests": 0,
        }
        self.peer = {
            "id": "llama-qwen38/qwen38-27b-ad-iq2s",
            "provider": "llama-qwen38",
            "endpoint": "http://127.0.0.1:18090/v1",
            "route_model": "qwen38-27b-ad-iq2s",
            "active_requests": 0,
            "healthy": True,
            "loaded": True,
            "state": "ready",
        }
        self.policy = Policy(unload_scope="endpoint")

    def test_busy_peer_blocks_switch_without_state_mutation(self) -> None:
        store = _Store()
        self.peer["active_requests"] = 1
        result = prepare_load_scope(store, [self.target, self.peer], self.target, self.policy)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "residency_scope_busy")
        self.assertEqual(result["conflicts"], [{"model_id": self.peer["id"], "active_requests": 1}])
        self.assertEqual(store.updates, [])

    def test_idle_peer_is_marked_cold_before_switch(self) -> None:
        store = _Store()
        result = prepare_load_scope(store, [self.target, self.peer], self.target, self.policy)
        self.assertTrue(result["ok"])
        self.assertEqual(result["transitioned_to_cold"], [self.peer["id"]])
        self.assertEqual(store.updates[0][0], self.peer["id"])
        self.assertEqual(
            store.updates[0][1],
            {
                "healthy": False,
                "loaded": False,
                "state": "cold",
                "error": None,
                "last_unload_reason": f"exclusive_scope_switch_to:{self.target['id']}",
            },
        )

    def test_request_admission_and_scope_switch_share_one_lock(self) -> None:
        store = _MutableStore([self.target, self.peer])
        handler = object.__new__(LMOHandler)
        handler.server = SimpleNamespace(store=store, load_lock=threading.Lock())

        admitted = handler._try_begin_request_guarded(self.peer, 1, {}, {}, True)
        self.assertTrue(admitted["ok"])
        with handler.server.load_lock:
            switch = prepare_load_scope(store, store.load_catalog(), self.target, self.policy)
        self.assertFalse(switch["ok"])
        self.assertEqual(switch["reason"], "residency_scope_busy")

    def test_stale_peer_admission_retries_after_switch_marks_it_cold(self) -> None:
        store = _MutableStore([self.target, self.peer])
        handler = object.__new__(LMOHandler)
        handler.server = SimpleNamespace(store=store, load_lock=threading.Lock())

        with handler.server.load_lock:
            switch = prepare_load_scope(store, store.load_catalog(), self.target, self.policy)
        self.assertTrue(switch["ok"])
        admitted = handler._try_begin_request_guarded(self.peer, 1, {}, {}, True)
        self.assertFalse(admitted["ok"])
        self.assertEqual(admitted["reason"], "residency_changed")

    def test_failed_target_load_probes_and_restores_still_running_peer(self) -> None:
        store = _MutableStore([self.target, self.peer])
        managed_policy = Policy(unload_scope="endpoint", load_command=["/usr/bin/false"])
        with (
            mock.patch.object(residency, "ensure_ready", return_value={"ok": False, "stage": "load"}),
            mock.patch.object(residency, "health_check", return_value={"ok": True, "models": [self.peer["route_model"]]}),
        ):
            result = residency.ensure_ready_in_scope(store, self.target, managed_policy)
        self.assertFalse(result["ok"])
        self.assertTrue(result["exclusive_scope_reconciliation"][0]["restored_ready"])
        restored = store.records[self.peer["id"]]
        self.assertTrue(restored["healthy"])
        self.assertTrue(restored["loaded"])
        self.assertEqual(restored["state"], "ready")

    def test_target_load_exception_still_reconciles_peer_state(self) -> None:
        store = _MutableStore([self.target, self.peer])
        managed_policy = Policy(unload_scope="endpoint", load_command=["/usr/bin/false"])
        with (
            mock.patch.object(residency, "ensure_ready", side_effect=RuntimeError("fixture launch error")),
            mock.patch.object(residency, "health_check", return_value={"ok": True, "models": [self.peer["route_model"]]}),
        ):
            result = residency.ensure_ready_in_scope(store, self.target, managed_policy)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "load_exception")
        self.assertTrue(result["exclusive_scope_reconciliation"][0]["restored_ready"])
        self.assertEqual(store.records[self.peer["id"]]["state"], "ready")

    def test_missing_load_command_does_not_mutate_peer_state(self) -> None:
        store = _MutableStore([self.target, self.peer])

        result = residency.ensure_ready_in_scope(store, self.target, self.policy)

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_load_command_configured")
        peer = store.records[self.peer["id"]]
        self.assertTrue(peer["healthy"])
        self.assertTrue(peer["loaded"])
        self.assertEqual(peer["state"], "ready")


class AtomicLaunchControlCase(unittest.TestCase):
    def _args(self) -> argparse.Namespace:
        return argparse.Namespace(
            label="ai.enterprise.llama-qwen38-iq3s",
            endpoint="http://127.0.0.1:18090/v1",
            model="qwen38-27b-ad-iq3s",
            port=18090,
            exclusive_label=[
                "ai.enterprise.llama-qwen38-iq2s",
                "ai.enterprise.llama-qwen38-iq3s",
            ],
            timeout=1.0,
            command_timeout=1.0,
        )

    def test_load_boots_out_sibling_before_target(self) -> None:
        commands: list[list[str]] = []

        def fake_run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        def fake_print(label: str) -> dict:
            return {"ok": label == "ai.enterprise.llama-qwen38-iq2s", "returncode": 0}

        with (
            mock.patch.object(CONTROL, "endpoint_healthy", return_value={"ok": False}),
            mock.patch.object(CONTROL, "launchctl_print", side_effect=fake_print),
            mock.patch.object(CONTROL, "wait_port_closed", return_value={"ok": True, "port": 18090, "listeners": []}),
            mock.patch.object(CONTROL, "wait_healthy", return_value={"ok": True}),
            mock.patch.object(CONTROL, "run", side_effect=fake_run),
        ):
            result = CONTROL.action_load(self._args())

        self.assertTrue(result["ok"])
        actions = [(argv[1], argv[-1]) for argv in commands]
        self.assertEqual(actions[0][0], "bootout")
        self.assertIn("ai.enterprise.llama-qwen38-iq2s.plist", actions[0][1])
        self.assertEqual(actions[1][0], "bootstrap")
        self.assertIn("ai.enterprise.llama-qwen38-iq3s.plist", actions[1][1])
        self.assertEqual(actions[2][1], f"{CONTROL.gui_domain()}/ai.enterprise.llama-qwen38-iq3s")

    def test_healthy_owned_endpoint_short_circuits(self) -> None:
        with (
            mock.patch.object(CONTROL, "endpoint_healthy", return_value={"ok": True, "models": ["qwen38-27b-ad-iq3s"]}),
            mock.patch.object(CONTROL, "launchctl_print", return_value={"ok": True, "returncode": 0}),
            mock.patch.object(CONTROL, "active_lease_receipt", return_value={"ok": True, "model_id": "qwen38-27b-ad-iq3s"}),
            mock.patch.object(CONTROL, "run") as run_mock,
        ):
            result = CONTROL.action_load(self._args())
        self.assertTrue(result["ok"])
        self.assertTrue(result["already_healthy"])
        run_mock.assert_not_called()

    def test_nonleased_plist_is_reported_unowned_without_crashing(self) -> None:
        with mock.patch.object(CONTROL, "plist_program_arguments", return_value=["/usr/bin/example", "--model", "legacy-model"]):
            ownership = CONTROL.active_lease_receipt("legacy-model-service", 18001)
        self.assertFalse(ownership["ok"])
        self.assertEqual(ownership["reason"], "lease_metadata_missing")

    def test_model_alias_match_accepts_only_exact_name_or_path_suffix(self) -> None:
        expected = "org/qwen38-27b-ad-iq3s"
        self.assertTrue(CONTROL._model_alias_match(expected, "/models/qwen38-27b-ad-iq3s"))
        self.assertFalse(CONTROL._model_alias_match(expected, "qwen38-27b-ad-iq3s-other"))

    def test_healthy_unowned_endpoint_fails_closed(self) -> None:
        with (
            mock.patch.object(CONTROL, "endpoint_healthy", return_value={"ok": True, "models": ["qwen38-27b-ad-iq3s"]}),
            mock.patch.object(CONTROL, "launchctl_print", return_value={"ok": False, "returncode": 1}),
            mock.patch.object(CONTROL, "active_lease_receipt", return_value={"ok": False, "reason": "missing receipt"}),
            mock.patch.object(CONTROL, "wait_port_closed", return_value={"ok": False, "port": 18090, "listeners": [777]}),
            mock.patch.object(CONTROL, "run") as run_mock,
        ):
            result = CONTROL.action_load(self._args())
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "exclusive_endpoint_still_listening")
        run_mock.assert_not_called()

    def test_failed_target_load_restores_previously_running_sibling(self) -> None:
        commands: list[list[str]] = []

        def fake_run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        def fake_print(label: str) -> dict:
            return {"ok": label == "ai.enterprise.llama-qwen38-iq2s", "returncode": 0}

        with (
            mock.patch.object(CONTROL, "endpoint_healthy", return_value={"ok": False}),
            mock.patch.object(CONTROL, "launchctl_print", side_effect=fake_print),
            mock.patch.object(CONTROL, "wait_port_closed", return_value={"ok": True, "port": 18090, "listeners": []}),
            mock.patch.object(CONTROL, "wait_healthy", side_effect=[{"ok": False}, {"ok": True}]),
            mock.patch.object(CONTROL, "expected_model_from_plist", return_value="qwen38-27b-ad-iq2s"),
            mock.patch.object(CONTROL, "run", side_effect=fake_run),
        ):
            result = CONTROL.action_load(self._args())

        self.assertFalse(result["ok"])
        self.assertTrue(result["rollback"][0]["ok"])
        self.assertEqual(result["rollback"][0]["model"], "qwen38-27b-ad-iq2s")
        self.assertEqual(commands[-2][1], "bootstrap")
        self.assertIn("ai.enterprise.llama-qwen38-iq2s.plist", commands[-2][-1])
        self.assertEqual(commands[-1][-1], f"{CONTROL.gui_domain()}/ai.enterprise.llama-qwen38-iq2s")

    def test_load_fails_closed_when_shared_port_remains_occupied(self) -> None:
        commands: list[list[str]] = []

        def fake_run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            mock.patch.object(CONTROL, "endpoint_healthy", return_value={"ok": False}),
            mock.patch.object(CONTROL, "launchctl_print", return_value={"ok": False, "returncode": 1}),
            mock.patch.object(CONTROL, "wait_port_closed", return_value={"ok": False, "port": 18090, "listeners": [777]}),
            mock.patch.object(CONTROL, "run", side_effect=fake_run),
        ):
            result = CONTROL.action_load(self._args())

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "exclusive_endpoint_still_listening")
        self.assertEqual(commands, [])


class WarmModelContractCase(unittest.TestCase):
    def test_openai_warmup_omits_temperature_for_compatibility(self) -> None:
        captured: dict[str, object] = {}

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'{"ok": true}'

        def fake_request(url: str, *, data: bytes, headers: dict, method: str):
            captured["url"] = url
            captured["payload"] = json.loads(data.decode())
            captured["headers"] = headers
            captured["method"] = method
            return object()

        with (
            mock.patch.object(residency.urllib.request, "Request", side_effect=fake_request),
            mock.patch.object(residency.urllib.request, "urlopen", return_value=Response()),
        ):
            result = residency.warm_model("http://127.0.0.1:18096/v1", "model-path", prompt="warm")

        self.assertTrue(result["ok"])
        self.assertEqual(captured["url"], "http://127.0.0.1:18096/v1/chat/completions")
        self.assertEqual(captured["method"], "POST")
        payload = cast(dict[str, object], captured["payload"])
        self.assertEqual(payload["model"], "model-path")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "warm"}])
        self.assertEqual(payload["max_tokens"], 16)
        self.assertNotIn("temperature", payload)
        self.assertFalse(payload["stream"])

    def test_openai_warmup_applies_explicit_greedy_params(self) -> None:
        captured: dict[str, object] = {}

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'{"ok": true}'

        def fake_request(url: str, *, data: bytes, headers: dict, method: str):
            captured["url"] = url
            captured["payload"] = json.loads(data.decode())
            captured["headers"] = headers
            captured["method"] = method
            return object()

        with (
            mock.patch.object(residency.urllib.request, "Request", side_effect=fake_request),
            mock.patch.object(residency.urllib.request, "urlopen", return_value=Response()),
        ):
            result = residency.warm_model(
                "http://127.0.0.1:18096/v1",
                "model-path",
                prompt="warm",
                extra_params={"temperature": 0},
            )

        self.assertTrue(result["ok"])
        payload = cast(dict[str, object], captured["payload"])
        self.assertEqual(payload["temperature"], 0)
        self.assertEqual(payload["model"], "model-path")
        self.assertFalse(payload["stream"])


class AtomicRegistrationContractCase(unittest.TestCase):
    EXPECTED = {
        "iq2s": {
            "label": "ai.enterprise.llama-qwen38-iq2s",
            "model": "qwen38-27b-ad-iq2s",
            "bytes": "11141912032",
            "sha256": "d416fa422c9035605c778f60d90a94b288c38b4f9ec2126b58ef938ce8d5f716",
            "draft_mtp": False,
        },
        "iq3s": {
            "label": "ai.enterprise.llama-qwen38-iq3s",
            "model": "qwen38-27b-ad-iq3s",
            "bytes": "13838267872",
            "sha256": "3e30f93acafc11705a8e4891a0b2aa3c138ffcaf2ca832b1c6a11ea4b5b7b620",
            "draft_mtp": True,
        },
    }

    def test_config_registers_only_qualification_pass_packages(self) -> None:
        config = json.loads((ROOT / "config" / "enterprise.example.json").read_text())
        endpoint = next(item for item in config["endpoints"] if item["name"] == "llama-qwen38")
        models = [item["model"] for item in self.EXPECTED.values()]
        self.assertEqual(endpoint["allowed_models"], models)
        self.assertEqual(endpoint["static_models"], models)
        aliases = {name: value for name, value in config["model_aliases"].items() if name.startswith("qwen38/atomic-")}
        self.assertEqual(set(aliases), {"qwen38/atomic-iq2s", "qwen38/atomic-iq3s"})
        policies = {name: value for name, value in config["policies"].items() if name.startswith("llama-qwen38/")}
        self.assertEqual(set(policies), {f"llama-qwen38/{model}" for model in models})
        labels = {item["label"] for item in self.EXPECTED.values()}
        for policy in policies.values():
            command = policy["load_command"]
            configured_exclusives = {
                command[index + 1]
                for index, value in enumerate(command)
                if value == "--exclusive-label"
            }
            self.assertEqual(configured_exclusives, labels)
            self.assertEqual(policy["unload_scope"], "endpoint")
            self.assertEqual(policy["max_resident_models"], 1)

    def test_load_commands_match_iq2_and_iq3_load_budgets(self) -> None:
        config = json.loads((ROOT / "config" / "enterprise.example.json").read_text())
        policies = {
            name.rsplit("/", 1)[-1]: policy
            for name, policy in config["policies"].items()
            if name.startswith("llama-qwen38/")
        }

        def command_timeout(policy: dict) -> str:
            command = policy["load_command"]
            return command[command.index("--timeout") + 1]

        self.assertEqual(command_timeout(policies["qwen38-27b-ad-iq2s"]), "600")
        self.assertEqual(command_timeout(policies["qwen38-27b-ad-iq3s"]), "900")
        self.assertEqual(policies["qwen38-27b-ad-iq2s"]["load_timeout_seconds"], 900)
        self.assertEqual(policies["qwen38-27b-ad-iq3s"]["load_timeout_seconds"], 900)

    def test_launchagents_share_one_artifact_verified_lease(self) -> None:
        lease_names = set()
        ports = set()
        for suffix, expected in self.EXPECTED.items():
            path = ROOT / "packaging" / "launchd" / f"ai.enterprise.llama-qwen38-{suffix}.plist"
            with path.open("rb") as stream:
                plist = plistlib.load(stream)
            argv = [str(value) for value in plist["ProgramArguments"]]
            wrapper = ROOT / "scripts" / Path(argv[0]).name
            self.assertTrue(wrapper.stat().st_mode & stat.S_IXUSR, f"{wrapper} must be executable by owner")
            self.assertEqual(plist["Label"], expected["label"])
            self.assertFalse(plist["KeepAlive"])
            self.assertFalse(plist["RunAtLoad"])
            self.assertEqual(argv[argv.index("--model-id") + 1], expected["model"])
            self.assertEqual(argv[argv.index("--expected-bytes") + 1], expected["bytes"])
            self.assertEqual(argv[argv.index("--expected-sha256") + 1], expected["sha256"])
            self.assertEqual("--draft-mtp" in argv, expected["draft_mtp"])
            lease_names.add(argv[argv.index("--lease-name") + 1])
            ports.add(argv[argv.index("--port") + 1])
        self.assertEqual(lease_names, {"qwen38-27b-atomic"})
        self.assertEqual(ports, {"18090"})


if __name__ == "__main__":
    unittest.main()
