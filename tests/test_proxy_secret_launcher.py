from pathlib import Path
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "run-with-proxy-secret.sh"
SERVICE_ROOT = "/Users/enterprise/Services/Citadel"


class ProxySecretLauncherTests(unittest.TestCase):
    def run_launcher(self, secret: Path, *, trace: bool = False):
        env = os.environ.copy()
        env["CITADEL_PROXY_API_KEY_FILE"] = str(secret)
        command = ["bash"]
        if trace:
            command.append("-x")
        command.extend(
            [
                str(LAUNCHER),
                sys.executable,
                "-c",
                "import os; print(os.environ.get('CITADEL_PROXY_API_KEY') == 'test-token')",
            ]
        )
        return subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
        )

    def test_loads_owner_only_secret_without_echoing_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            secret = Path(temp_dir) / "proxy-api-key"
            secret.write_text("test-token\n")
            secret.chmod(stat.S_IRUSR | stat.S_IWUSR)

            result = self.run_launcher(secret)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "True\n")
            self.assertNotIn("test-token", result.stderr)

    def test_shell_tracing_is_disabled_before_secret_is_loaded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            secret = Path(temp_dir) / "proxy-api-key"
            secret.write_text("test-token\n")
            secret.chmod(0o600)

            result = self.run_launcher(secret, trace=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("test-token", result.stdout + result.stderr)

    def test_rejects_group_or_world_accessible_secret(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            secret = Path(temp_dir) / "proxy-api-key"
            secret.write_text("test-token\n")
            secret.chmod(0o644)

            result = self.run_launcher(secret)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mode 0600", result.stderr)
            self.assertNotIn("test-token", result.stdout + result.stderr)

    def test_rejects_missing_secret(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            result = self.run_launcher(Path(temp_dir) / "missing")

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("secret file", result.stderr)
            self.assertNotIn("test-token", result.stdout + result.stderr)

    def test_rejects_symlinked_secret(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "target"
            target.write_text("test-token\n")
            target.chmod(0o600)
            secret = Path(temp_dir) / "proxy-api-key"
            secret.symlink_to(target)

            result = self.run_launcher(secret)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not a regular file", result.stderr)
            self.assertNotIn("test-token", result.stdout + result.stderr)


class LaunchAgentContractTests(unittest.TestCase):
    def test_service_and_fleet_jobs_use_immutable_app_launcher_without_secret(self):
        for name in (
            "ai.enterprise.citadel.plist",
            "ai.enterprise.citadel.fleet-sync.plist",
        ):
            with self.subTest(name=name):
                path = ROOT / "packaging" / "launchd" / name
                data = plistlib.loads(path.read_bytes())
                args = data["ProgramArguments"]

                self.assertEqual(
                    args[0],
                    f"{SERVICE_ROOT}/app/scripts/run-with-proxy-secret.sh",
                )
                self.assertIn(
                    f"{SERVICE_ROOT}/app/config/enterprise.example.json",
                    args,
                )
                self.assertEqual(data["WorkingDirectory"], f"{SERVICE_ROOT}/app")
                self.assertNotIn(
                    "CITADEL_PROXY_API_KEY",
                    data.get("EnvironmentVariables", {}),
                )

if __name__ == "__main__":
    unittest.main()
