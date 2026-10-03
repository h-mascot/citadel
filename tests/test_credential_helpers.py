import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HERMES_HELPER = ROOT / "scripts" / "hermes-env-key-json.sh"


class CredentialHelperTests(unittest.TestCase):
    def test_hermes_helper_resolves_under_available_bash_interpreters(self):
        shells = [Path("/bin/bash")]
        homebrew_bash = Path("/opt/homebrew/bin/bash")
        if homebrew_bash.is_file():
            shells.append(homebrew_bash)

        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / ".env"
            env_path.write_text("# comment\nZAI_API_KEY='test-hermes-value'\n")
            for shell in shells:
                result = subprocess.run(
                    [str(shell), str(HERMES_HELPER), "ZAI_API_KEY", str(env_path)],
                    cwd=ROOT,
                    env=os.environ.copy(),
                    text=True,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, f"{shell}: {result.stderr}")
                self.assertEqual(
                    json.loads(result.stdout),
                    {"values": {"ZAI_API_KEY": "test-hermes-value"}},
                )


if __name__ == "__main__":
    unittest.main()
