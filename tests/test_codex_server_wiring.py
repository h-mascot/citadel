from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from lmo.config import load_config
from lmo.server import _model_metadata, create_server
from lmo.state import StateStore


class Runtime:
    def __init__(self, adapters=None):
        self.route_adapters = dict(adapters or {})
        self.route_authorization_groups = {}
        self.catalog_records = ()
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class CodexServerWiringTests(unittest.TestCase):
    def _config(self, root):
        path = root / "config.json"
        path.write_text('{"state_path":"' + str(root / "state.sqlite") + '","ram_gate":{"min_free_gb":0},"endpoints":[],"aliases":{},"policies":{"default":{}}}')
        return load_config(path)

    def test_codex_gpt5_metadata_exposes_reasoning_controls(self):
        metadata = _model_metadata(
            {
                "id": "citadel/luna",
                "provider": "openai-codex",
                "route_model": "gpt-5.6-luna",
            }
        )

        self.assertTrue(metadata["reasoning"])
        self.assertIn("xhigh", metadata["supported_reasoning_efforts"])

    def test_factory_runtime_is_owned_and_explicit_routes_are_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            from pathlib import Path
            config = self._config(Path(directory))
            store = StateStore(config.state_path)
            adapter = object()
            runtime = Runtime({"openai-codex/gpt-5.6-luna": adapter})
            server = create_server("127.0.0.1", 0, config, store, codex_runtime_factory=lambda _config: runtime)
            try:
                self.assertIs(server.codex_runtime, runtime)
                self.assertIs(server.codex_adapters["openai-codex/gpt-5.6-luna"], adapter)
            finally:
                server.server_close()
                server.server_close()
                store.close()
            self.assertEqual(runtime.close_calls, 1)

    def test_injected_adapters_preserve_legacy_seam_without_runtime_factory(self):
        with tempfile.TemporaryDirectory() as directory:
            from pathlib import Path
            config = self._config(Path(directory))
            store = StateStore(config.state_path)
            adapter = object()
            server = create_server("127.0.0.1", 0, config, store, codex_adapters={"target": adapter}, codex_runtime_factory=lambda _config: self.fail("factory called"))
            try:
                self.assertIs(server.codex_adapters["target"], adapter)
                self.assertIsNone(server.codex_runtime)
            finally:
                server.server_close()
                store.close()

    def test_invalid_runtime_registry_closes_before_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            from pathlib import Path
            config = self._config(Path(directory))
            store = StateStore(config.state_path)
            runtime = Runtime()
            runtime.route_adapters = None
            try:
                with self.assertRaises(TypeError):
                    create_server("127.0.0.1", 0, config, store, codex_runtime_factory=lambda _config: runtime)
            finally:
                store.close()
            self.assertEqual(runtime.close_calls, 1)

    def test_injected_runtime_derives_route_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            from pathlib import Path
            config = self._config(Path(directory))
            store = StateStore(config.state_path)
            adapter = object()
            runtime = Runtime({"route/model": adapter})
            server = create_server("127.0.0.1", 0, config, store, codex_runtime=runtime)
            try:
                self.assertIs(server.codex_adapters["route/model"], adapter)
            finally:
                server.server_close()
                store.close()
            self.assertEqual(runtime.close_calls, 1)

    def test_catalog_startup_failure_closes_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            from pathlib import Path
            config = self._config(Path(directory))
            store = StateStore(config.state_path)
            runtime = Runtime()
            try:
                with mock.patch("lmo.server.discover_catalog", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        create_server("127.0.0.1", 0, config, store, codex_runtime=runtime)
            finally:
                store.close()
            self.assertEqual(runtime.close_calls, 1)


if __name__ == "__main__":
    unittest.main()
