from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from lmo.catalog import ModelRecord, discover_catalog, parse_models_payload
from lmo.auth import AuthCache
from lmo.config import EndpointConfig, Policy, load_config
from lmo.fleet_sync import merge_hermes_provider, merge_openclaw_provider, openclaw_provider_blocks, parse_fleet_sync_config, sync_fleet
from lmo.server import create_server
from lmo.state import StateStore


class FakeOpenAIHandler(BaseHTTPRequestHandler):
    gate_path: str | None = None
    last_headers: dict[str, str] = {}
    last_body: dict = {}
    sleep_seconds: float = 0.0

    def log_message(self, *args):
        pass

    @classmethod
    def enabled(cls) -> bool:
        return cls.gate_path is None or Path(cls.gate_path).exists()

    def do_GET(self):
        if self.path == "/v1/models":
            models = [{"id":"tiny-model", "contextWindow": 65536, "maxTokens": 4096},{"id":"medium-model"}] if self.enabled() else []
            self._send({"object":"list","data":models})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        n=int(self.headers.get("Content-Length", "0") or "0")
        body=json.loads(self.rfile.read(n).decode()) if n else {}
        type(self).last_headers = {k: v for k, v in self.headers.items()}
        type(self).last_body = body
        if type(self).sleep_seconds:
            time.sleep(type(self).sleep_seconds)
        if self.path == "/v1/chat/completions" and self.enabled():
            self._send({"id":"fake","choices":[{"message":{"role":"assistant","content":"ok:"+body.get("model","")}}]})
        elif self.path == "/v1/responses" and self.enabled():
            self._send({"id":"fake-response","output_text":"ok-response:"+body.get("model","")})
        elif self.path.startswith("/v1beta/models/") and self.path.endswith(":generateContent?key=test-token") and self.enabled():
            self._send({"candidates":[{"content":{"parts":[{"text":"ok-google"}]}}]})
        elif self.path == "/v1/completions" and self.enabled():
            self._send({"id":"fake-completion","choices":[{"text":"ok-completion:"+body.get("model","")}]} )
        else:
            self.send_response(503); self.end_headers()

    def _send(self, obj):
        data=json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)


