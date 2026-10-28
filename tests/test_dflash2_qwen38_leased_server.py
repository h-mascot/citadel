from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).parents[1] / "scripts" / "dflash2-qwen38-leased-server.py"
spec = importlib.util.spec_from_file_location("dflash2_leased_server", SCRIPT)
assert spec is not None and spec.loader is not None
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class DFlash2LaunchRootTests(unittest.TestCase):
    def test_verified_target_root_overrides_persisted_discovery_settings(self):
        args = argparse.Namespace(
            server_bin="/Applications/oMLX.app/Contents/MacOS/omlx-cli",
            model_id="Qwen3.8-27B-4bit", host="127.0.0.1", port=18085,
        )
        target = "/isolated/verified/mlx-community/Qwen3.8-27B-4bit"
        argv = launcher._server_argv(args, {"target": {"model_dir": target}})
        # Explicit CLI discovery arguments override settings.json. Disabling
        # automatic HF cache discovery prevents unrelated weights resurfacing.
        self.assertEqual(argv[argv.index("--model-dir") + 1], str(Path(target).parent))
        self.assertIn("--no-hf-cache", argv)
        self.assertEqual(argv.count("--model-dir"), 1)
        self.assertNotIn("--hf-cache", argv)

    def test_rejects_model_id_that_differs_from_verified_directory(self):
        args = argparse.Namespace(model_id="Qwen3.8-27B-4bit")
        with self.assertRaisesRegex(launcher.PrelaunchError, "does not match model-id"):
            launcher._server_argv(args, {"target": {"model_dir": "/models/unrelated-weights"}})
