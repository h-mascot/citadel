from pathlib import Path
import subprocess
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


if __name__ == "__main__":
    unittest.main()
