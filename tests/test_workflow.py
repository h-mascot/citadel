from __future__ import annotations

import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from lmo.catalog import discover_catalog, parse_models_payload
from lmo.config import EndpointConfig, Policy, load_config
from lmo.server import create_server
from lmo.state import StateStore


class FakeOpenAIHandler(BaseHTTPRequestHandler):
    gate_path: str | None = None

    def log_message(self, *args):
        pass

    @classmethod
    def enabled(cls) -> bool:
        return cls.gate_path is None or Path(cls.gate_path).exists()

    def do_GET(self):
        if self.path == "/v1/models":
            models = [{"id":"tiny-model"},{"id":"medium-model"}] if self.enabled() else []
            self._send({"object":"list","data":models})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        n=int(self.headers.get("Content-Length", "0") or "0")
        body=json.loads(self.rfile.read(n).decode()) if n else {}
        if self.path == "/v1/chat/completions" and self.enabled():
            self._send({"id":"fake","choices":[{"message":{"role":"assistant","content":"ok:"+body.get("model","")}}]})
        else:
            self.send_response(503); self.end_headers()

    def _send(self, obj):
        data=json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)


class ServerCase(unittest.TestCase):
    def setUp(self):
        FakeOpenAIHandler.gate_path = None
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        self.fake_thread=threading.Thread(target=self.fake.serve_forever, daemon=True); self.fake_thread.start()
        self.base=f"http://127.0.0.1:{self.fake.server_port}/v1"
        self.tmp=tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown(); self.fake.server_close(); self.tmp.cleanup()
        FakeOpenAIHandler.gate_path = None

    def test_parse_models_payload_accepts_openai_shapes(self):
        self.assertEqual(parse_models_payload({"data":[{"id":"b"},{"id":"a"},"c"]}), ["a","b","c"])

    def test_catalog_separates_routeable_and_unreachable(self):
        records=discover_catalog([
            EndpointConfig(name="fake", base_url=self.base),
            EndpointConfig(name="dead", base_url="http://127.0.0.1:9/v1"),
        ], {"default": Policy()})
        states={r.provider:r.state for r in records if r.provider in {"fake","dead"}}
        self.assertIn("ready", [r.state for r in records if r.provider=="fake"])
        self.assertEqual(states["dead"], "unreachable")

    def test_static_models_become_cold_when_endpoint_has_no_models(self):
        gate = Path(self.tmp.name) / "model.loaded"
        FakeOpenAIHandler.gate_path = str(gate)
        records=discover_catalog([EndpointConfig(name="fake", base_url=self.base, static_models=["tiny-model"])], {"default": Policy()})
        self.assertEqual(records[0].id, "fake/tiny-model")
        self.assertEqual(records[0].state, "cold")
        self.assertTrue(records[0].routeable)
        self.assertFalse(records[0].healthy)

    def test_state_store_enforces_single_active_benchmark_lease(self):
        store=StateStore(Path(self.tmp.name)/"state.sqlite")
        first=store.acquire_lease("bench", "fake/tiny")
        second=store.acquire_lease("other", "fake/tiny")
        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "lease_active")
        self.assertTrue(store.release_lease(first["lease"]["lease_id"])["ok"])
        self.assertTrue(store.acquire_lease("other", "fake/tiny")["ok"])
        store.close()

    def _server_from_config(self, cfg_path: Path):
        cfg=load_config(cfg_path)
        store=StateStore(cfg.state_path)
        srv=create_server("127.0.0.1", 0, cfg, store)
        thread=threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
        return srv, store

    def test_admin_api_and_chat_proxy(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())
            self.assertEqual({m["id"] for m in models["data"]}, {"fake/tiny-model", "fake/medium-model"})
            self.assertIn("metadata", models["data"][0])
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_cold_loads_static_model_then_warms(self):
        gate = Path(self.tmp.name) / "model.loaded"
        FakeOpenAIHandler.gate_path = str(gate)
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"static_models":["tiny-model"]}],
            "policies":{"default":{"expose_to_openclaw":True,"load_command":[sys.executable,"-c",f"from pathlib import Path; Path({str(gate)!r}).write_text('ready')"],"health_timeout_seconds":5}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())
            self.assertEqual(models["data"][0]["metadata"]["runtime_state"], "cold")
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            updated = store.load_catalog()[0]
            self.assertEqual(updated["state"], "ready")
            self.assertTrue(updated["healthy"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_admin_model_warm_and_load_guard(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            warm=urllib.request.Request(root+"/admin/models/fake/tiny-model/warm", data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(warm) as r:
                out=json.loads(r.read().decode())
            self.assertTrue(out["result"]["ok"])
            load=urllib.request.Request(root+"/admin/models/fake/tiny-model/load", data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(load) as r:
                out=json.loads(r.read().decode())
            self.assertTrue(out["result"]["ok"])
            self.assertEqual(out["result"]["stage"], "already_ready")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_sync_openclaw_dry_run_writes_receipt_and_smokes_gateway(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        receipt_path=Path(self.tmp.name)/"sync-receipt.json"
        openclaw_path=Path(self.tmp.name)/"openclaw.json"
        openclaw_path.write_text(json.dumps({"providers": {}}))
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            proc = subprocess.run([
                sys.executable, "-m", "lmo", "--config", str(cfg_path), "sync-openclaw", "--dry-run",
                "--openclaw-config", str(openclaw_path), "--gateway-smoke-url", root+"/admin/status", "--receipt-out", str(receipt_path)
            ], text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            receipt=json.loads(receipt_path.read_text())
            self.assertTrue(receipt["dry_run"])
            self.assertFalse(receipt["applied"])
            self.assertEqual(receipt["would_expose_count"], 2)
            self.assertIsNotNone(receipt["openclaw_config_sha256_before"])
            self.assertIsNone(receipt["openclaw_config_sha256_after"])
            self.assertTrue(receipt["gateway_smoke"]["ok"])
            self.assertEqual(json.loads(openclaw_path.read_text()), {"providers": {}})
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_sync_openclaw_apply_updates_config_with_backup_hash_and_gateway_smoke(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        receipt_path=Path(self.tmp.name)/"sync-apply-receipt.json"
        backup_dir=Path(self.tmp.name)/"backups"
        openclaw_path=Path(self.tmp.name)/"openclaw.json"
        original={"providers": {"existing": {"id": "existing", "name": "Keep Me"}}, "other": 1}
        openclaw_path.write_text(json.dumps(original, indent=2, sort_keys=True)+"\n")
        before_hash=hashlib.sha256(openclaw_path.read_bytes()).hexdigest()
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            proc = subprocess.run([
                sys.executable, "-m", "lmo", "--config", str(cfg_path), "sync-openclaw", "--no-dry-run",
                "--openclaw-config", str(openclaw_path), "--backup-dir", str(backup_dir),
                "--gateway-smoke-url", root+"/admin/status", "--receipt-out", str(receipt_path)
            ], text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            receipt=json.loads(receipt_path.read_text())
            self.assertFalse(receipt["dry_run"])
            self.assertTrue(receipt["applied"])
            self.assertEqual(receipt["openclaw_config_sha256_before"], before_hash)
            self.assertNotEqual(receipt["openclaw_config_sha256_after"], before_hash)
            self.assertEqual(receipt["backup_sha256"], before_hash)
            self.assertTrue(Path(receipt["backup_path"]).exists())
            self.assertTrue(receipt["gateway_smoke"]["ok"])
            self.assertTrue(receipt["gateway_smoke_after"]["ok"])
            updated=json.loads(openclaw_path.read_text())
            self.assertEqual(updated["other"], 1)
            self.assertIn("existing", updated["providers"])
            provider=updated["providers"]["enterprise-local-model-orchestrator"]
            self.assertEqual(provider["baseUrl"], "http://127.0.0.1:18100/v1")
            self.assertEqual(set(provider["models"]), {"fake/tiny-model", "fake/medium-model"})
        finally:
            srv.shutdown(); srv.server_close(); store.close()


if __name__ == "__main__":
    unittest.main()
