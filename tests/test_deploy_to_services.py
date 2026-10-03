from pathlib import Path
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import plistlib


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-to-services.sh"
RUNTIME_DIR_HELPER = ROOT / "scripts" / "ensure_codex_runtime_dirs.py"


class DeployToServicesCliTests(unittest.TestCase):
    def test_production_config_uses_one_proxy_auth_environment_name(self):
        config = json.loads(
            (ROOT / "config" / "enterprise.example.json").read_text()
        )

        self.assertEqual(config["proxy_api_key_env"], "CITADEL_PROXY_API_KEY")
        self.assertEqual(
            config["fleet_sync"]["proxy_api_key_env"],
            config["proxy_api_key_env"],
        )

    def test_help_exposes_promote_rollback_and_status_commands(self):
        result = subprocess.run(
            ["bash", str(SCRIPT), "--help"],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("promote", "rollback", "status"):
            self.assertIn(command, result.stdout)

    def test_chat_smoke_disables_reasoning_for_visible_output(self):
        self.assertIn('"thinking": {"type": "disabled"}', SCRIPT.read_text())

    def test_runtime_dir_helper_preserves_existing_parent_permissions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            parent = root / "shared"
            parent.mkdir()
            parent.chmod(0o755)
            config = root / "config.json"
            cwd = parent / "runtime" / "personal"
            config.write_text(
                json.dumps(
                    {
                        "providers": {
                            "openai-codex": {
                                "enabled": True,
                                "profiles": {
                                    "personal": {
                                        "enabled": True,
                                        "transport": {"cwd": str(cwd)},
                                    }
                                },
                            }
                        }
                    }
                )
            )

            result = subprocess.run(
                [sys.executable, str(RUNTIME_DIR_HELPER), str(config)],
                cwd=ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(cwd.is_dir())
            self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(cwd.stat().st_mode), 0o700)

    def test_runtime_dir_helper_normalizes_lexical_and_symlinked_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            config = root / "config.json"
            configured_cwd = link / "unused" / ".." / "runtime" / "personal"
            config.write_text(
                json.dumps(
                    {
                        "providers": {
                            "openai-codex": {
                                "enabled": True,
                                "profiles": {
                                    "personal": {
                                        "enabled": True,
                                        "transport": {"cwd": str(configured_cwd)},
                                    }
                                },
                            }
                        }
                    }
                )
            )

            result = subprocess.run(
                [sys.executable, str(RUNTIME_DIR_HELPER), str(config)],
                cwd=ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((target / "runtime" / "personal").is_dir())
            self.assertFalse((target / "unused").exists())

    def test_runtime_dir_helper_skips_disabled_provider(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "config.json"
            cwd = root / "should-not-exist"
            config.write_text(
                json.dumps(
                    {
                        "providers": {
                            "openai-codex": {
                                "enabled": False,
                                "profiles": {
                                    "personal": {
                                        "enabled": True,
                                        "transport": {"cwd": str(cwd)},
                                    }
                                },
                            }
                        }
                    }
                )
            )

            result = subprocess.run(
                [sys.executable, str(RUNTIME_DIR_HELPER), str(config)],
                cwd=ROOT,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(cwd.exists())
            self.assertIn("provider disabled", result.stdout)

    def test_check_launch_agents_rejects_checkout_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            service = temp / "service"
            service.mkdir()
            service_plist = temp / "service.plist"
            fleet_plist = temp / "fleet.plist"

            def write_plist(path, label, app_dir):
                path.write_bytes(
                    plistlib.dumps(
                        {
                            "Label": label,
                            "ProgramArguments": [
                                f"{app_dir}/scripts/run-with-proxy-secret.sh",
                                sys.executable,
                                "-m",
                                "lmo",
                                "--config",
                                f"{app_dir}/config/enterprise.example.json",
                            ],
                            "WorkingDirectory": app_dir,
                        }
                    )
                )

            write_plist(
                service_plist,
                "ai.enterprise.citadel",
                "/Users/enterprise/Code/citadel",
            )
            write_plist(
                fleet_plist,
                "ai.enterprise.citadel.fleet-sync",
                str(service / "app"),
            )
            env = os.environ.copy()
            env.pop("CITADEL_RUNTIME_CONFIG", None)
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_SERVICE_PLIST": str(service_plist),
                    "CITADEL_FLEET_SYNC_PLIST": str(fleet_plist),
                }
            )

            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "check-launch-agents",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("does not target immutable app paths", result.stderr)

            write_plist(
                service_plist,
                "ai.enterprise.citadel",
                str(service / "app"),
            )
            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "check-launch-agents",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("LAUNCH AGENT CHECK OK", result.stdout)

    def test_check_launch_agents_accepts_external_runtime_config_from_env(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            service = temp / "service"
            app = service / "app"
            app.mkdir(parents=True)
            runtime_config = temp / "runtime" / "enterprise.json"
            runtime_config.parent.mkdir()
            runtime_config.write_text("{}\n")
            service_plist = temp / "service.plist"
            fleet_plist = temp / "fleet.plist"

            def write_plist(path, label):
                path.write_bytes(
                    plistlib.dumps(
                        {
                            "Label": label,
                            "ProgramArguments": [
                                f"{app}/scripts/run-with-proxy-secret.sh",
                                sys.executable,
                                "-m",
                                "lmo",
                                "--config",
                                str(runtime_config),
                            ],
                            "WorkingDirectory": str(app),
                        }
                    )
                )

            write_plist(service_plist, "ai.enterprise.citadel")
            write_plist(fleet_plist, "ai.enterprise.citadel.fleet-sync")
            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_RUNTIME_CONFIG": str(runtime_config),
                    "CITADEL_SERVICE_PLIST": str(service_plist),
                    "CITADEL_FLEET_SYNC_PLIST": str(fleet_plist),
                }
            )

            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "check-launch-agents",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("LAUNCH AGENT CHECK OK", result.stdout)

    def test_rollback_rejects_invalid_external_config_before_app_switch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            for name, body in {
                "launchctl": "#!/bin/sh\nexit 0\n",
                "curl": "#!/bin/sh\nexit 1\n",
            }.items():
                tool = fake_bin / name
                tool.write_text(body)
                tool.chmod(0o755)
            service = temp / "service"
            releases = service / "releases"
            releases.mkdir(parents=True)
            current = temp / "current"
            current.mkdir()
            app = service / "app"
            app.symlink_to(current, target_is_directory=True)
            release_sha = "a" * 40
            (releases / release_sha).symlink_to(ROOT, target_is_directory=True)
            runtime_config = temp / "runtime.json"
            runtime_config.write_text("{invalid json\n")
            service_plist = temp / "service.plist"
            fleet_plist = temp / "fleet.plist"

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_SERVICE_PLIST": str(service_plist),
                    "CITADEL_FLEET_SYNC_PLIST": str(fleet_plist),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "rollback",
                    release_sha,
                    "--service-root",
                    str(service),
                    "--runtime-config",
                    str(runtime_config),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("JSONDecodeError", result.stderr)
            self.assertEqual(os.path.realpath(app), str(current.resolve()))

    def test_rollback_rejects_runtime_config_not_matching_installed_plists(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            launchctl_marker = temp / "launchctl-called"
            for name, body in {
                "launchctl": (
                    "#!/bin/sh\n"
                    'touch "$LAUNCHCTL_MARKER"\n'
                    "exit 0\n"
                ),
                "curl": "#!/bin/sh\nprintf '{\"data\":[{\"id\":\"smoke\"}]}\\n'\n",
            }.items():
                tool = fake_bin / name
                tool.write_text(body)
                tool.chmod(0o755)

            service = temp / "service"
            releases = service / "releases"
            releases.mkdir(parents=True)
            current = temp / "current"
            current.mkdir()
            app = service / "app"
            app.symlink_to(current, target_is_directory=True)
            release_sha = "b" * 40
            (releases / release_sha).symlink_to(ROOT, target_is_directory=True)
            runtime_config = temp / "runtime.json"
            runtime_config.write_text("{}\n")
            mismatched_config = temp / "other-runtime.json"
            mismatched_config.write_text("{}\n")
            service_plist = temp / "service.plist"
            fleet_plist = temp / "fleet.plist"

            def write_plist(path, label, config):
                path.write_bytes(
                    plistlib.dumps(
                        {
                            "Label": label,
                            "ProgramArguments": [
                                f"{app}/scripts/run-with-proxy-secret.sh",
                                sys.executable,
                                "-m",
                                "lmo",
                                "--config",
                                str(config),
                            ],
                            "WorkingDirectory": str(app),
                        }
                    )
                )

            write_plist(
                service_plist,
                "ai.enterprise.citadel",
                mismatched_config,
            )
            write_plist(
                fleet_plist,
                "ai.enterprise.citadel.fleet-sync",
                runtime_config,
            )

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_SERVICE_PLIST": str(service_plist),
                    "CITADEL_FLEET_SYNC_PLIST": str(fleet_plist),
                    "LAUNCHCTL_MARKER": str(launchctl_marker),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "rollback",
                    release_sha,
                    "--service-root",
                    str(service),
                    "--runtime-config",
                    str(runtime_config),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("does not target immutable app paths", result.stderr)
            self.assertEqual(os.path.realpath(app), str(current.resolve()))
            self.assertFalse(launchctl_marker.exists())

    def test_relative_runtime_config_path_is_rejected_for_flag_and_env(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            service = temp / "service"
            service.mkdir()

            flag_result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "check-launch-agents",
                    "--service-root",
                    str(service),
                    "--runtime-config",
                    "relative/runtime.json",
                ],
                cwd=ROOT,
                env={**os.environ, "CITADEL_PYTHON": sys.executable},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(flag_result.returncode, 0)
            self.assertIn("runtime config path must be absolute", flag_result.stderr)

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_RUNTIME_CONFIG": "relative/runtime.json",
                }
            )
            env_result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "check-launch-agents",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(env_result.returncode, 0)
            self.assertIn("runtime config path must be absolute", env_result.stderr)

    def test_deploy_helpers_do_not_hang_under_homebrew_bash(self):
        homebrew_bash = Path("/opt/homebrew/bin/bash")
        if not homebrew_bash.is_file():
            self.skipTest("Homebrew bash is unavailable")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            for name, body in {
                "launchctl": "#!/bin/sh\nexit 0\n",
                "curl": "#!/bin/sh\nexit 0\n",
            }.items():
                tool = fake_bin / name
                tool.write_text(body)
                tool.chmod(0o755)
            service = temp / "service"
            service.mkdir()
            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_BASE_URL": "http://127.0.0.1:1",
                    "CITADEL_SERVICE_PLIST": str(temp / "service.plist"),
                    "CITADEL_FLEET_SYNC_PLIST": str(temp / "fleet.plist"),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )

            result = subprocess.run(
                [str(homebrew_bash), str(SCRIPT), "--help"],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Usage: scripts/deploy-to-services.sh", result.stdout)

            result = subprocess.run(
                [
                    str(homebrew_bash),
                    str(SCRIPT),
                    "check-launch-agents",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("installed LaunchAgent is missing", result.stderr)

            config_dir = service / "app" / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "enterprise.example.json").write_text(
                '{"fleet_sync":{"proxy_api_key_env":"CITADEL_PROXY_API_KEY"}}\n'
            )
            result = subprocess.run(
                [
                    str(homebrew_bash),
                    str(SCRIPT),
                    "status",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                "must both equal CITADEL_PROXY_API_KEY",
                result.stderr,
            )

    def test_status_authenticates_from_secret_over_curl_stdin(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            args_log = temp / "curl-args"
            stdin_log = temp / "curl-stdin"
            curl = fake_bin / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$@\" > \"$CURL_ARGS_LOG\"\n"
                "cat > \"$CURL_STDIN_LOG\"\n"
                "printf '{\"data\":[{\"id\":\"smoke\"}]}'\n"
            )
            curl.chmod(0o755)
            launchctl = fake_bin / "launchctl"
            launchctl.write_text("#!/bin/sh\nexit 0\n")
            launchctl.chmod(0o755)

            service = temp / "service"
            app = service / "app"
            (app / "config").mkdir(parents=True)
            (app / "config" / "enterprise.example.json").write_text(
                '{"proxy_api_key_env":"CITADEL_PROXY_API_KEY",'
                '"fleet_sync":{"proxy_api_key_env":"CITADEL_PROXY_API_KEY"}}\n'
            )
            secret = temp / "proxy-api-key"
            secret.write_text("private-test-token\n")
            secret.chmod(0o600)

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_PROXY_API_KEY_FILE": str(secret),
                    "CURL_ARGS_LOG": str(args_log),
                    "CURL_STDIN_LOG": str(stdin_log),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                [
                    "bash",
                    "-x",
                    str(SCRIPT),
                    "status",
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("private-test-token", args_log.read_text())
            self.assertNotIn("private-test-token", result.stdout + result.stderr)
            self.assertIn(
                "Authorization: Bearer private-test-token",
                stdin_log.read_text(),
            )

    def test_status_uses_explicit_external_runtime_config_for_auth(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            stdin_log = temp / "curl-stdin"
            curl = fake_bin / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                "cat > \"$CURL_STDIN_LOG\"\n"
                "printf '{\"data\":[{\"id\":\"smoke\"}]}\'\n"
            )
            curl.chmod(0o755)
            launchctl = fake_bin / "launchctl"
            launchctl.write_text("#!/bin/sh\nexit 0\n")
            launchctl.chmod(0o755)

            service = temp / "service"
            app = service / "app"
            (app / "config").mkdir(parents=True)
            (app / "config" / "enterprise.example.json").write_text(
                '{"proxy_api_key_env":"WRONG",'
                '"fleet_sync":{"proxy_api_key_env":"WRONG"}}\n'
            )
            runtime_config = temp / "runtime.json"
            runtime_config.write_text(
                '{"proxy_api_key_env":"CITADEL_PROXY_API_KEY",'
                '"fleet_sync":{"proxy_api_key_env":"CITADEL_PROXY_API_KEY"}}\n'
            )
            secret = temp / "proxy-api-key"
            secret.write_text("private-test-token\n")
            secret.chmod(0o600)

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_PROXY_API_KEY_FILE": str(secret),
                    "CURL_STDIN_LOG": str(stdin_log),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "status",
                    "--service-root",
                    str(service),
                    "--runtime-config",
                    str(runtime_config),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "Authorization: Bearer private-test-token",
                stdin_log.read_text(),
            )

    def test_status_fails_closed_when_server_and_fleet_auth_names_do_not_match(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            curl_marker = temp / "curl-called"
            curl = fake_bin / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                'touch "$CURL_MARKER"\n'
                "exit 0\n"
            )
            curl.chmod(0o755)
            launchctl = fake_bin / "launchctl"
            launchctl.write_text("#!/bin/sh\nexit 0\n")
            launchctl.chmod(0o755)

            service = temp / "service"
            config_dir = service / "app" / "config"
            config_dir.mkdir(parents=True)
            config_path = config_dir / "enterprise.example.json"
            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CURL_MARKER": str(curl_marker),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )

            invalid_configs = {
                "server only": {
                    "proxy_api_key_env": "CITADEL_PROXY_API_KEY",
                    "fleet_sync": {},
                },
                "fleet only": {
                    "fleet_sync": {
                        "proxy_api_key_env": "CITADEL_PROXY_API_KEY"
                    }
                },
                "different names": {
                    "proxy_api_key_env": "CITADEL_PROXY_API_KEY",
                    "fleet_sync": {"proxy_api_key_env": "DIFFERENT_PROXY_KEY"},
                },
            }
            for case, config in invalid_configs.items():
                with self.subTest(case=case):
                    config_path.write_text(json.dumps(config) + "\n")
                    curl_marker.unlink(missing_ok=True)
                    result = subprocess.run(
                        [
                            "bash",
                            str(SCRIPT),
                            "status",
                            "--service-root",
                            str(service),
                        ],
                        cwd=ROOT,
                        env=env,
                        text=True,
                        capture_output=True,
                    )

                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(
                        "must both equal CITADEL_PROXY_API_KEY",
                        result.stderr,
                    )
                    self.assertFalse(curl_marker.exists())

    def test_rollback_replaces_symlink_to_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            for name, body in {
                "launchctl": "#!/bin/sh\nexit 0\n",
                "curl": '#!/bin/sh\nprintf \'{"data":[{"id":"smoke"}]}\'\n',
            }.items():
                tool = fake_bin / name
                tool.write_text(body)
                tool.chmod(0o755)

            service = temp / "service"
            service.mkdir()
            current_tree = temp / "current-tree"
            current_tree.mkdir()
            app = service / "app"
            app.symlink_to(current_tree, target_is_directory=True)
            (service / "PREVIOUS_APP").write_text(f"{ROOT}\n")
            (service / "PREVIOUS_SHA").write_text("old-sha\n")
            (service / "DEPLOYED_SHA").write_text("current-sha\n")
            secret = temp / "proxy-api-key"
            secret.write_text("private-test-token\n")
            secret.chmod(0o600)

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_DEPLOY_WAIT_SECONDS": "1",
                    "CITADEL_BASE_URL": "http://127.0.0.1:1",
                    "CITADEL_PROXY_API_KEY_FILE": str(secret),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                ["bash", str(SCRIPT), "rollback", "--service-root", str(service)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.path.realpath(app), str(ROOT.resolve()))

    def test_rollback_keeps_helper_path_when_target_release_lacks_helper(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            for name, body in {
                "launchctl": "#!/bin/sh\nexit 0\n",
                "curl": '#!/bin/sh\nprintf \'{"data":[{"id":"smoke"}]}\'\n',
            }.items():
                tool = fake_bin / name
                tool.write_text(body)
                tool.chmod(0o755)

            service = temp / "service"
            releases = service / "releases"
            current_sha = "1" * 40
            target_sha = "2" * 40
            current_release = releases / current_sha
            target_release = releases / target_sha
            for release in (current_release, target_release):
                shutil.copytree(ROOT / "lmo", release / "lmo")
                (release / "config").mkdir(parents=True)
                (release / "config" / "enterprise.example.json").write_text("{}\n")
                (release / "scripts").mkdir()
                shutil.copy2(ROOT / "scripts" / "proxy-secret.sh", release / "scripts")
                shutil.copy2(
                    ROOT / "scripts" / "ensure_codex_runtime_dirs.py",
                    release / "scripts",
                )
                shutil.copy2(
                    ROOT / "scripts" / "deploy-to-services.sh",
                    release / "scripts",
                )
            shutil.copy2(
                ROOT / "scripts" / "deploy_to_services.py",
                current_release / "scripts",
            )
            app = service / "app"
            app.symlink_to(current_release, target_is_directory=True)
            (service / "DEPLOYED_SHA").write_text(f"{current_sha}\n")

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_BASE_URL": "http://127.0.0.1:1",
                    "CITADEL_DEPLOY_WAIT_SECONDS": "1",
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                [
                    "bash",
                    str(app / "scripts" / "deploy-to-services.sh"),
                    "rollback",
                    target_sha,
                    "--service-root",
                    str(service),
                ],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.path.realpath(app), str(target_release.resolve()))

    def test_failed_rollback_restores_app_and_reloads_previous_launch_agent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            launchctl_log = temp / "launchctl.log"
            launchctl = fake_bin / "launchctl"
            launchctl.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> \"$LAUNCHCTL_LOG\"\n"
                "exit 0\n"
            )
            launchctl.chmod(0o755)
            curl = fake_bin / "curl"
            curl.write_text("#!/bin/sh\nexit 1\n")
            curl.chmod(0o755)

            service = temp / "service"
            service.mkdir()
            current_tree = temp / "current-tree"
            current_tree.mkdir()
            app = service / "app"
            app.symlink_to(current_tree, target_is_directory=True)
            (service / "PREVIOUS_APP").write_text(f"{ROOT}\n")
            (service / "PREVIOUS_SHA").write_text("old-sha\n")
            (service / "DEPLOYED_SHA").write_text("current-sha\n")
            secret = temp / "proxy-api-key"
            secret.write_text("private-test-token\n")
            secret.chmod(0o600)

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_DEPLOY_WAIT_SECONDS": "1",
                    "CITADEL_BASE_URL": "http://127.0.0.1:1",
                    "CITADEL_PROXY_API_KEY_FILE": str(secret),
                    "LAUNCHCTL_LOG": str(launchctl_log),
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                ["bash", str(SCRIPT), "rollback", "--service-root", str(service)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(os.path.realpath(app), str(current_tree.resolve()))
            calls = launchctl_log.read_text().splitlines()
            domain = f"gui/{os.getuid()}"
            service_name = f"{domain}/ai.enterprise.citadel"
            self.assertEqual(calls.count(f"print {service_name}"), 2)
            self.assertEqual(
                sum(call.startswith(f"bootout {domain} ") for call in calls),
                2,
            )
            self.assertEqual(
                sum(call.startswith(f"bootstrap {domain} ") for call in calls),
                2,
            )
            self.assertEqual(calls.count(f"kickstart -k {service_name}"), 2)


if __name__ == "__main__":
    unittest.main()
