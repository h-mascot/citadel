import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.ada_openclaw_key_json import resolve_provider_key


ROOT = Path(__file__).resolve().parents[1]
ADA_HELPER = ROOT / "scripts" / "ada-openclaw-key-json.sh"
HERMES_HELPER = ROOT / "scripts" / "hermes-env-key-json.sh"


class CredentialHelperTests(unittest.TestCase):
    def test_ada_helper_prefers_current_hermes_config_and_preserves_old_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir)
            hermes_config = home / ".hermes" / "config.yaml"
            hermes_config.parent.mkdir(parents=True)
            hermes_config.write_text(
                "providers:\n"
                "  azure-openai-responses:\n"
                "    api_key: current-hermes-value\n"
            )
            legacy = home / ".openclaw" / "openclaw.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text(
                json.dumps(
                    {
                        "models": {
                            "providers": {
                                "azure-openai-responses": {"apiKey": "retired-openclaw-value"}
                            }
                        }
                    }
                )
            )

            self.assertEqual(
                resolve_provider_key("azure-openai-responses", home),
                "current-hermes-value",
            )

            hermes_config.unlink()
            self.assertEqual(
                resolve_provider_key("azure-openai-responses", home),
                "retired-openclaw-value",
            )

    def test_ada_helper_rejects_shell_metacharacters_before_ssh(self):
        result = subprocess.run(
            ["/bin/bash", str(ADA_HELPER), "azure;touch", "AZURE_OPENAI_API_KEY"],
            cwd=ROOT,
            env=os.environ.copy(),
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("unsafe characters", result.stderr)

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
