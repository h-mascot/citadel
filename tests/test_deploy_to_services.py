from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-to-services.sh"


class DeployToServicesCliTests(unittest.TestCase):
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

            env = os.environ.copy()
            env.update(
                {
                    "CITADEL_PYTHON": sys.executable,
                    "CITADEL_DEPLOY_WAIT_SECONDS": "1",
                    "CITADEL_BASE_URL": "http://127.0.0.1:1",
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


if __name__ == "__main__":
    unittest.main()