class FakeOllamaHandler(BaseHTTPRequestHandler):
    available_models = ["tiny-ollama"]
    resident_models: set[str] = set()

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            self._send({"object":"list","data":[{"id":m} for m in self.available_models]})
        elif self.path == "/api/ps":
            self._send({"models":[{"name":m} for m in sorted(self.resident_models)]})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        n=int(self.headers.get("Content-Length", "0") or "0")
        body=json.loads(self.rfile.read(n).decode()) if n else {}
        if self.path == "/api/generate":
            model=str(body.get("model") or "")
            if body.get("keep_alive") == 0:
                self.resident_models.discard(model)
            elif model:
                self.resident_models.add(model)
            self._send({"response":"ollama-ok","done":True})
        elif self.path == "/v1/chat/completions":
            model=str(body.get("model") or "")
            self.resident_models.add(model)
            self._send({"id":"ollama-chat","choices":[{"message":{"role":"assistant","content":"ollama:"+model}}]})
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
        FakeOpenAIHandler.gate_path = None
        FakeOpenAIHandler.last_headers = {}
        FakeOpenAIHandler.last_body = {}
        FakeOpenAIHandler.sleep_seconds = 0.0
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        self.fake_thread=threading.Thread(target=self.fake.serve_forever, daemon=True); self.fake_thread.start()
        self.base=f"http://127.0.0.1:{self.fake.server_port}/v1"
        self.tmp=tempfile.TemporaryDirectory()

    def tearDown(self):
        self.fake.shutdown(); self.fake.server_close(); self.tmp.cleanup()
        FakeOpenAIHandler.gate_path = None
        FakeOpenAIHandler.last_headers = {}
        FakeOpenAIHandler.last_body = {}
        FakeOpenAIHandler.sleep_seconds = 0.0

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

    def test_static_external_models_with_auth_are_ready_even_when_not_listed(self):
        gate = Path(self.tmp.name) / "model.loaded"
        FakeOpenAIHandler.gate_path = str(gate)
        records=discover_catalog([EndpointConfig(name="pioneer", base_url=self.base, static_models=["static-model"], auth_header=True)], {"default": Policy()})
        self.assertEqual(records[0].id, "pioneer/static-model")
        self.assertEqual(records[0].state, "ready")
        self.assertTrue(records[0].healthy)

    def test_allowed_models_filters_discovered_and_static_records(self):
        records=discover_catalog([EndpointConfig(
            name="pioneer",
            base_url=self.base,
            static_models=["static-extra", "hidden-static"],
            allowed_models=["medium-model", "static-extra"],
            auth_header=True,
        )], {"default": Policy()})
        self.assertEqual([r.id for r in records], ["pioneer/medium-model", "pioneer/static-extra"])
        self.assertTrue(all(r.provider == "pioneer" for r in records))

    def test_state_store_prunes_models_missing_from_latest_catalog(self):
        store=StateStore(Path(self.tmp.name)/"state.sqlite")
        try:
            first=discover_catalog([EndpointConfig(name="fake", base_url=self.base)], {"default": Policy()})
            store.save_catalog(first)
            self.assertEqual({r["id"] for r in store.load_catalog()}, {"fake/tiny-model", "fake/medium-model"})
            second=discover_catalog([EndpointConfig(name="fake", base_url=self.base, allowed_models=["medium-model"])], {"default": Policy()})
            store.save_catalog(second)
            self.assertEqual({r["id"] for r in store.load_catalog()}, {"fake/medium-model"})
        finally:
            store.close()

    def test_state_store_keeps_failed_external_request_idle_not_busy(self):
        store=StateStore(Path(self.tmp.name)/"state.sqlite")
        try:
            store.save_catalog([ModelRecord(
                id="cloud/model",
                provider="cloud",
                endpoint="http://example.test/v1",
                route_model="model",
                configured=True,
                routeable=True,
                healthy=True,
                loaded=True,
                state="ready",
                benchmark_eligible=False,
                expose_to_openclaw=True,
            )])
            store.begin_request("cloud/model")
            updated=store.end_request("cloud/model", ok=False, error="HTTPError:400")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["active_requests"], 0)
            self.assertEqual(updated["state"], "idle")
            self.assertTrue(updated["healthy"])
            self.assertTrue(updated["loaded"])
        finally:
            store.close()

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

    def test_state_store_serializes_concurrent_benchmark_lease_acquisition(self):
        store=StateStore(Path(self.tmp.name)/"state.sqlite")
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
                results=list(pool.map(lambda i: store.acquire_lease(f"holder-{i}", "fake/tiny"), range(20)))
            self.assertEqual(sum(1 for r in results if r.get("ok")), 1)
            self.assertEqual(sum(1 for r in results if not r.get("ok") and r.get("reason") == "lease_active"), 19)
        finally:
            store.close()

    def test_auth_cache_singleflights_concurrent_secret_resolution(self):
        count_path=Path(self.tmp.name)/"auth-count.txt"
        secret_script=Path(self.tmp.name)/"slow-secret.py"
        secret_script.write_text("""
import json, os, time
from pathlib import Path
p=Path(__import__('sys').argv[1])
time.sleep(0.15)
with open(p, 'a') as f:
    f.write(str(os.getpid()) + '\\n')
print(json.dumps({'values': {'API_KEY': 'test-token'}}))
""".strip())
        endpoint=EndpointConfig(name="slow", base_url=self.base, api_key_command=f"{sys.executable} {secret_script} {count_path}", api_key_json_key="API_KEY", auth_header=True, auth_cache_ttl_seconds=60)
        cache=AuthCache()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            keys=list(pool.map(lambda _: cache.resolve_api_key(endpoint), range(8)))
        self.assertEqual(keys, ["test-token"] * 8)
        self.assertEqual(len(count_path.read_text().splitlines()), 1)

    def test_proxy_rejects_concurrent_requests_above_policy_limit(self):
        FakeOpenAIHandler.sleep_seconds = 0.25
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":1}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            def call(_):
                req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        r.read(); return r.status
                except urllib.error.HTTPError as exc:
                    exc.read(); return exc.code
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                codes=list(pool.map(call, range(8)))
            self.assertEqual(codes.count(200), 1, codes)
            self.assertEqual(codes.count(429), 7, codes)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def _server_from_config(self, cfg_path: Path):
        cfg=load_config(cfg_path)
        store=StateStore(cfg.state_path)
        srv=create_server("127.0.0.1", 0, cfg, store)
        thread=threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
        return srv, store

    def test_admin_api_and_chat_proxy(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())
            self.assertEqual({m["id"] for m in models["data"]}, {"fake/tiny-model", "fake/medium-model"})
            self.assertIn("metadata", models["data"][0])
            tiny = next(m for m in models["data"] if m["id"] == "fake/tiny-model")
            self.assertEqual(tiny["metadata"]["context_window"], 65536)
            self.assertEqual(tiny["metadata"]["max_output_tokens"], 4096)
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            req=urllib.request.Request(root+"/v1/completions", data=json.dumps({"model":"fake/tiny-model","prompt":"hi"}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["text"], "ok-completion:tiny-model")
            updated = store.get_model("fake/tiny-model")
            self.assertIsNotNone(updated)
            deadline = time.time() + 2
            while updated["active_requests"] != 0 and time.time() < deadline:
                time.sleep(0.02)
                updated = store.get_model("fake/tiny-model")
            self.assertEqual(updated["active_requests"], 0)
            self.assertGreaterEqual(updated["request_count"], 2)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_config_parses_aliases_tracing_and_canaries(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        cfg_path.write_text(json.dumps({
            "state_path": str(Path(self.tmp.name)/"state.sqlite"),
            "model_aliases": {"citadel/code": {"target": "fake/tiny-model", "description": "code lane"}},
            "trace_enabled": True,
            "trace_retention_limit": 123,
            "canary_interval_seconds": 0,
            "canaries": [{"id": "frontier", "model": "citadel/code", "expect_contains": "ok:"}],
        }))
        cfg=load_config(cfg_path)
        self.assertEqual(cfg.model_aliases["citadel/code"].target, "fake/tiny-model")
        self.assertEqual(cfg.model_aliases["citadel/code"].description, "code lane")
        self.assertEqual(cfg.trace_retention_limit, 123)
        self.assertEqual(cfg.canaries[0].id, "frontier")
        self.assertEqual(cfg.canaries[0].model, "citadel/code")

    def test_alias_routes_through_target_and_records_hash_only_trace(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "model_aliases": {"citadel/code": {"target": "fake/tiny-model", "description": "code lane"}},
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())["data"]
            alias=next(m for m in models if m["id"] == "citadel/code")
            self.assertTrue(alias["metadata"]["alias"])
            self.assertEqual(alias["metadata"]["target"], "fake/tiny-model")
            payload={"model":"citadel/code","messages":[{"role":"user","content":"secret prompt should not be stored"}]}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json", "X-Citadel-Caller":"unit-test"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
                trace_id=r.headers.get("X-Citadel-Trace-Id")
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertTrue(trace_id)
            traces=store.recent_traces()
            self.assertEqual(traces[0]["trace_id"], trace_id)
            self.assertEqual(traces[0]["model_requested"], "citadel/code")
            self.assertEqual(traces[0]["model_resolved"], "fake/tiny-model")
            self.assertEqual(traces[0]["alias_target"], "fake/tiny-model")
            self.assertEqual(traces[0]["caller"], "unit-test")
            self.assertIn("prompt_hash", traces[0])
            self.assertNotIn("secret prompt", json.dumps(traces[0]))
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_trace_save_failure_is_best_effort_and_does_not_leave_model_busy(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "model_aliases": {"citadel/fast": "fake/tiny-model"},
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"max_concurrent_requests": 1, "expose_to_openclaw":True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        def broken_save_trace(*args, **kwargs):
            raise RuntimeError("sqlite temporarily unavailable")
        store.save_trace = broken_save_trace  # type: ignore[method-assign]
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"citadel/fast","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            updated=store.get_model("fake/tiny-model")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["active_requests"], 0)
            self.assertEqual(updated["state"], "idle")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_trace_payload_hashes_false_omits_prompt_and_response_hashes(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "trace_payload_hashes": False,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"no hash please"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
            trace=store.recent_traces()[0]
            self.assertEqual(trace["payload_mode"], "metadata_only")
            self.assertNotIn("prompt_hash", trace)
            self.assertNotIn("response_hash", trace)
            self.assertNotIn("no hash please", json.dumps(trace))
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_admin_canary_run_updates_route_health_without_background_worker(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "model_aliases": {"citadel/fast": "fake/tiny-model"},
            "canaries": [{"id": "fast", "model": "citadel/fast", "prompt": "hi", "expect_contains": "ok:tiny-model", "max_tokens": 16}],
            "canary_interval_seconds": 0,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/admin/canaries/run", data=b"{}", headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertTrue(out["ok"])
            self.assertEqual(out["data"][0]["id"], "fast")
            self.assertTrue(out["data"][0]["trace_id"])
            health=store.route_health()
            self.assertEqual(health[0]["route_id"], "fast")
            self.assertTrue(health[0]["ok"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_configured_auth_fails_closed_when_env_token_missing(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        os.environ.pop("CITADEL_TEST_MISSING_TOKEN", None)
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "admin_api_key_env":"CITADEL_TEST_MISSING_TOKEN", "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/admin/status")
            self.assertEqual(ctx.exception.code, 401)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_configured_admin_and_proxy_auth_require_bearer_token(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        os.environ["CITADEL_TEST_ADMIN_TOKEN"] = "admin-token"
        os.environ["CITADEL_TEST_PROXY_TOKEN"] = "proxy-token"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "admin_api_key_env":"CITADEL_TEST_ADMIN_TOKEN", "proxy_api_key_env":"CITADEL_TEST_PROXY_TOKEN", "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(root+"/admin/status")
            self.assertEqual(ctx.exception.code, 401)
            req=urllib.request.Request(root+"/admin/status", headers={"Authorization":"Bearer admin-token"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.loads(r.read().decode())["ok"], True)
            payload={"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 401)
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json", "Authorization":"Bearer proxy-token"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
        finally:
            srv.shutdown(); srv.server_close(); store.close()
            os.environ.pop("CITADEL_TEST_ADMIN_TOKEN", None)
            os.environ.pop("CITADEL_TEST_PROXY_TOKEN", None)

    def test_proxy_returns_structured_errors_for_invalid_and_oversized_bodies(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "max_body_bytes":20, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            bad=urllib.request.Request(root+"/v1/chat/completions", data=b"{not-json", headers={"Content-Type":"application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad)
            self.assertEqual(ctx.exception.code, 400)
            self.assertEqual(json.loads(ctx.exception.read().decode())["error"]["type"], "invalid_json")
            big=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"this body is too large"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(big)
            self.assertEqual(ctx.exception.code, 413)
            self.assertEqual(json.loads(ctx.exception.read().decode())["error"]["type"], "body_too_large")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_endpoint_api_key_does_not_send_auth_header_unless_enabled(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        secret_script=Path(self.tmp.name)/"secret.py"
        secret_script.write_text("import sys; print('should-not-run', file=sys.stderr); raise SystemExit(9)")
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"api_key_command": f"{sys.executable} {secret_script}","auth_header":False}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertIsNone(FakeOpenAIHandler.last_headers.get("Authorization"))
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_auth_errors_are_redacted_from_catalog_state(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        secret_script=Path(self.tmp.name)/"bad-secret.py"
        secret_script.write_text("import sys; print('SECRET=abc123', file=sys.stderr); raise SystemExit(7)")
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"api_key_command": f"{sys.executable} {secret_script}","api_key_json_key":"API_KEY","auth_header":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            errors=json.dumps(store.load_catalog())
            self.assertIn("api_key_command_failed:7", errors)
            self.assertNotIn("abc123", errors)
            self.assertNotIn("SECRET", errors)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_applies_endpoint_auth_params_and_compat(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        secret_script=Path(self.tmp.name)/"secret.py"
        secret_script.write_text("import json; print(json.dumps({'values': {'PIONEER_API_KEY': 'test-token'}}))")
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{
                "name":"pioneer",
                "base_url":self.base,
                "enabled":True,
                "api_key_command": f"{sys.executable} {secret_script}",
                "api_key_json_key":"PIONEER_API_KEY",
                "auth_header":True,
                "params":{"store":False},
                "compat":{"requiresStringContent":True,"strictMessageKeys":True,"supportsDeveloperRole":False}
            }],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            payload={"model":"pioneer/tiny-model","messages":[{"role":"developer","content":[{"type":"text","text":"dev"}],"extra":"drop"},{"role":"user","content":"hi","tool_calls":[]}]}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertEqual(FakeOpenAIHandler.last_headers.get("Authorization"), "Bearer test-token")
            self.assertEqual(FakeOpenAIHandler.last_body.get("store"), False)
            self.assertEqual(FakeOpenAIHandler.last_body["messages"][0], {"role":"system","content":"dev"})
            self.assertEqual(FakeOpenAIHandler.last_body["messages"][1], {"role":"user","content":"hi"})
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_caches_endpoint_auth_headers_between_requests(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        count_path=Path(self.tmp.name)/"secret-count.txt"
        secret_script=Path(self.tmp.name)/"secret.py"
        secret_script.write_text("""
import json
from pathlib import Path
p=Path(__import__('sys').argv[1])
n=int(p.read_text() or '0') if p.exists() else 0
p.write_text(str(n+1))
print(json.dumps({'values': {'PIONEER_API_KEY': 'test-token'}}))
""".strip())
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{
                "name":"pioneer",
                "base_url":self.base,
                "enabled":True,
                "api_key_command": f"{sys.executable} {secret_script} {count_path}",
                "api_key_json_key":"PIONEER_API_KEY",
                "auth_header":True,
                "auth_cache_ttl_seconds":300
            }],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            for _ in range(2):
                req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"pioneer/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                with urllib.request.urlopen(req) as r:
                    out=json.loads(r.read().decode())
                self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertEqual(count_path.read_text(), "1")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_google_resolves_api_key_once_for_repeated_requests(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        count_path=Path(self.tmp.name)/"google-secret-count.txt"
        secret_script=Path(self.tmp.name)/"google-secret.py"
        secret_script.write_text("""
import json
from pathlib import Path
p=Path(__import__('sys').argv[1])
n=int(p.read_text() or '0') if p.exists() else 0
p.write_text(str(n+1))
print(json.dumps({'values': {'GOOGLE_API_KEY': 'test-token'}}))
""".strip())
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"google","base_url":self.base.replace('/v1','/v1beta'),"kind":"google-generative-ai","enabled":True,"static_only":True,"static_models":["gemini-test"],"api_key_command": f"{sys.executable} {secret_script} {count_path}","api_key_json_key":"GOOGLE_API_KEY","auth_header_name":"","auth_cache_ttl_seconds":300}],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            for _ in range(2):
                req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"google/gemini-test","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                with urllib.request.urlopen(req) as r:
                    out=json.loads(r.read().decode())
                self.assertEqual(out["choices"][0]["message"]["content"], "ok-google")
            self.assertEqual(count_path.read_text(), "1")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_openai_responses_adapter_returns_chat_shape(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"responses","base_url":self.base,"kind":"openai-responses","enabled":True,"static_only":True,"static_models":["response-model"],"auth_header":True}],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"responses/response-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok-response:response-model")
            self.assertEqual(FakeOpenAIHandler.last_body["model"], "response-model")
            self.assertIn("input", FakeOpenAIHandler.last_body)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_google_adapter_returns_chat_shape(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        secret_script=Path(self.tmp.name)/"secret.py"
        secret_script.write_text("import json; print(json.dumps({'values': {'GOOGLE_API_KEY': 'test-token'}}))")
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"google","base_url":self.base.replace('/v1','/v1beta'),"kind":"google-generative-ai","enabled":True,"static_only":True,"static_models":["gemini-test"],"api_key_command": f"{sys.executable} {secret_script}","api_key_json_key":"GOOGLE_API_KEY","auth_header_name":""}],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"google/gemini-test","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok-google")
            self.assertIn("contents", FakeOpenAIHandler.last_body)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_cold_loads_static_model_then_warms(self):
        gate = Path(self.tmp.name) / "model.loaded"
        FakeOpenAIHandler.gate_path = str(gate)
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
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
            deadline=time.time()+2
            while updated["state"] == "busy" and time.time() < deadline:
                time.sleep(0.02)
                updated = store.load_catalog()[0]
            self.assertEqual(updated["state"], "idle")
            self.assertTrue(updated["healthy"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_admin_model_warm_and_load_guard(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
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

    def test_ollama_idle_reaper_unloads_after_ttl(self):
        FakeOllamaHandler.resident_models = set()
        ollama = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllamaHandler)
        thread = threading.Thread(target=ollama.serve_forever, daemon=True); thread.start()
        cfg_path=Path(self.tmp.name)/"ollama-config.json"
        state_path=Path(self.tmp.name)/"ollama-state.sqlite"
        base=f"http://127.0.0.1:{ollama.server_port}/v1"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "idle_reaper_interval_seconds": 0.05,
            "endpoints":[{"name":"ollama","kind":"ollama","base_url":base,"enabled":True}],
            "policies":{"ollama":{"idle_ttl_seconds":0,"ollama_keep_alive":"1m","expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())
            self.assertEqual(models["data"][0]["metadata"]["runtime_state"], "cold")
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"ollama/tiny-ollama","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ollama:tiny-ollama")
            deadline=time.time()+2
            while time.time() < deadline and "tiny-ollama" in FakeOllamaHandler.resident_models:
                time.sleep(0.05)
            self.assertNotIn("tiny-ollama", FakeOllamaHandler.resident_models)
            updated = store.get_model("ollama/tiny-ollama")
            self.assertEqual(updated["state"], "cold")
            self.assertEqual(updated["last_unload_reason"], "idle_ttl_expired")
        finally:
            srv.shutdown(); srv.server_close(); store.close(); ollama.shutdown(); ollama.server_close()

    def test_ram_gate_blocks_benchmark_lease_when_threshold_violated(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":999999}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/admin/benchmark/lease", data=json.dumps({"holder":"bench","model":"fake/tiny-model"}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 503)
            out=json.loads(ctx.exception.read().decode())
            self.assertEqual(out["reason"], "ram_gate_blocked")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_sync_openclaw_dry_run_writes_receipt_and_smokes_gateway(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        receipt_path=Path(self.tmp.name)/"sync-receipt.json"
        openclaw_path=Path(self.tmp.name)/"openclaw.json"
        openclaw_path.write_text(json.dumps({"providers": {}}))
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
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
        cfg_path.write_text(json.dumps({"state_path": str(state_path), "ram_gate":{"min_free_gb":0}, "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}], "policies":{"default":{"expose_to_openclaw":True}}}))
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
            provider=updated["providers"]["citadel"]
            self.assertEqual(provider["baseUrl"], "http://127.0.0.1:18100/v1")
            self.assertEqual({m["id"] for m in provider["models"]}, {"fake/tiny-model", "fake/medium-model"})
            tiny = next(m for m in provider["models"] if m["id"] == "fake/tiny-model")
            self.assertEqual(tiny["contextWindow"], 65536)
            self.assertEqual(tiny["maxTokens"], 4096)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_fleet_merge_shapes_cover_openclaw_and_hermes(self):
        provider={"api":"openai-completions","apiKey":"citadel-local","baseUrl":"http://x/v1","models":[{"id":"m"}]}
        full=merge_openclaw_provider({"models":{"providers":{"old":{}}},"agents":{"defaults":{"models":{"old/model":{}}}}}, provider)
        self.assertEqual(full["models"]["providers"]["citadel"]["baseUrl"], "http://x/v1")
        self.assertIn("citadel/m", full["agents"]["defaults"]["models"])
        self.assertIn("old/model", full["agents"]["defaults"]["models"])
        agent=merge_openclaw_provider({"providers":{"old":{}}}, provider)
        self.assertEqual(agent["providers"]["citadel"]["models"][0]["id"], "m")
        hermes=merge_hermes_provider({"providers":{"old":{}}}, {"base_url":"http://x/v1","api_key":"citadel-local","models":["m"]})
        self.assertEqual(hermes["providers"]["citadel"]["models"], ["m"])

    def test_openclaw_citadel_buckets_group_models_and_prune_stale_refs(self):
        records = [
            {"id":"azure-openai-responses/gpt-5.5", "provider":"azure-openai-responses", "route_model":"gpt-5.5"},
            {"id":"azure-openai-responses/gpt-5.3-codex", "provider":"azure-openai-responses", "route_model":"gpt-5.3-codex"},
            {"id":"kimi-code/kimi-for-coding", "provider":"kimi-code", "route_model":"kimi-for-coding"},
            {"id":"omlx/Qwen3.6-27B", "provider":"omlx", "route_model":"Qwen3.6-27B"},
            {"id":"rapid-mlx/qwen35-2b-mlx4", "provider":"rapid-mlx", "route_model":"qwen35-2b-mlx4"},
        ]
        buckets = openclaw_provider_blocks(records, "http://x/v1")
        self.assertIn("citadel", buckets)
        self.assertIn("citadel-code", buckets)
        self.assertIn("citadel-local-fast", buckets)
        self.assertIn("citadel-local-large", buckets)
        self.assertIn("citadel-all", buckets)
        self.assertEqual({m["id"] for m in buckets["citadel-code"]["models"]}, {
            "azure-openai-responses/gpt-5.3-codex",
            "kimi-code/kimi-for-coding",
            "omlx/Qwen3.6-27B",
            "rapid-mlx/qwen35-2b-mlx4",
        })
        full = merge_openclaw_provider({
            "models":{"providers":{"citadel":{"models":[{"id":"stale"}]},"citadel-old":{"models":[]},"old":{}}},
            "agents":{"defaults":{"models":{"citadel/stale":{},"citadel-old/stale":{},"old/model":{}}}},
        }, buckets)
        self.assertNotIn("citadel-old", full["models"]["providers"])
        self.assertIn("citadel-all", full["models"]["providers"])
        self.assertNotIn("citadel/stale", full["agents"]["defaults"]["models"])
        self.assertIn("citadel/azure-openai-responses/gpt-5.5", full["agents"]["defaults"]["models"])
        self.assertIn("citadel-all/rapid-mlx/qwen35-2b-mlx4", full["agents"]["defaults"]["models"])
        self.assertIn("old/model", full["agents"]["defaults"]["models"])

    def test_sync_fleet_local_targets_writes_receipt_and_dashboard_api(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        latest_path=Path(self.tmp.name)/"latest.json"
        openclaw_config=Path(self.tmp.name)/"openclaw.json"
        openclaw_models=Path(self.tmp.name)/"models.json"
        hermes_config=Path(self.tmp.name)/"config.yaml"
        openclaw_config.write_text(json.dumps({"models":{"providers":{}}}))
        openclaw_models.write_text(json.dumps({"providers":{}}))
        hermes_config.write_text("providers:\n  existing:\n    models: []\n")
        raw_config={
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True}},
            "fleet_sync":{
                "proxy_base_url":"http://127.0.0.1:18100/v1",
                "latest_receipt_path":str(latest_path),
                "backup_dir":str(Path(self.tmp.name)/"backups"),
                "targets":[
                    {"id":"openclaw","kind":"openclaw","host":"local","config_path":str(openclaw_config),"models_path":str(openclaw_models)},
                    {"id":"hermes","kind":"hermes","host":"local","config_path":str(hermes_config)},
                ]
            }
        }
        cfg_path.write_text(json.dumps(raw_config))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            raw_config["fleet_sync"]["health_url"] = root+"/admin/status"
            cfg_path.write_text(json.dumps(raw_config))
            cfg=load_config(cfg_path)
            receipt=sync_fleet(cfg, parse_fleet_sync_config(cfg.fleet_sync), dry_run=False)
            self.assertTrue(receipt["ok"], receipt)
            self.assertTrue(latest_path.exists())
            self.assertIn("citadel", openclaw_config.read_text())
            self.assertIn("citadel", openclaw_models.read_text())
            self.assertIn("citadel", hermes_config.read_text())
            with urllib.request.urlopen(root+"/") as r:
                html=r.read().decode()
            self.assertIn("<title>Citadel</title>", html)
            with urllib.request.urlopen(root+"/admin/fleet-sync") as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["latest"]["model_count"], 2)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_auth_cache_stats_track_hits_misses_invalidations(self):
        cache = AuthCache()
        secret_script = Path(self.tmp.name) / "secret.py"
        secret_script.write_text(
            "import json,sys\n"
            "p=sys.argv[1]\n"
            "n=int(open(p).read() or '0') if __import__('os').path.exists(p) else 0\n"
            "open(p,'w').write(str(n+1))\n"
            "print(json.dumps({'values':{'API_KEY':'tok-'+str(n+1)}}))\n"
        )
        count = Path(self.tmp.name) / "cnt.txt"
        endpoint = EndpointConfig(
            name="stat", base_url=self.base,
            api_key_command=f"{sys.executable} {secret_script} {count}",
            api_key_json_key="API_KEY", auth_header=True, auth_cache_ttl_seconds=60,
        )
        # first call -> miss
        k1 = cache.resolve_api_key(endpoint)
        # 3 more -> all hits
        for _ in range(3):
            cache.resolve_api_key(endpoint)
        # invalidate, next call -> miss again
        cache.invalidate(endpoint)
        cache.resolve_api_key(endpoint)
        stats = cache.stats()
        self.assertEqual(stats["misses"], 2, stats)
        self.assertEqual(stats["hits"], 3, stats)
        self.assertEqual(stats["invalidations"], 1, stats)
        self.assertEqual(stats["cached_endpoints"], 1, stats)
        # invalidating unknown endpoint is a no-op but still increments
        cache.invalidate(EndpointConfig(name="never", base_url="http://nope"))
        self.assertEqual(cache.stats()["invalidations"], 2)

    def test_sync_fleet_reports_auth_cache_stats_in_receipt(self):
        latest_path = Path(self.tmp.name) / "latest.json"
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        openclaw_config = Path(self.tmp.name) / "openclaw.json"
        openclaw_models = Path(self.tmp.name) / "models.json"
        hermes_config = Path(self.tmp.name) / "hermes.yaml"
        openclaw_config.write_text(json.dumps({"models": {"providers": {}}}))
        openclaw_models.write_text(json.dumps({"providers": {}}))
        hermes_config.write_text("providers:\n  existing:\n    models: []\n")
        # Pre-write a minimal config so _server_from_config can boot the server.
        # We will rewrite this once we know the bound port, then drive sync_fleet
        # directly against the same config.
        raw_config = {
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{"name": "fake", "base_url": self.base, "enabled": True}],
            "policies": {"default": {"expose_to_openclaw": True}},
            "fleet_sync": {
                "proxy_base_url": "http://127.0.0.1:0/v1",
                "health_url": "http://127.0.0.1:0/admin/status",
                "latest_receipt_path": str(latest_path),
                "backup_dir": str(Path(self.tmp.name) / "backups"),
                "targets": [
                    {"id": "openclaw", "kind": "openclaw", "host": "local", "config_path": str(openclaw_config), "models_path": str(openclaw_models)},
                    {"id": "hermes", "kind": "hermes", "host": "local", "config_path": str(hermes_config)},
                ],
            },
        }
        cfg_path.write_text(json.dumps(raw_config))
        srv, store = self._server_from_config(cfg_path)
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            raw_config["fleet_sync"]["proxy_base_url"] = root + "/v1"
            raw_config["fleet_sync"]["health_url"] = root + "/admin/status"
            cfg_path.write_text(json.dumps(raw_config))
            cfg = load_config(cfg_path)
            cache = AuthCache()
            receipt = sync_fleet(cfg, parse_fleet_sync_config(cfg.fleet_sync), dry_run=True, auth_cache=cache)
            self.assertIn("auth_cache_stats", receipt)
            self.assertIsInstance(receipt["auth_cache_stats"], dict)
            self.assertIn("hits", receipt["auth_cache_stats"])
            self.assertIn("misses", receipt["auth_cache_stats"])
            self.assertIn("invalidations", receipt["auth_cache_stats"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_admin_status_reports_auth_cache_stats(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{"name": "fake", "base_url": self.base, "enabled": True}],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root + "/admin/status") as r:
                body = json.loads(r.read().decode())
            self.assertIn("auth_cache_stats", body)
            self.assertIn("hits", body["auth_cache_stats"])
            self.assertIn("misses", body["auth_cache_stats"])
            self.assertIn("invalidations", body["auth_cache_stats"])
            self.assertIn("cached_endpoints", body["auth_cache_stats"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_bench_summarize_p50_p95_only_for_both_ok_pairs(self):
        from scripts.bench_direct_vs_citadel import summarize
        rows = [
            # model, trial, route, ms, status
            {"model": "m1", "trial": 1, "route": "direct",  "ms": 100.0, "status": 200, "text": "ok", "error": ""},
            {"model": "m1", "trial": 1, "route": "citadel", "ms": 110.0, "status": 200, "text": "ok", "error": ""},
            {"model": "m1", "trial": 2, "route": "direct",  "ms": 200.0, "status": 200, "text": "ok", "error": ""},
            {"model": "m1", "trial": 2, "route": "citadel", "ms": 150.0, "status": 200, "text": "ok", "error": ""},
            # direct failed -> entire pair excluded
            {"model": "m2", "trial": 1, "route": "direct",  "ms": 999.0, "status": 502, "text": "", "error": "x"},
            {"model": "m2", "trial": 1, "route": "citadel", "ms": 120.0, "status": 200, "text": "ok", "error": ""},
            # citadel failed -> entire pair excluded
            {"model": "m2", "trial": 2, "route": "direct",  "ms": 300.0, "status": 200, "text": "ok", "error": ""},
            {"model": "m2", "trial": 2, "route": "citadel", "ms": 999.0, "status": 504, "text": "", "error": "x"},
        ]
        summary, pairs = summarize(rows)
        # Only (m1, t1) and (m1, t2) are both-200
        self.assertEqual(summary["pairs_both_200"], 2)
        self.assertEqual(summary["rows"], 8)
        self.assertEqual(summary["rows_200"], 6)
        # direct values for both-200 pairs: [100, 200]; p50 = 150, p95 ~ 195
        self.assertEqual(summary["p50_direct_ms"], 150.0, summary)
        self.assertIsNotNone(summary["p95_direct_ms"])
        # citadel values: [110, 150]; p50 = 130
        self.assertEqual(summary["p50_citadel_ms"], 130.0, summary)
        # delta values: [10, -50]; p50 = -20
        self.assertEqual(summary["p50_delta_ms"], -20.0, summary)
        self.assertEqual(len(pairs), 2)
        self.assertEqual({(p["model"], p["trial"]) for p in pairs}, {("m1", 1), ("m1", 2)})


if __name__ == "__main__":
    unittest.main()
