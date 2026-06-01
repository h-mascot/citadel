from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            self._send({"object":"list","data":[{"id":"tiny-model"},{"id":"medium-model"}]})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        n=int(self.headers.get("Content-Length", "0") or "0")
        body=json.loads(self.rfile.read(n).decode()) if n else {}
        if self.path == "/v1/chat/completions":
            self._send({"id":"fake","choices":[{"message":{"role":"assistant","content":"ok:"+body.get("model","")}}]})
        else:
            self.send_response(404); self.end_headers()

    def _send(self, obj):
        data=json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        self.fake_thread=threading.Thread(target=self.fake.serve_forever, daemon=True); self.fake_thread.start()
        self.base=f"http://127.0.0.1:{self.fake.server_port}/v1"
        self.tmp=tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown(); self.fake.server_close(); self.tmp.cleanup()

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

    def test_admin_api_and_chat_proxy(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        cfg=load_config(cfg_path)
        store=StateStore(cfg.state_path)
        srv=create_server("127.0.0.1", 0, cfg, store)
        thread=threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())
            self.assertEqual({m["id"] for m in models["data"]}, {"fake/tiny-model", "fake/medium-model"})
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
        finally:
            srv.shutdown(); srv.server_close(); store.close()
    def test_admin_model_warm_and_load_guard(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        cfg=load_config(cfg_path)
        store=StateStore(cfg.state_path)
        srv=create_server("127.0.0.1", 0, cfg, store)
        thread=threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            warm=urllib.request.Request(root+"/admin/models/fake/tiny-model/warm", data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(warm) as r:
                out=json.loads(r.read().decode())
            self.assertTrue(out["result"]["ok"])
            load=urllib.request.Request(root+"/admin/models/fake/tiny-model/load", data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(load)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            srv.shutdown(); srv.server_close(); store.close()


if __name__ == "__main__":
    unittest.main()
