from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from lmo.config import load_config


class CodexModelConfigTests(unittest.TestCase):
    def _data(self, root: Path):
        return {
            "state_path": str(root / "state.sqlite"),
            "providers": {"openai-codex": {
                "kind": "codex_app_server",
                "enabled": False,
                "profiles": {"a": {
                    "enabled": False,
                    "authorization_group": "henry-authorized",
                    "auth_home": str(root / "account-a"),
                    "transport": {"kind": "stdio", "argv": ["/usr/bin/true", "app-server"], "cwd": str(root)},
                }},
                "account_pools": {"henry-codex": {
                    "enabled": False,
                    "authorization_group": "henry-authorized",
                    "profiles": ["a"],
                }},
            }},
            "models": {"openai-codex/gpt-5.6-luna": {
                "provider": "openai-codex",
                "upstream_model": "gpt-5.6-luna",
                "account_pool": "henry-codex",
                "failure_domain": "openai-codex-service",
            }},
        }

    def _load(self, data, root: Path):
        path = root / "config.json"
        path.write_text(json.dumps(data))
        return load_config(path)

    def test_parses_strict_canonical_model_pool_route(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._load(self._data(root), root)
            route = config.openai_codex.models["openai-codex/gpt-5.6-luna"]
            self.assertEqual(route.upstream_model, "gpt-5.6-luna")
            self.assertEqual(route.account_pool, "henry-codex")
            self.assertEqual(route.failure_domain, "openai-codex-service")
            self.assertFalse(config.openai_codex.profiles["a"].containment_verified)

    def test_containment_verification_is_explicit_and_boolean(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = self._data(root)
            data["providers"]["openai-codex"]["profiles"]["a"]["containment_verified"] = True
            config = self._load(data, root)
            self.assertTrue(config.openai_codex.profiles["a"].containment_verified)

            data = self._data(root)
            data["providers"]["openai-codex"]["profiles"]["a"]["containment_verified"] = "true"
            with self.assertRaisesRegex(ValueError, "containment_verified must be a boolean"):
                self._load(data, root)

    def test_rejects_unknown_pool_and_model_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = self._data(root)
            data["models"]["openai-codex/gpt-5.6-luna"]["account_pool"] = "missing"
            with self.assertRaisesRegex(ValueError, "unknown account_pool"):
                self._load(data, root)
            data = self._data(root)
            data["models"]["openai-codex/gpt-5.6-luna"]["upstream_model"] = "gpt-5.6-sol"
            with self.assertRaisesRegex(ValueError, "match upstream_model"):
                self._load(data, root)

    def test_rejects_unknown_or_secret_like_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = self._data(root)
            data["models"]["openai-codex/gpt-5.6-luna"]["token"] = "secret"
            with self.assertRaisesRegex(ValueError, "unknown key"):
                self._load(data, root)


if __name__ == "__main__":
    unittest.main()
