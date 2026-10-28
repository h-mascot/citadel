import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "gate.sh"


class GateScriptTests(unittest.TestCase):
    def test_gate_isolates_status_and_authenticates_live_gets_without_leaking_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            fake_bin = temp / "bin"
            fake_bin.mkdir()
            tmpdir = temp / "tmp"
            tmpdir.mkdir()
            source_config = ROOT / "config" / "enterprise.example.json"
            production_state = Path(json.loads(source_config.read_text())["state_path"])
            source_config_contents = source_config.read_bytes()

            real_python = Path(sys.executable)
            fake_python = fake_bin / "python3"
            fake_python.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"unittest\" ]; then\n"
                "  exit 0\n"
                "fi\n"
                "exec \"$GATE_REAL_PYTHON\" \"$@\"\n"
            )
            fake_python.chmod(0o755)

            lsof = fake_bin / "lsof"
            lsof_marker = temp / "lsof-called"
            lsof.write_text(f"#!/bin/sh\nprintf called > {lsof_marker}\nexit 1\n")
            lsof.chmod(0o755)

            curl_args = temp / "curl-args"
            curl_stdin = temp / "curl-stdin"
            curl_env = temp / "curl-env"
            curl = fake_bin / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$@\" >> \"$CURL_ARGS_LOG\"\n"
                "if [ -n \"${CITADEL_PROXY_API_KEY+x}\" ]; then printf present > \"$CURL_ENV_LOG\"; fi\n"
                "cat >> \"$CURL_STDIN_LOG\"\n"
                "printf '%s\\n' '{\"ok\":true,\"data\":[{\"id\":\"smoke\"}]}'\n"
            )
            curl.chmod(0o755)

            secret = temp / "proxy-api-key"
            secret.write_text("gate-test-token\n")
            secret.chmod(stat.S_IRUSR | stat.S_IWUSR)

            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                    "TMPDIR": str(tmpdir),
                    "GATE_REAL_PYTHON": str(real_python),
                    "CITADEL_PROXY_API_KEY_FILE": str(secret),
                    "CITADEL_GATE_LIVE_CHECKS": "always",
                    "CURL_ARGS_LOG": str(curl_args),
                    "CURL_ENV_LOG": str(curl_env),
                    "CURL_STDIN_LOG": str(curl_stdin),
                }
            )
            result = subprocess.run(
                ["bash", "-x", str(GATE)],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("state_path", result.stdout)
            self.assertIn("citadel-gate.", result.stdout)
            self.assertNotIn(str(production_state), result.stdout)
            self.assertNotIn("gate-test-token", result.stdout + result.stderr)
            curl_arguments = curl_args.read_text()
            self.assertNotIn("gate-test-token", curl_arguments)
            self.assertIn("--fail", curl_arguments)
            self.assertEqual(curl_stdin.read_text().count("Authorization: Bearer gate-test-token"), 3)
            self.assertFalse(curl_env.exists())
            self.assertFalse(lsof_marker.exists())
            self.assertEqual(source_config.read_bytes(), source_config_contents)


if __name__ == "__main__":
    unittest.main()
