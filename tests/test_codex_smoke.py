from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request

from lmo.codex_provider import CodexProviderAdapter, CodexSubprocessTransport
from lmo.config import load_config
from lmo.failover_policy import PrincipalContext
from lmo.server import create_server
from lmo.state import StateStore


class _SmokePrincipalResolver:
    def resolve(self, _request):
        return PrincipalContext("codex-smoke", frozenset({"henry-authorized"}))


class CodexCompatibilitySmokeTests(unittest.TestCase):
    def test_real_openai_compatible_chat_request_through_codex_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_server = root / "fake_app_server.py"
            app_server.write_text(
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    request = json.loads(line)\n"
                "    request_id = request.get('id')\n"
                "    method = request.get('method')\n"
                "    if request_id is None:\n"
                "        continue\n"
                "    if method == 'initialize':\n"
                f"        result = {{'codexHome': {str(root / 'codex-home')!r}, 'platformFamily': 'unix', 'platformOs': 'macos', 'userAgent': 'codex-test'}}\n"
                "    elif method == 'thread/start':\n"
                "        result = {'thread': {'id': 'thread-1'}}\n"
                "    elif method == 'turn/start':\n"
                "        result = {'turn': {'id': 'turn-1', 'items': [], 'status': 'inProgress'}}\n"
                "    else:\n"
                "        result = {'ok': True}\n"
                "    sys.stdout.write(json.dumps({'id': request_id, 'result': result}) + '\\n')\n"
                "    sys.stdout.flush()\n"
                "    if method == 'turn/start':\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'method': 'item/agentMessage/delta', 'params': {'threadId': 'thread-1', 'turnId': 'turn-1', 'itemId': 'item-1', 'delta': 'hello'}}), flush=True)\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'method': 'turn/completed', 'params': {'threadId': 'thread-1', 'turn': {'id': 'turn-1', 'items': [], 'status': 'completed'}}}), flush=True)\n"
            )
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "state_path": str(root / "state.sqlite"),
                "ram_gate": {"min_free_gb": 0},
                "endpoints": [{
                    "name": "openai-codex",
                    "base_url": "http://127.0.0.1:1",
                    "kind": "codex_app_server",
                    "enabled": True,
                    "requires_auth": False,
                    "static_only": True,
                    "static_models": ["gpt-5.6-luna"],
                }],
                "aliases": {"citadel/luna": {"target": "openai-codex/gpt-5.6-luna"}},
                "policies": {"default": {"expose_to_openclaw": True}},
            }))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            executable = str(Path(sys.executable).resolve())
            argv = [executable, "-u", str(app_server)]
            auth_home = root / "codex-home"
            auth_home.mkdir()
            transport = CodexSubprocessTransport(
                argv,
                cwd=root,
                enabled=True,
                allowed_executables=[executable],
                allowed_argv=[argv],
                auth_home=auth_home,
            )
            adapter = CodexProviderAdapter(transport, containment_verified=True)
            server = create_server(
                "127.0.0.1", 0, config, store,
                codex_adapters={"openai-codex/gpt-5.6-luna": adapter},
                codex_route_groups={"openai-codex/gpt-5.6-luna": "henry-authorized"},
                principal_resolver=_SmokePrincipalResolver(),
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    data=json.dumps({
                        "model": "citadel/luna",
                        "messages": [{"role": "user", "content": "hi"}],
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    body = json.loads(response.read().decode())
                    headers = dict(response.headers)
                self.assertEqual(body["choices"][0]["message"]["content"], "hello")
                self.assertEqual(response.status, 200)
                self.assertNotIn("oauth", json.dumps(body).lower())
                self.assertNotIn("oauth", json.dumps(headers).lower())
                self.assertNotIn("oauth", repr(store.load_traces()).lower())
            finally:
                server.shutdown()
                server.server_close()
                store.close()
                transport.close()


if __name__ == "__main__":
    unittest.main()
