from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request
import yaml

from lmo.catalog import ModelRecord, discover_catalog, parse_models_payload
from lmo.auth import AuthCache
from lmo.config import EndpointConfig, Policy, load_config
from lmo.fleet_sync import alias_records_from_config, merge_hermes_provider, merge_openclaw_provider, openclaw_provider_block, openclaw_provider_blocks, parse_fleet_sync_config, sync_fleet
from lmo.ram import evaluate_ram_gate
from lmo.server import LMOHandler, _effective_ram_gate, create_server
from lmo.state import StateStore


class FakeOpenAIHandler(BaseHTTPRequestHandler):
    gate_path: str | None = None
    last_headers: dict[str, str] = {}
    last_body: dict = {}
    sleep_seconds: float = 0.0
    forced_error_status: int | None = None
    forced_error_body: dict | None = None
    forced_error_headers: dict[str, str] = {}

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
        if type(self).forced_error_status is not None:
            self._send_status(
                int(type(self).forced_error_status),
                type(self).forced_error_body or {"error": {"message": "forced upstream error"}},
                headers=type(self).forced_error_headers,
            )
            return
        if self.path == "/v1/chat/completions" and self.enabled():
            self._send({"id":"fake","choices":[{"message":{"role":"assistant","content":"ok:"+body.get("model","")}}]})
        elif self.path == "/v1/messages" and self.enabled():
            self._send({"id":"fake-anthropic","content":[{"type":"text","text":"ok-anthropic:"+body.get("model","")}],"usage":{"input_tokens":1,"output_tokens":1}})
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

    def _send_status(self, status: int, obj: dict, headers: dict[str, str] | None = None):
        data=json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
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


class RamGateCase(unittest.TestCase):
    def test_policy_ram_gate_overrides_positive_values_and_preserves_global_fallbacks(self):
        global_gate = {
            "min_free_gb": 5.0,
            "max_swap_used_gb": 2.0,
            "max_compressor_gb": 3.0,
        }
        policy = Policy(
            min_free_ram_gb=0.5,
            max_swap_used_gb=1.5,
            max_compressor_gb=0.0,
        )

        effective = _effective_ram_gate(global_gate, policy)
        self.assertEqual(effective, {
            "min_free_gb": 0.5,
            "max_swap_used_gb": 1.5,
            "max_compressor_gb": 3.0,
        })
        self.assertEqual(_effective_ram_gate(global_gate, Policy()), global_gate)

        metrics = {
            "ok": True,
            "free_gb": 1.0,
            "swap_used_gb": 1.0,
            "compressor_gb": 1.0,
        }
        self.assertTrue(evaluate_ram_gate(metrics, effective)["ok"])
        self.assertFalse(evaluate_ram_gate(metrics, global_gate)["ok"])


class ServerCase(unittest.TestCase):
    def setUp(self):
        FakeOpenAIHandler.gate_path = None
        FakeOpenAIHandler.last_headers = {}
        FakeOpenAIHandler.last_body = {}
        FakeOpenAIHandler.sleep_seconds = 0.0
        FakeOpenAIHandler.forced_error_status = None
        FakeOpenAIHandler.forced_error_body = None
        FakeOpenAIHandler.forced_error_headers = {}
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
        FakeOpenAIHandler.forced_error_status = None
        FakeOpenAIHandler.forced_error_body = None
        FakeOpenAIHandler.forced_error_headers = {}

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

    def test_state_store_reconciles_stale_snapshot_before_concurrency_gate(self):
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
            store.update_model_payload("cloud/model", active_requests=10, state="busy")

            result = store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=10,
                request={"trace_id": "req-1", "caller": "unit-test"},
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["payload"]["active_requests"], 1)
            self.assertEqual(len(store.active_requests()), 1)
            updated = store.end_request("cloud/model", ok=True, request_id="req-1")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["active_requests"], 0)
            self.assertEqual(updated["state"], "idle")
        finally:
            store.close()

    def test_state_store_does_not_expire_live_active_lease_on_hot_gate(self):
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
            first = store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=1,
                request={"trace_id": "long-live", "caller": "unit-test"},
            )
            self.assertTrue(first["ok"])
            row=store.conn.execute(
                "select payload from active_model_requests where request_id=?",
                ("long-live",),
            ).fetchone()
            payload=json.loads(row["payload"])
            payload["started_at"]=time.time() - 901
            store.conn.execute(
                "update active_model_requests set ts=?, payload=? where request_id=?",
                (time.time() - 901, json.dumps(payload), "long-live"),
            )
            store.conn.commit()

            second = store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=1,
                request={"trace_id": "second", "caller": "other"},
            )

            self.assertFalse(second["ok"])
            self.assertEqual(second["reason"], "model_busy")
            self.assertEqual(second["active_callers"], {"unit-test": 1})
            self.assertEqual(store.usage_summary()["active_count"], 1)
        finally:
            store.close()

    def test_legacy_begin_request_records_active_lease_for_concurrency_reconcile(self):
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

            first = store.try_begin_request("cloud/model", max_concurrent_requests=1)
            second = store.try_begin_request("cloud/model", max_concurrent_requests=1)

            self.assertTrue(first["ok"])
            self.assertFalse(second["ok"])
            self.assertEqual(second["active_requests"], 1)
            self.assertEqual(store.usage_summary()["active_count"], 1)
            store.end_request("cloud/model", ok=True)
            self.assertEqual(store.usage_summary()["active_count"], 0)
        finally:
            store.close()

    def test_end_request_does_not_decrement_reaped_request_twice(self):
        store=StateStore(Path(self.tmp.name)/"state.sqlite")
        reaper=None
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
            first=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=2,
                request={"trace_id":"req-a", "caller":"Ada"},
            )
            second=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=2,
                request={"trace_id":"req-b", "caller":"Book"},
            )
            self.assertTrue(first["ok"])
            self.assertTrue(second["ok"])
            row=store.conn.execute(
                "select payload from active_model_requests where request_id=?",
                ("req-a",),
            ).fetchone()
            payload=json.loads(row["payload"])
            payload["started_at"]=time.time() - 901
            store.conn.execute(
                "update active_model_requests set ts=?, payload=? where request_id=?",
                (time.time() - 901, json.dumps(payload), "req-a"),
            )
            store.conn.commit()

            reaper=StateStore(Path(self.tmp.name)/"state.sqlite")
            cleanup=reaper.reconcile_active_requests()
            self.assertEqual(cleanup["deleted_expired"], 1)
            self.assertEqual(reaper.get_model("cloud/model")["active_requests"], 1)
            self.assertEqual(reaper.usage_summary()["active_count"], 1)

            store.end_request("cloud/model", ok=True, request_id="req-a")
            self.assertEqual(store.get_model("cloud/model")["active_requests"], 1)
            self.assertEqual(store.usage_summary()["active_count"], 1)
            store.end_request("cloud/model", ok=True, request_id="req-b")
            self.assertEqual(store.get_model("cloud/model")["active_requests"], 0)
            self.assertEqual(store.usage_summary()["active_count"], 0)
        finally:
            if reaper:
                reaper.close()
            store.close()

    def test_state_store_open_and_usage_summary_do_not_reap_active_lease(self):
        store=StateStore(Path(self.tmp.name)/"state.sqlite")
        observer=None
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
            started=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=1,
                request={"trace_id":"long-call", "caller":"Ada"},
            )
            self.assertTrue(started["ok"])
            row=store.conn.execute(
                "select payload from active_model_requests where request_id=?",
                ("long-call",),
            ).fetchone()
            payload=json.loads(row["payload"])
            payload["started_at"]=time.time() - 901
            store.conn.execute(
                "update active_model_requests set ts=?, payload=? where request_id=?",
                (time.time() - 901, json.dumps(payload), "long-call"),
            )
            store.conn.commit()

            observer=StateStore(Path(self.tmp.name)/"state.sqlite")
            summary=observer.usage_summary()
            self.assertEqual(summary["active_count"], 1)
            self.assertEqual(observer.get_model("cloud/model")["active_requests"], 1)
            self.assertEqual(len(observer.active_requests()), 1)
        finally:
            if observer:
                observer.close()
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
            self.assertGreaterEqual(codes.count(200), 1, codes)
            self.assertGreaterEqual(codes.count(429) + codes.count(503), 1, codes)
            self.assertTrue(all(code in {200, 429, 503} for code in codes), codes)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_alias_override_changes_concurrency_limit_and_models_metadata(self):
        FakeOpenAIHandler.sleep_seconds = 0.25
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "model_aliases": {"citadel/frontier": {"target": "fake/tiny-model", "max_concurrent_requests": 3}},
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":1}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())["data"]
            alias=next(m for m in models if m["id"] == "citadel/frontier")
            self.assertEqual(alias["max_concurrent_requests"], 3)
            self.assertEqual(alias["available_concurrency"], 3)
            self.assertEqual(alias["metadata"]["max_concurrent_requests"], 3)
            self.assertEqual(alias["metadata"]["available_concurrency"], 3)

            def call(_):
                req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"citadel/frontier","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        r.read(); return r.status
                except urllib.error.HTTPError as exc:
                    exc.read(); return exc.code

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                codes=list(pool.map(call, range(4)))
            self.assertEqual(codes.count(200), 3, codes)
            self.assertEqual(codes.count(429), 1, codes)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_fairness_reserved_slots_block_single_caller_overflow(self):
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
            fairness={
                "enabled": True,
                "known_callers": ["Ada", "Book", "Spock"],
                "classes": {"interactive": {"reserved_per_caller": 1, "burst_per_caller": 3}},
            }

            first=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=3,
                request={"trace_id": "ada-1", "agent": "Ada", "caller": "Ada/openclaw/main", "traffic_class": "interactive"},
                fairness=fairness,
            )
            second=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=3,
                request={"trace_id": "ada-2", "agent": "Ada", "caller": "Ada/openclaw/main", "traffic_class": "interactive"},
                fairness=fairness,
            )
            book=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=3,
                request={"trace_id": "book-1", "agent": "Book", "caller": "Book/hermes/book-hermes", "traffic_class": "interactive"},
                fairness=fairness,
            )

            self.assertTrue(first["ok"])
            self.assertFalse(second["ok"])
            self.assertEqual(second["reason"], "reserved_capacity")
            self.assertEqual(second["reserved_gap"], 2)
            self.assertTrue(book["ok"])
        finally:
            store.close()

    def test_fairness_burst_counts_same_traffic_class_only(self):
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
            fairness={
                "enabled": True,
                "known_callers": ["Ada", "Book"],
                "classes": {
                    "interactive": {"reserved_per_caller": 1, "burst_per_caller": 1},
                    "cron": {"burst_per_caller": 1},
                },
            }

            interactive=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=4,
                request={"trace_id":"ada-interactive", "agent":"Ada", "caller":"Ada/openclaw/main", "traffic_class":"interactive"},
                fairness=fairness,
            )
            first_cron=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=4,
                request={"trace_id":"ada-cron-1", "agent":"Ada", "caller":"Ada/openclaw/main", "traffic_class":"cron"},
                fairness=fairness,
            )
            second_cron=store.try_begin_request(
                "cloud/model",
                max_concurrent_requests=4,
                request={"trace_id":"ada-cron-2", "agent":"Ada", "caller":"Ada/openclaw/main", "traffic_class":"cron"},
                fairness=fairness,
            )

            self.assertTrue(interactive["ok"])
            self.assertTrue(first_cron["ok"])
            self.assertFalse(second_cron["ok"])
            self.assertEqual(second_cron["reason"], "caller_busy")
            self.assertEqual(second_cron["traffic_class"], "cron")
        finally:
            store.close()

    def test_fairness_caps_cron_traffic_separately(self):
        FakeOpenAIHandler.sleep_seconds = 1.0
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "fairness": {
                "models": {
                    "fake/tiny-model": {
                        "enabled": True,
                        "classes": {
                            "interactive": {"burst_per_caller": 3},
                            "cron": {"max_concurrent": 1, "queue_timeout_seconds": 0},
                        },
                    }
                }
            },
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":4}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"

            def cron_call():
                req=urllib.request.Request(
                    root+"/v1/chat/completions",
                    data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"cron"}]}).encode(),
                    headers={"Content-Type":"application/json", "X-OpenClaw-Agent":"Ada", "X-OpenClaw-Source":"cron"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
                    return r.status

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                in_flight=pool.submit(cron_call)
                deadline=time.time()+2
                while store.usage_summary()["active_count"] < 1 and time.time() < deadline:
                    time.sleep(0.02)
                req=urllib.request.Request(
                    root+"/v1/chat/completions",
                    data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"cron2"}]}).encode(),
                    headers={"Content-Type":"application/json", "X-OpenClaw-Agent":"Book", "X-OpenClaw-Source":"cron"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 429)
                body=json.loads(ctx.exception.read().decode())
                self.assertEqual(body["error"]["fairness_reason"], "cron_busy")
                self.assertEqual(body["error"]["traffic_class"], "cron")
                self.assertEqual(body["error"]["active_class"], 1)
                self.assertEqual(in_flight.result(timeout=5), 200)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_fairness_rejects_do_not_trigger_global_throttle(self):
        FakeOpenAIHandler.sleep_seconds = 0.3
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "storm_429_threshold": 1,
            "storm_cooldown_seconds": 2.0,
            "fairness": {
                "models": {
                    "fake/tiny-model": {
                        "enabled": True,
                        "classes": {
                            "interactive": {"burst_per_caller": 1, "queue_timeout_seconds": 0}
                        },
                    }
                }
            },
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":2}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"

            def call(agent: str, content: str):
                req=urllib.request.Request(
                    root+"/v1/chat/completions",
                    data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":content}]}).encode(),
                    headers={"Content-Type":"application/json", "X-OpenClaw-Agent":agent, "X-OpenClaw-Source":"telegram"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
                    return r.status

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                in_flight=pool.submit(lambda: call("Ada", "ada-active"))
                deadline=time.time()+2
                while store.usage_summary()["active_count"] < 1 and time.time() < deadline:
                    time.sleep(0.02)
                for _ in range(3):
                    req=urllib.request.Request(
                        root+"/v1/chat/completions",
                        data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"ada-over-burst"}]}).encode(),
                        headers={"Content-Type":"application/json", "X-OpenClaw-Agent":"Ada", "X-OpenClaw-Source":"telegram"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 429)
                    body=json.loads(ctx.exception.read().decode())
                    self.assertEqual(body["error"]["type"], "caller_busy")
                self.assertEqual(call("Book", "book-should-pass"), 200)
                self.assertEqual(in_flight.result(timeout=5), 200)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_fairness_queue_waits_for_busy_slot(self):
        FakeOpenAIHandler.sleep_seconds = 0.2
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "fairness": {
                "models": {
                    "fake/tiny-model": {
                        "enabled": True,
                        "classes": {
                            "interactive": {
                                "burst_per_caller": 3,
                                "queue_timeout_seconds": 1,
                                "queue_poll_seconds": 0.05,
                            }
                        },
                    }
                }
            },
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":1}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"

            def call(content: str):
                req=urllib.request.Request(
                    root+"/v1/chat/completions",
                    data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":content}]}).encode(),
                    headers={"Content-Type":"application/json", "X-OpenClaw-Agent":"Ada", "X-OpenClaw-Source":"telegram"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
                    return r.status, r.headers.get("X-Citadel-Trace-Id")

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                in_flight=pool.submit(lambda: call("first"))
                deadline=time.time()+2
                while store.usage_summary()["active_count"] < 1 and time.time() < deadline:
                    time.sleep(0.02)
                status, trace_id=call("second")
                self.assertEqual(status, 200)
                self.assertEqual(in_flight.result(timeout=5)[0], 200)
            trace=None
            deadline=time.time()+2
            while trace is None and time.time() < deadline:
                trace=store.get_trace(str(trace_id))
                if trace is None:
                    time.sleep(0.02)
            self.assertIsNotNone(trace)
            assert trace is not None
            self.assertGreater(trace.get("queue_attempts", 0), 1)
            self.assertGreater(trace.get("queue_wait_ms", 0), 0)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_model_busy_429_records_storm_and_precheck_returns_503(self):
        FakeOpenAIHandler.sleep_seconds = 0.3
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "storm_429_threshold": 1,
            "storm_cooldown_seconds": 2.0,
            "storm_429_window_seconds": 5.0,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":1}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                in_flight = pool.submit(lambda: urllib.request.urlopen(req, timeout=5).read())
                deadline=time.time()+2
                while store.usage_summary()["active_count"] < 1 and time.time() < deadline:
                    time.sleep(0.02)
                with self.assertRaises(urllib.error.HTTPError) as busy_ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertIn(busy_ctx.exception.code, {429, 503})
                busy_body=json.loads(busy_ctx.exception.read().decode())
                self.assertIn(busy_body["error"]["type"], {"model_busy", "model_throttled"})
                self.assertIn(busy_ctx.exception.headers["X-Citadel-Error-Type"], {"model_busy", "model_throttled"})
                with self.assertRaises(urllib.error.HTTPError) as throttled_ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(throttled_ctx.exception.code, 503)
                throttled_body=json.loads(throttled_ctx.exception.read().decode())
                self.assertEqual(throttled_body["error"]["type"], "model_throttled")
                self.assertEqual(throttled_ctx.exception.headers["X-Citadel-Error-Type"], "model_throttled")
                self.assertGreaterEqual(int(throttled_ctx.exception.headers["Retry-After"]), 1)
                in_flight.result(timeout=5)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_upstream_429_is_classified_and_followed_by_throttle_gate(self):
        FakeOpenAIHandler.forced_error_status = 429
        FakeOpenAIHandler.forced_error_body = {"error": {"message": "too many requests"}}
        FakeOpenAIHandler.forced_error_headers = {"Retry-After": "1"}
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "storm_429_threshold": 1,
            "storm_cooldown_seconds": 2.0,
            "storm_429_window_seconds": 5.0,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":4}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as rate_ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(rate_ctx.exception.code, 429)
            rate_body=json.loads(rate_ctx.exception.read().decode())
            self.assertEqual(rate_body["error"]["type"], "upstream_rate_limited")
            self.assertEqual(rate_ctx.exception.headers["X-Citadel-Error-Type"], "upstream_rate_limited")
            self.assertEqual(rate_ctx.exception.headers["X-Citadel-Upstream-Status"], "429")
            with self.assertRaises(urllib.error.HTTPError) as throttled_ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(throttled_ctx.exception.code, 503)
            throttled_body=json.loads(throttled_ctx.exception.read().decode())
            self.assertEqual(throttled_body["error"]["type"], "model_throttled")
            self.assertEqual(throttled_ctx.exception.headers["X-Citadel-Error-Type"], "model_throttled")
            self.assertGreaterEqual(int(throttled_ctx.exception.headers["Retry-After"]), 1)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def _server_from_config(self, cfg_path: Path):
        cfg=load_config(cfg_path)
        store=StateStore(cfg.state_path)
        srv=create_server("127.0.0.1", 0, cfg, store)
        thread=threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
        return srv, store

    def test_admin_catalog_refresh_preserves_live_codex_records_without_duplicates(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{"name": "fake", "base_url": self.base, "enabled": True}],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        runtime_record = ModelRecord(
            id="openai-codex/gpt-5.6-luna",
            provider="openai-codex",
            endpoint="",
            route_model="gpt-5.6-luna",
            configured=True,
            routeable=True,
            healthy=True,
            loaded=True,
            state="ready",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            failure_domain="openai-codex-service",
        ).to_dict()
        runtime = SimpleNamespace(
            route_adapters={},
            route_authorization_groups={},
            catalog_records=(runtime_record,),
            close=lambda: None,
        )
        config = load_config(cfg_path)
        store = StateStore(state_path)
        srv = create_server("127.0.0.1", 0, config, store, codex_runtime=runtime, codex_adapters={})
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}/admin/catalog/refresh",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request) as response:
                body = json.loads(response.read().decode())
            catalog = store.load_catalog()
            ids = [record["id"] for record in catalog]
            self.assertEqual(ids.count("openai-codex/gpt-5.6-luna"), 1)
            self.assertIn("fake/tiny-model", ids)
            self.assertEqual(body["count"], len(catalog))
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_models_hide_canonical_codex_pool_routes_but_keep_exposed_aliases(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "model_aliases": {
                "citadel/luna": {"target": "openai-codex/gpt-5.6-luna"},
                "citadel/sol": {"target": "openai-codex/gpt-5.6-sol"},
            },
            "endpoints": [],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            store.save_catalog([
                ModelRecord(
                    id="openai-codex/gpt-5.6-luna",
                    provider="openai-codex",
                    endpoint="",
                    route_model="gpt-5.6-luna",
                    configured=True,
                    routeable=True,
                    healthy=True,
                    loaded=True,
                    state="ready",
                    benchmark_eligible=False,
                    expose_to_openclaw=False,
                ),
                ModelRecord(
                    id="openai-codex/gpt-5.6-sol",
                    provider="openai-codex",
                    endpoint="",
                    route_model="gpt-5.6-sol",
                    configured=True,
                    routeable=True,
                    healthy=True,
                    loaded=True,
                    state="ready",
                    benchmark_eligible=False,
                    expose_to_openclaw=False,
                ),
                ModelRecord(
                    id="fake/other-model",
                    provider="fake",
                    endpoint="",
                    route_model="other-model",
                    configured=True,
                    routeable=True,
                    healthy=True,
                    loaded=True,
                    state="ready",
                    benchmark_eligible=False,
                    expose_to_openclaw=True,
                ),
            ])
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/v1/models") as response:
                models = json.loads(response.read().decode())["data"]
            ids = {model["id"] for model in models}
            self.assertEqual(ids, {"fake/other-model", "citadel/luna", "citadel/sol"})
            self.assertNotIn("openai-codex/gpt-5.6-luna", ids)
            self.assertNotIn("openai-codex/gpt-5.6-sol", ids)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_create_server_clears_active_leases_on_startup(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        seed=StateStore(state_path)
        try:
            seed.save_catalog([ModelRecord(
                id="fake/tiny-model",
                provider="fake",
                endpoint=self.base,
                route_model="tiny-model",
                configured=True,
                routeable=True,
                healthy=True,
                loaded=True,
                state="ready",
                benchmark_eligible=False,
                expose_to_openclaw=True,
            )])
            started=seed.try_begin_request(
                "fake/tiny-model",
                max_concurrent_requests=1,
                request={"trace_id":"active-on-boot", "caller":"Ada"},
            )
            self.assertTrue(started["ok"])
        finally:
            seed.close()

        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"static_models":["tiny-model"]}],
            "policies":{"default":{"expose_to_openclaw":True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            self.assertEqual(store.usage_summary()["active_count"], 0)
            self.assertEqual(store.get_model("fake/tiny-model")["active_requests"], 0)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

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
            "aliases": {
                "citadel/legacy": {"target": "fake/legacy-model", "description": "legacy alias lane"},
                "citadel/code": {"target": "fake/old-target", "description": "old code lane"},
            },
            "model_aliases": {"citadel/code": {"target": "fake/tiny-model", "description": "code lane"}},
            "trace_enabled": True,
            "trace_retention_limit": 123,
            "canary_interval_seconds": 0,
            "canaries": [{"id": "frontier", "model": "citadel/code", "expect_contains": "ok:"}],
        }))
        cfg=load_config(cfg_path)
        self.assertEqual(cfg.model_aliases["citadel/code"].target, "fake/tiny-model")
        self.assertEqual(cfg.model_aliases["citadel/code"].description, "code lane")
        self.assertEqual(cfg.model_aliases["citadel/legacy"].target, "fake/legacy-model")
        self.assertEqual(cfg.model_aliases["citadel/legacy"].description, "legacy alias lane")
        self.assertEqual(cfg.trace_retention_limit, 123)
        self.assertEqual(cfg.canaries[0].id, "frontier")
        self.assertEqual(cfg.canaries[0].model, "citadel/code")

    def test_ada_openclaw_key_script_skips_present_but_missing_primary_config(self):
        py_script = Path(__file__).resolve().parents[1] / "scripts" / "ada_openclaw_key_json.py"
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            primary = home / ".openclaw" / "openclaw.json"
            primary.parent.mkdir(parents=True)
            primary.write_text(json.dumps({"models": {"providers": {"other": {"apiKey": "wrong"}}}}))
            staging = home / "hermes-migrate-staging" / "openclaw.json"
            staging.parent.mkdir(parents=True)
            staging.write_text(json.dumps({"models": {"providers": {"wanted": {"apiKey": {"value": "secret-value"}}}}}))
            env = dict(os.environ, HOME=str(home))
            proc = subprocess.run([sys.executable, str(py_script), "wanted", "WANTED_KEY"], text=True, capture_output=True, env=env, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"values": {"WANTED_KEY": "secret-value"}})

    def test_warm_model_omits_temperature_for_compat_sensitive_providers(self):
        from lmo.residency import warm_model

        FakeOpenAIHandler.last_body = {}
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAIHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            result = warm_model(f"http://127.0.0.1:{srv.server_port}/v1", "tiny-model", "Return OK", timeout=2)
            self.assertTrue(result["ok"], result)
            self.assertNotIn("temperature", FakeOpenAIHandler.last_body)
        finally:
            srv.shutdown(); srv.server_close()

    def test_forced_endpoint_params_override_client_temperature(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{
                "name":"fake",
                "base_url":self.base,
                "enabled":True,
                "forced_params":{"temperature":0},
            }],
            "policies":{"default":{"expose_to_openclaw":True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(
                root+"/v1/chat/completions",
                data=json.dumps({"model":"fake/tiny-model","temperature":0.7,"messages":[{"role":"user","content":"hi"}]}).encode(),
                headers={"Content-Type":"application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
            self.assertEqual(FakeOpenAIHandler.last_body["temperature"], 0)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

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
            deadline = time.time() + 2
            traces=store.recent_traces()
            while not traces and time.time() < deadline:
                time.sleep(0.02)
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

    def test_who_reports_active_openclaw_attribution_and_trace_fields(self):
        FakeOpenAIHandler.sleep_seconds = 0.25
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True}],
            "policies":{"default":{"expose_to_openclaw":True,"max_concurrent_requests":2}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            headers={
                "Content-Type":"application/json",
                "X-OpenClaw-Agent":"Ada",
                "X-OpenClaw-Source":"telegram",
                "X-OpenClaw-Session":"session-123",
                "X-OpenClaw-Profile":"main",
                "X-Request-Id":"req-abc",
            }
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"fake/tiny-model","messages":[{"role":"user","content":"hi"}]}).encode(), headers=headers, method="POST")
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                in_flight = pool.submit(lambda: urllib.request.urlopen(req, timeout=5).read())
                who = {}
                deadline = time.time() + 2
                while time.time() < deadline:
                    with urllib.request.urlopen(root+"/admin/who") as r:
                        who=json.loads(r.read().decode())
                    if who.get("active_count"):
                        break
                    time.sleep(0.02)
                self.assertEqual(who["active_count"], 1)
                self.assertEqual(who["active_by_caller"], {"Ada/telegram/main": 1})
                active=who["active"][0]
                self.assertEqual(active["agent"], "Ada")
                self.assertEqual(active["source"], "telegram")
                self.assertEqual(active["session"], "session-123")
                self.assertEqual(active["profile"], "main")
                self.assertEqual(active["client_request_id"], "req-abc")
                in_flight.result(timeout=5)

            traces=store.recent_traces()
            deadline = time.time() + 2
            while not traces and time.time() < deadline:
                time.sleep(0.02)
                traces=store.recent_traces()
            self.assertEqual(traces[0]["caller"], "Ada/telegram/main")
            self.assertEqual(traces[0]["agent"], "Ada")
            self.assertEqual(traces[0]["source"], "telegram")
            self.assertEqual(traces[0]["session"], "session-123")
            self.assertEqual(traces[0]["profile"], "main")
            self.assertEqual(traces[0]["client_request_id"], "req-abc")
            self.assertEqual(store.usage_summary()["active_count"], 0)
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
            deadline=time.time() + 2
            while updated and updated.get("active_requests") and time.time() < deadline:
                time.sleep(0.02)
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
            deadline = time.time() + 2
            traces=store.recent_traces()
            while not traces and time.time() < deadline:
                time.sleep(0.02)
                traces=store.recent_traces()
            trace=traces[0]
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
                "compat":{"requiresStringContent":True,"strictMessageKeys":True,"supportsDeveloperRole":False,"supportsTemperature":False}
            }],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            payload={"model":"pioneer/tiny-model","messages":[{"role":"developer","content":[{"type":"text","text":"dev"}],"extra":"drop"},{"role":"user","content":"hi","tool_calls":[]}],"temperature":0}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertEqual(FakeOpenAIHandler.last_headers.get("Authorization"), "Bearer test-token")
            self.assertEqual(FakeOpenAIHandler.last_body.get("store"), False)
            self.assertNotIn("temperature", FakeOpenAIHandler.last_body)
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

    def test_proxy_openai_responses_adapter_passes_reasoning_effort(self):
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
            payload={"model":"responses/response-model","messages":[{"role":"user","content":"hi"}],"reasoning_effort":"xhigh"}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
            self.assertEqual(FakeOpenAIHandler.last_body["reasoning"], {"effort":"xhigh", "summary":"auto"})
            self.assertEqual(FakeOpenAIHandler.last_body["include"], ["reasoning.encrypted_content"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_applies_default_max_tokens_and_exposes_recommendations(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"responses","base_url":self.base,"kind":"openai-responses","enabled":True,"static_only":True,"static_models":["gpt-5.5"],"auth_header":True}],
            "policies":{"default":{"expose_to_openclaw":True},"responses/gpt-5.5":{"expose_to_openclaw":True,"context_window":1000000,"max_output_tokens":70000}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            with urllib.request.urlopen(root+"/v1/models") as r:
                models=json.loads(r.read().decode())
            model=next(m for m in models["data"] if m["id"] == "responses/gpt-5.5")
            self.assertEqual(model["recommended_max_tokens"], 4096)
            payload={"model":"responses/gpt-5.5","messages":[{"role":"user","content":"hi"}],"reasoning_effort":"high"}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
                warning=r.headers.get("X-Citadel-Token-Warning")
            self.assertEqual(FakeOpenAIHandler.last_body["max_output_tokens"], 4096)
            self.assertIn("applied_default_max_tokens=4096", warning)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_warns_on_low_reasoning_headroom_without_overriding(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"responses","base_url":self.base,"kind":"openai-responses","enabled":True,"static_only":True,"static_models":["gpt-5.5"],"auth_header":True}],
            "policies":{"default":{"expose_to_openclaw":True},"responses/gpt-5.5":{"expose_to_openclaw":True,"context_window":1000000,"max_output_tokens":70000}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            payload={"model":"responses/gpt-5.5","messages":[{"role":"user","content":"hi"}],"reasoning_effort":"xhigh","max_tokens":1024}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
                warning=r.headers.get("X-Citadel-Token-Warning")
            self.assertEqual(FakeOpenAIHandler.last_body["max_output_tokens"], 1024)
            self.assertIn("low_reasoning_headroom", warning)
            self.assertIn("recommended_min=16384", warning)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_anthropic_messages_adapter_passes_adaptive_thinking_effort(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"anthropic","base_url":self.base,"kind":"anthropic-messages","enabled":True,"static_only":True,"static_models":["claude-opus-4-8"],"auth_header":True,"headers":{"anthropic-version":"2023-06-01"},"compat":{"supportsTemperature":False}}],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            payload={"model":"anthropic/claude-opus-4-8","messages":[{"role":"user","content":"hi"}],"reasoning":{"enabled":True,"effort":"high"},"temperature":0.7}
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
            self.assertEqual(FakeOpenAIHandler.last_body["thinking"], {"type":"adaptive"})
            self.assertEqual(FakeOpenAIHandler.last_body["output_config"], {"effort":"high"})
            self.assertNotIn("temperature", FakeOpenAIHandler.last_body)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_openai_responses_adapter_translates_tool_messages_and_tools(self):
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
            payload={
                "model":"responses/response-model",
                "messages":[
                    {"role":"user","content":"what is the weather in Lagos?"},
                    {"role":"assistant","content":"","tool_calls":[
                        {"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\": \"Lagos\"}"}},
                    ]},
                    {"role":"tool","tool_call_id":"call_1","content":"31C sunny"},
                ],
                "tools":[
                    {"type":"function","function":{"name":"get_weather","description":"Get weather","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}},
                ],
                "tool_choice":"auto",
            }
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok-response:response-model")
            upstream = FakeOpenAIHandler.last_body
            self.assertEqual(upstream["model"], "response-model")
            input_items = upstream["input"]
            types = [i.get("type") for i in input_items]
            self.assertEqual(types, ["message", "function_call", "function_call_output"], types)
            fc = next(i for i in input_items if i["type"] == "function_call")
            self.assertEqual(fc["name"], "get_weather")
            self.assertEqual(fc["call_id"], "call_1")
            self.assertIn("Lagos", fc["arguments"])
            fco = next(i for i in input_items if i["type"] == "function_call_output")
            self.assertEqual(fco["call_id"], "call_1")
            self.assertEqual(fco["output"], "31C sunny")
            self.assertEqual(upstream["tools"], [
                {"type":"function","name":"get_weather","description":"Get weather","parameters":{"type":"object","properties":{"city":{"type":"string"}}}},
            ])
            self.assertEqual(upstream.get("tool_choice"), "auto")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_openai_responses_adapter_translates_forced_function_tool_choice(self):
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
            payload={
                "model":"responses/response-model",
                "messages":[{"role":"user","content":"what is the weather in Lagos?"}],
                "tools":[
                    {"type":"function","function":{"name":"get_weather","description":"Get weather","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}},
                ],
                "tool_choice":{"type":"function","function":{"name":"get_weather"}},
            }
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
            upstream = FakeOpenAIHandler.last_body
            self.assertEqual(upstream.get("tool_choice"), {"type":"function","name":"get_weather"})
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_openai_responses_adapter_drops_orphan_tool_message(self):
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
            payload={
                "model":"responses/response-model",
                "messages":[
                    {"role":"user","content":"hi"},
                    {"role":"tool","content":"x"},
                ],
            }
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok-response:response-model")
            upstream = FakeOpenAIHandler.last_body
            types = [i.get("type") for i in upstream["input"]]
            self.assertNotIn("function_call_output", types)
            self.assertNotIn("tool", types)
        finally:
            srv.shutdown(); srv.server_close(); store.close()


    def test_proxy_openai_responses_adapter_assistant_text_uses_output_text(self):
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
            payload={
                "model":"responses/response-model",
                "messages":[
                    {"role":"user","content":"say hi and call a function"},
                    # assistant has BOTH text and tool_calls
                    {"role":"assistant","content":"Hi! Calling get_weather.","tool_calls":[
                        {"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\": \"Lagos\"}"}},
                    ]},
                    {"role":"tool","tool_call_id":"call_1","content":"31C sunny"},
                ],
            }
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
            upstream = FakeOpenAIHandler.last_body
            input_items = upstream["input"]
            types = [i.get("type") for i in input_items]
            # First message is user→input_text, then function_call, then function_call_output
            self.assertEqual(types, ["message", "function_call", "function_call_output"], types)
            # The user message must use input_text content type
            user_msg = next(i for i in input_items if i.get("type") == "message")
            self.assertEqual(user_msg["role"], "user")
            self.assertEqual(user_msg["content"][0]["type"], "input_text")
            fc = next(i for i in input_items if i["type"] == "function_call")
            self.assertEqual(fc["name"], "get_weather")
            fco = next(i for i in input_items if i["type"] == "function_call_output")
            self.assertEqual(fco["call_id"], "call_1")
            self.assertEqual(fco["output"], "31C sunny")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_proxy_openai_responses_adapter_pure_assistant_text_uses_output_text(self):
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
            payload={
                "model":"responses/response-model",
                "messages":[
                    {"role":"user","content":"hi"},
                    # pure assistant text (no tool_calls) - historically translated to input_text, must be output_text now
                    {"role":"assistant","content":"hello back"},
                    {"role":"user","content":"and goodbye"},
                ],
            }
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                json.loads(r.read().decode())
            upstream = FakeOpenAIHandler.last_body
            msgs = [i for i in upstream["input"] if i.get("type") == "message"]
            self.assertEqual(len(msgs), 3, msgs)
            self.assertEqual(msgs[1]["role"], "assistant")
            self.assertEqual(msgs[1]["content"][0]["type"], "output_text", msgs[1])
            self.assertEqual(msgs[1]["content"][0]["text"], "hello back")
        finally:
            srv.shutdown(); srv.server_close(); store.close()



    # --- Fable 5 Phase 1 tests (R2 / R5 / O1 / L2) ---

    def test_compat_dataclass_reads_camel_case(self):
        from lmo.config import Compat
        c = Compat.from_dict({"supportsTemperature": False, "requiresStringContent": True})
        self.assertFalse(c.supports_temperature)
        self.assertTrue(c.requires_string_content)
        self.assertTrue(c.supports_developer_role)
        self.assertFalse(c.strict_message_keys)

    def test_compat_dataclass_reads_snake_case(self):
        from lmo.config import Compat
        c = Compat.from_dict({"supports_temperature": False, "strict_message_keys": True})
        self.assertFalse(c.supports_temperature)
        self.assertTrue(c.strict_message_keys)

    def test_compat_dataclass_camel_case_takes_precedence(self):
        from lmo.config import Compat
        # Both keys present: camelCase wins.
        c = Compat.from_dict({"supportsTemperature": False, "supports_temperature": True})
        self.assertFalse(c.supports_temperature)

    def test_compat_dataclass_defaults_to_true(self):
        from lmo.config import Compat
        c = Compat.from_dict({})
        self.assertTrue(c.supports_temperature)
        self.assertTrue(c.supports_developer_role)
        self.assertFalse(c.requires_string_content)
        self.assertFalse(c.strict_message_keys)

    def test_compat_dataclass_none_safe(self):
        from lmo.config import Compat
        c = Compat.from_dict(None)
        self.assertTrue(c.supports_temperature)

    def test_state_store_prune_traces(self):
        # Insert N+5 traces with increasing ts; prune to N; assert N+5 is
        # reduced to N.
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "policies": {"default": {}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            base_ts = time.time()
            for i in range(15):
                store.save_trace({
                    "trace_id": f"t{i:02d}",
                    "ts": base_ts + i,
                    "caller": "test",
                    "path": "/v1/chat/completions",
                    "model_requested": "fake/test",
                    "model_resolved": "fake/test",
                    "upstream_model": "test",
                    "status": 200,
                    "ok": True,
                    "latency_ms": 1,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                })
            deleted = store.prune_traces(10)
            self.assertEqual(deleted, 5)
            remaining = store.recent_traces(100)
            self.assertEqual(len(remaining), 10)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_state_store_prune_traces_disabled(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "policies": {"default": {}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            self.assertEqual(store.prune_traces(0), 0)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_state_store_get_trace_by_id(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "policies": {"default": {}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            base_ts = time.time()
            for i in range(3):
                store.save_trace({
                    "trace_id": f"t{i:02d}",
                    "ts": base_ts + i,
                    "model_requested": "fake/test",
                    "ok": True,
                    "status": 200,
                    "latency_ms": 1,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                })
            t = store.get_trace("t01")
            self.assertIsNotNone(t)
            self.assertEqual(t["trace_id"], "t01")
            self.assertIsNone(store.get_trace("nonexistent"))
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_state_store_related_traces(self):
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "policies": {"default": {}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            base_ts = time.time()
            for i, model in enumerate(["a/x", "a/x", "b/y", "a/x", "a/x"]):
                store.save_trace({
                    "trace_id": f"t{i:02d}",
                    "ts": base_ts + i * 5,
                    "model_requested": model,
                    "ok": True,
                    "status": 200,
                    "latency_ms": 1,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                })
            related = store.related_traces("a/x", around_ts=base_ts + 5, window_seconds=15, limit=10)
            # Traces with model="a/x" within [base-10, base+20]:
            #   t00 (a/x, base+0), t01 (a/x, base+5), t03 (a/x, base+15),
            #   t04 (a/x, base+20). t02 is "b/y" and is filtered out.
            model_ids = [r["model_requested"] for r in related]
            self.assertEqual(model_ids, ["a/x", "a/x", "a/x", "a/x"])
            trace_ids = [r["trace_id"] for r in related]
            self.assertEqual(trace_ids, ["t04", "t03", "t01", "t00"])  # DESC by ts
            # Sanity: b/y is filtered out.
            self.assertNotIn("t02", trace_ids)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_static_only_with_failing_api_key_command_is_cold(self):
        # Fable 5 R5: a static_only endpoint with a broken api_key_command
        # should be marked `cold` with `auth_unresolved:...` so the
        # operator sees the failure immediately.
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{
                "name": "broken",
                "base_url": "http://127.0.0.1:1",
                "kind": "openai-responses",
                "enabled": True,
                "static_only": True,
                "static_models": ["m"],
                "api_key_command": "false",  # exits 1, returns empty
                "auth_header": True,
            }],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            records = store.load_catalog()
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["state"], "cold")
            self.assertIsNotNone(rec.get("error"))
            self.assertIn("auth_unresolved", rec["error"])
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_static_only_with_only_auth_header_is_ready(self):
        # Backward-compat: a static_only endpoint with `auth_header: True`
        # and no api_key_* is the legacy "trust the operator" config. The
        # eager probe (R5) should NOT second-guess this.
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{
                "name": "legacy",
                "base_url": "http://127.0.0.1:1",
                "kind": "openai-responses",
                "enabled": True,
                "static_only": True,
                "static_models": ["m"],
                "auth_header": True,
            }],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            records = store.load_catalog()
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["state"], "ready")
            self.assertIsNone(rec.get("error"))
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_extract_responses_result_returns_text_and_tool_calls(self):
        # Build a fake Responses API payload with a message + a function_call.
        payload = {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "calling now"}],
                },
                {
                    "type": "function_call",
                    "name": "get_weather",
                    "call_id": "call_abc",
                    "arguments": "{\"city\": \"Lagos\"}",
                },
            ]
        }
        from lmo.server import _extract_responses_result
        text, tool_calls = _extract_responses_result(payload)
        self.assertEqual(text, "calling now")
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0]["id"], "call_abc")
        self.assertEqual(tool_calls[0]["function"]["name"], "get_weather")
        self.assertIn("Lagos", tool_calls[0]["function"]["arguments"])

    def test_extract_responses_result_text_only_payload(self):
        payload = {"output_text": "hello"}
        from lmo.server import _extract_responses_result
        text, tool_calls = _extract_responses_result(payload)
        self.assertEqual(text, "hello")
        self.assertEqual(tool_calls, [])

    def test_extract_responses_result_tool_call_only_payload(self):
        payload = {
            "output": [
                {
                    "type": "function_call",
                    "name": "terminal",
                    "call_id": "call_xyz",
                    "arguments": "{\"command\":\"ls\"}",
                }
            ]
        }
        from lmo.server import _extract_responses_result
        text, tool_calls = _extract_responses_result(payload)
        self.assertEqual(text, "")
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0]["function"]["name"], "terminal")

    def test_proxy_google_adapter_returns_chat_shape(self):
        cfg_path=Path(self.tmp.name)/"config.json"
        state_path=Path(self.tmp.name)/"state.sqlite"
        secret_script=Path(self.tmp.name)/"secret.py"
        secret_script.write_text("import json; print(json.dumps({'values': {'GOOGLE_API_KEY': 'test-token'}}))")
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "endpoints":[{"name":"google","base_url":self.base.replace('/v1','/v1beta'),"kind":"google-generative-ai","enabled":True,"static_only":True,"static_models":["gemini-3.7-flash"],"api_key_command": f"{sys.executable} {secret_script}","api_key_json_key":"GOOGLE_API_KEY","auth_header_name":""}],
            "policies":{"default":{"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root=f"http://127.0.0.1:{srv.server_port}"
            req=urllib.request.Request(root+"/v1/chat/completions", data=json.dumps({"model":"google/gemini-3.7-flash","messages":[{"role":"user","content":"hi"}],"reasoning":{"effort":"high","summary":"auto"}}).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok-google")
            self.assertIn("contents", FakeOpenAIHandler.last_body)
            self.assertEqual(FakeOpenAIHandler.last_body["generationConfig"]["thinkingConfig"], {"thinkingLevel": "HIGH", "includeThoughts": True})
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

    def test_proxy_cold_load_uses_policy_ram_gate_override(self):
        gate = Path(self.tmp.name) / "model.loaded"
        FakeOpenAIHandler.gate_path = str(gate)
        load_command = [sys.executable, "-c", f"from pathlib import Path; Path({str(gate)!r}).write_text('ready')"]
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 999999},
            "endpoints": [{"name": "fake", "base_url": self.base, "enabled": True, "static_models": ["tiny-model", "medium-model"]}],
            "policies": {
                "default": {"expose_to_openclaw": True, "load_command": load_command, "health_timeout_seconds": 5},
                "fake/tiny-model": {"expose_to_openclaw": True, "load_command": load_command, "health_timeout_seconds": 5, "min_free_ram_gb": 0.5},
            },
        }))
        srv, store = self._server_from_config(cfg_path)
        memory = {"ok": True, "free_gb": 1.0, "swap_used_gb": 0.0, "compressor_gb": 0.0}
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            default_req = urllib.request.Request(root + "/v1/chat/completions", data=json.dumps({"model": "fake/medium-model", "messages": [{"role": "user", "content": "hi"}]}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with mock.patch("lmo.server.macos_memory_status", return_value=memory):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(default_req)
                self.assertEqual(ctx.exception.code, 503)
                blocked = json.loads(ctx.exception.read().decode())
                self.assertEqual(blocked["error"]["type"], "ram_gate_blocked")
                self.assertEqual(blocked["error"]["detail"]["gate"]["min_free_gb"], 999999)
                self.assertFalse(gate.exists())

                override_req = urllib.request.Request(root + "/v1/chat/completions", data=json.dumps({"model": "fake/tiny-model", "messages": [{"role": "user", "content": "hi"}]}).encode(), headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(override_req) as r:
                    out = json.loads(r.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertTrue(gate.exists())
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

    def test_admin_model_load_uses_policy_ram_gate_override(self):
        gate = Path(self.tmp.name) / "model.loaded"
        FakeOpenAIHandler.gate_path = str(gate)
        load_command = [sys.executable, "-c", f"from pathlib import Path; Path({str(gate)!r}).write_text('ready')"]
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 999999},
            "endpoints": [{"name": "fake", "base_url": self.base, "enabled": True, "static_models": ["tiny-model", "medium-model"]}],
            "policies": {
                "default": {"expose_to_openclaw": True, "load_command": load_command, "health_timeout_seconds": 5},
                "fake/tiny-model": {"expose_to_openclaw": True, "load_command": load_command, "health_timeout_seconds": 5, "min_free_ram_gb": 0.5},
            },
        }))
        srv, store = self._server_from_config(cfg_path)
        memory = {"ok": True, "free_gb": 1.0, "swap_used_gb": 0.0, "compressor_gb": 0.0}
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            default_load = urllib.request.Request(root + "/admin/models/fake/medium-model/load", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
            with mock.patch("lmo.server.macos_memory_status", return_value=memory):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(default_load)
                self.assertEqual(ctx.exception.code, 503)
                blocked = json.loads(ctx.exception.read().decode())
                self.assertEqual(blocked["result"]["stage"], "ram_gate")
                self.assertEqual(blocked["result"]["gate"]["gate"]["min_free_gb"], 999999)
                self.assertFalse(gate.exists())

                override_load = urllib.request.Request(root + "/admin/models/fake/tiny-model/load", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(override_load) as r:
                    out = json.loads(r.read().decode())
            self.assertTrue(out["result"]["ok"])
            self.assertEqual(out["result"]["stage"], "ready")
            self.assertTrue(gate.exists())
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_non_ollama_endpoint_scope_reaper_unloads_once_and_marks_scope_cold(self):
        gate = Path(self.tmp.name) / "local-service.loaded"
        gate.write_text("ready")
        unload_count = Path(self.tmp.name) / "unload-count.txt"
        unload_script = Path(self.tmp.name) / "unload_service.py"
        unload_script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "gate = Path(sys.argv[1])\n"
            "count = Path(sys.argv[2])\n"
            "count.write_text(str(int(count.read_text() or '0') + 1) if count.exists() else '1')\n"
            "if not gate.exists():\n"
            "    raise SystemExit(7)\n"
            "gate.unlink()\n"
        )
        FakeOpenAIHandler.gate_path = str(gate)
        cfg_path=Path(self.tmp.name)/"local-config.json"
        state_path=Path(self.tmp.name)/"local-state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "idle_reaper_interval_seconds": 0,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"static_models":["tiny-model", "medium-model"]}],
            "policies":{"fake":{"idle_ttl_seconds":0,"unload_scope":"endpoint","unload_command":[sys.executable, str(unload_script), str(gate), str(unload_count)],"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            before = {r["id"]: r["state"] for r in store.load_catalog()}
            self.assertEqual(before, {"fake/tiny-model": "ready", "fake/medium-model": "ready"})
            for model_id in before:
                store.update_model_payload(model_id, unload_failure_count=3, unload_retry_at=0.0)
            results = srv.run_idle_reaper_once()
            self.assertEqual(len(results), 1)
            self.assertEqual(unload_count.read_text(), "1")
            self.assertFalse(gate.exists())
            after = {r["id"]: (r["state"], r["loaded"], r["healthy"], r.get("last_unload_reason")) for r in store.load_catalog()}
            self.assertEqual(after, {
                "fake/tiny-model": ("cold", False, False, "idle_ttl_expired"),
                "fake/medium-model": ("cold", False, False, "idle_ttl_expired"),
            })
            for record in store.load_catalog():
                self.assertEqual(record["unload_failure_count"], 0)
                self.assertEqual(record["unload_retry_at"], 0.0)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_endpoint_scope_reaper_skips_when_scoped_peer_is_active(self):
        gate = Path(self.tmp.name) / "local-service.loaded"
        gate.write_text("ready")
        unload_count = Path(self.tmp.name) / "unload-count.txt"
        unload_script = Path(self.tmp.name) / "unload_service.py"
        unload_script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "gate = Path(sys.argv[1])\n"
            "count = Path(sys.argv[2])\n"
            "count.write_text(str(int(count.read_text() or '0') + 1) if count.exists() else '1')\n"
            "gate.unlink()\n"
        )
        FakeOpenAIHandler.gate_path = str(gate)
        cfg_path=Path(self.tmp.name)/"local-active-config.json"
        state_path=Path(self.tmp.name)/"local-active-state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "idle_reaper_interval_seconds": 0,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"static_models":["tiny-model", "medium-model"]}],
            "policies":{"fake":{"idle_ttl_seconds":0,"unload_scope":"endpoint","unload_command":[sys.executable, str(unload_script), str(gate), str(unload_count)],"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            store.try_begin_request("fake/medium-model", 1)
            results = srv.run_idle_reaper_once()
            self.assertEqual(results, [])
            self.assertFalse(unload_count.exists())
            states = {r["id"]: (r["state"], r["loaded"], r["active_requests"]) for r in store.load_catalog()}
            self.assertEqual(states["fake/tiny-model"], ("ready", True, 0))
            self.assertEqual(states["fake/medium-model"], ("busy", True, 1))
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_enterprise_local_launchagent_policies_are_reaper_eligible(self):
        cfg = load_config(Path(__file__).resolve().parents[1] / "config" / "enterprise.example.json")
        expected = {
            "dflash2-qwen38/Qwen3.8-27B-4bit": ("ai.enterprise.dflash2-qwen38", "18085"),
            "kokoro-local": ("com.kokoro-voice-server", "8000"),
            "llama-qwen38/qwen38-27b-ad-iq2s": ("ai.enterprise.llama-qwen38-iq2s", "18090"),
            "llama-qwen38/qwen38-27b-ad-iq3s": ("ai.enterprise.llama-qwen38-iq3s", "18090"),
            "mlx-lfm25": ("com.enterprise.mlxlm.lfm25-2.6b", "18089"),
            "mlxvlm-lfm25-dspark": ("com.enterprise.mlxvlm.lfm25-dspark", "18096"),
            "mlxvlm-lfm25vl": ("com.enterprise.mlxvlm.lfm25vl-3b", "18095"),
            "mlxvlm-minicpmv46": ("com.enterprise.mlxvlm.minicpmv46", "18084"),
            "mtplx-qwen38/qwen3.8-27b-mtp-fast": ("ai.enterprise.mtplx-qwen38-fast", "18086"),
            "omlx": ("net.enterprise.omlx", "18000"),
            "rapid-mlx": ("com.enterprise.rapidmlx.qwen35-2b", "18083"),
            "rapid-mlx-ornith15-35b": ("com.enterprise.rapidmlx.ornith15.35b", "8025"),
            "rapid-mlx-ornith15-9b": ("com.enterprise.rapidmlx.ornith15.9b", "8024"),
            "rapid-mlx-ornith15-9b-abliterated": ("com.enterprise.rapidmlx.ornith15.9b-abliterated", "8026"),
            "rapid-mlx-qwen36": ("com.enterprise.rapidmlx.qwen36-35b", "18082"),
            "vmlx": ("net.enterprise.vmlx-qwen", "18080"),
        }
        endpoints = {endpoint.name: endpoint for endpoint in cfg.endpoints}
        self.assertNotIn("ds4", endpoints)
        self.assertNotIn("rapid-mlx-ornith", endpoints)
        for name, (label, port) in expected.items():
            with self.subTest(name=name):
                policy = cfg.policies[name]
                provider = name.split("/", 1)[0]
                self.assertIn(provider, endpoints)
                # dflash2 was parked as on-demand by 891f65f (2026-09-20): keep_resident
                # is now False for every lane; no local model is kept resident.
                self.assertFalse(policy.keep_resident)
                self.assertGreater(policy.idle_ttl_seconds, 0)
                self.assertEqual(policy.unload_scope, "endpoint")
                self.assertTrue(policy.load_command)
                self.assertTrue(policy.unload_command)
                self.assertIn("--label", policy.unload_command)
                self.assertEqual(policy.unload_command[policy.unload_command.index("--label") + 1], label)
                self.assertIn("--port", policy.unload_command)
                self.assertEqual(policy.unload_command[policy.unload_command.index("--port") + 1], port)

    def test_endpoint_scope_reaper_restores_scope_state_after_unload_failure(self):
        fail_script = Path(self.tmp.name) / "fail_unload.py"
        fail_script.write_text("import sys; raise SystemExit(3)\n")
        cfg_path=Path(self.tmp.name)/"local-fail-config.json"
        state_path=Path(self.tmp.name)/"local-fail-state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate":{"min_free_gb":0},
            "idle_reaper_interval_seconds": 0,
            "endpoints":[{"name":"fake","base_url":self.base,"enabled":True,"static_models":["tiny-model", "medium-model"]}],
            "policies":{"fake":{"idle_ttl_seconds":0,"unload_scope":"endpoint","unload_command":[sys.executable, str(fail_script)],"expose_to_openclaw":True}}
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            results = srv.run_idle_reaper_once()
            self.assertEqual(len(results), 1)
            self.assertFalse(results[0]["result"]["ok"])
            states = {
                r["id"]: (
                    r["state"],
                    r["loaded"],
                    r["healthy"],
                    r.get("unload_failure_count"),
                    r.get("unload_retry_at"),
                )
                for r in store.load_catalog()
            }
            self.assertEqual(states["fake/tiny-model"][:4], ("failed", True, True, 1))
            self.assertEqual(states["fake/medium-model"][:4], ("failed", True, True, 1))
            retry_at = states["fake/tiny-model"][4]
            self.assertIsInstance(retry_at, float)
            self.assertGreaterEqual(retry_at, time.time() + 50)
            self.assertEqual(states["fake/medium-model"][4], retry_at)
            store.update_model_payload("fake/tiny-model", unload_retry_at=0.0)
            self.assertEqual(srv.run_idle_reaper_once(), [])

            for model_id in states:
                store.update_model_payload(model_id, unload_retry_at=0.0)
            second = srv.run_idle_reaper_once()
            self.assertEqual(len(second), 1)
            after_second = {r["id"]: r for r in store.load_catalog()}
            self.assertEqual(after_second["fake/tiny-model"]["unload_failure_count"], 2)
            self.assertGreaterEqual(after_second["fake/tiny-model"]["unload_retry_at"], time.time() + 110)

            for model_id in states:
                store.update_model_payload(model_id, unload_failure_count=100, unload_retry_at=0.0)
            capped = srv.run_idle_reaper_once()
            self.assertEqual(len(capped), 1)
            failure_events = [event for event in store.recent_events(10) if event["kind"] == "unload_failed"]
            self.assertEqual(failure_events[0]["payload"]["retry_delay_seconds"], 3600.0)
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
            updated = store.get_model("ollama/tiny-ollama")
            while time.time() < deadline:
                updated = store.get_model("ollama/tiny-ollama")
                if "tiny-ollama" not in FakeOllamaHandler.resident_models and updated and updated["state"] == "cold":
                    break
                time.sleep(0.05)
            self.assertNotIn("tiny-ollama", FakeOllamaHandler.resident_models)
            self.assertEqual(updated["state"], "cold")
            self.assertEqual(updated["last_unload_reason"], "idle_ttl_expired")
        finally:
            srv.shutdown(); srv.server_close(); store.close(); ollama.shutdown(); ollama.server_close()

    def test_proxy_cold_remote_without_load_command_bypasses_ram_gate(self):
        cfg_path = Path(self.tmp.name) / "remote-config.json"
        state_path = Path(self.tmp.name) / "remote-state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 999999},
            "endpoints": [{
                "name": "fake",
                "base_url": self.base,
                "enabled": True,
                "static_models": ["tiny-model"],
            }],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            store.update_model_payload(
                "fake/tiny-model",
                healthy=False,
                loaded=False,
                state="cold",
                error="stale_catalog_record",
            )
            request_finished = threading.Event()
            original_end_request = store.end_request

            def observe_end_request(*args, **kwargs):
                result = original_end_request(*args, **kwargs)
                request_finished.set()
                return result

            # The handler writes the HTTP body before its finally block updates
            # the model snapshot. Wait for that actual completion hook rather
            # than racing the handler with an immediate database read.
            store.end_request = observe_end_request
            root = f"http://127.0.0.1:{srv.server_port}"
            req = urllib.request.Request(
                root + "/v1/chat/completions",
                data=json.dumps({
                    "model": "fake/tiny-model",
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as response:
                out = json.loads(response.read().decode())
            self.assertEqual(out["choices"][0]["message"]["content"], "ok:tiny-model")
            self.assertTrue(request_finished.wait(timeout=2), "handler did not finish request cleanup")
            updated = store.get_model("fake/tiny-model")
            self.assertTrue(updated["healthy"])
            self.assertTrue(updated["loaded"])
            self.assertEqual(updated["state"], "idle")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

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
            {"id":"zai/glm-5.2", "provider":"zai", "route_model":"glm-5.2"},
            {"id":"citadel/opus48", "provider":"citadel-alias", "route_model":"citadel/opus48"},
            {"id":"azure-openai-responses/gpt-5.3-codex", "provider":"azure-openai-responses", "route_model":"gpt-5.3-codex"},
            {"id":"kimi-code/kimi-for-coding", "provider":"kimi-code", "route_model":"kimi-for-coding"},
            {"id":"rapid-mlx/qwen35-2b-mlx4", "provider":"rapid-mlx", "route_model":"qwen35-2b-mlx4"},
        ]
        buckets = openclaw_provider_blocks(records, "http://x/v1", headers={"X-OpenClaw-Agent": "Ada"})
        self.assertEqual(set(buckets), {"citadel", "citadel-frontier", "citadel-all"})
        self.assertEqual(buckets["citadel-frontier"]["headers"], {"X-OpenClaw-Agent": "Ada"})
        self.assertEqual([m["id"] for m in buckets["citadel-frontier"]["models"]], [
            "azure-openai-responses/gpt-5.5",
            "zai/glm-5.2",
            "citadel/opus48",
        ])
        gpt55 = buckets["citadel-frontier"]["models"][0]
        self.assertTrue(gpt55["reasoning"])
        self.assertNotIn("thinkingLevelMap", gpt55)
        self.assertNotIn("compat", gpt55)
        opus48 = buckets["citadel-frontier"]["models"][2]
        self.assertTrue(opus48["reasoning"])
        self.assertNotIn("thinkingLevelMap", opus48)
        self.assertNotIn("compat", opus48)
        self.assertEqual(len(buckets["citadel-all"]["models"]), len(records))
        full = merge_openclaw_provider({
            "models":{"providers":{"citadel":{"models":[{"id":"stale"}]},"citadel-old":{"models":[]},"old":{}}},
            "agents":{"defaults":{"models":{"citadel/stale":{},"citadel-old/stale":{},"old/model":{}}}},
        }, buckets)
        self.assertIn("citadel", full["models"]["providers"])
        self.assertNotIn("citadel-old", full["models"]["providers"])
        self.assertIn("citadel-frontier", full["models"]["providers"])
        self.assertIn("citadel-all", full["models"]["providers"])
        self.assertIn("citadel/azure-openai-responses/gpt-5.5", full["agents"]["defaults"]["models"])
        self.assertIn("citadel-frontier/azure-openai-responses/gpt-5.5", full["agents"]["defaults"]["models"])
        self.assertIn("citadel-frontier/citadel/opus48", full["agents"]["defaults"]["models"])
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
            synced_openclaw=json.loads(openclaw_config.read_text())
            self.assertEqual(synced_openclaw["models"]["providers"]["citadel"]["headers"]["X-OpenClaw-Source"], "openclaw")
            self.assertEqual(synced_openclaw["models"]["providers"]["citadel"]["headers"]["X-OpenClaw-Profile"], "openclaw")
            synced_hermes=yaml.safe_load(hermes_config.read_text())
            self.assertEqual(synced_hermes["providers"]["citadel"]["headers"]["X-OpenClaw-Source"], "hermes")
            with urllib.request.urlopen(root+"/") as r:
                html=r.read().decode()
            self.assertIn("<title>Citadel</title>", html)
            with urllib.request.urlopen(root+"/admin/fleet-sync") as r:
                out=json.loads(r.read().decode())
            self.assertEqual(out["latest"]["model_count"], 2)
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_alias_records_skip_unresolved_targets_for_fleet_sync(self):
        from lmo.config import ModelAlias
        cfg = load_config(None)
        object.__setattr__(cfg, "model_aliases", {
            "citadel/good": ModelAlias(id="citadel/good", target="fake/tiny-model"),
            "citadel/missing": ModelAlias(id="citadel/missing", target="fake/missing"),
        })
        records = [{
            "id": "fake/tiny-model",
            "provider": "fake",
            "endpoint": "http://example.test/v1",
            "route_model": "tiny-model",
            "healthy": True,
            "loaded": True,
            "state": "ready",
        }]
        aliases = alias_records_from_config(records, cfg)
        self.assertEqual([a["id"] for a in aliases], ["citadel/good"])

    def test_alias_records_preserve_target_reasoning_metadata_for_fleet_sync(self):
        from lmo.config import ModelAlias
        cfg = load_config(None)
        object.__setattr__(cfg, "model_aliases", {
            "citadel/fast": ModelAlias(id="citadel/fast", target="azure-openai-responses/gpt-5.4-mini"),
        })
        records = [{
            "id": "azure-openai-responses/gpt-5.4-mini",
            "provider": "azure-openai-responses",
            "endpoint": "https://example.test/openai/v1/responses",
            "route_model": "gpt-5.4-mini",
            "healthy": True,
            "loaded": True,
            "state": "ready",
            "context_window": 32768,
            "max_output_tokens": 32768,
        }]
        aliases = alias_records_from_config(records, cfg)
        self.assertEqual([a["id"] for a in aliases], ["citadel/fast"])
        block = openclaw_provider_block(aliases, "http://x/v1")
        synced = block["models"][0]
        self.assertTrue(synced["reasoning"])
        self.assertNotIn("thinkingLevelMap", synced)
        self.assertNotIn("compat", synced)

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

    def test_proxy_invalidates_auth_cache_on_upstream_401(self):
        secret_script = Path(self.tmp.name) / "secret.py"
        count = Path(self.tmp.name) / "cnt.txt"
        secret_script.write_text(
            "import json,os,sys\n"
            "p=sys.argv[1]\n"
            "n=int(open(p).read() or '0') if os.path.exists(p) else 0\n"
            "open(p,'w').write(str(n+1))\n"
            "print(json.dumps({'values':{'API_KEY':'tok-'+str(n+1)}}))\n"
        )
        cfg_path = Path(self.tmp.name) / "config.json"
        state_path = Path(self.tmp.name) / "state.sqlite"
        cfg_path.write_text(json.dumps({
            "state_path": str(state_path),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [{
                "name": "fake",
                "base_url": self.base,
                "enabled": True,
                "api_key_command": f"{sys.executable} {secret_script} {count}",
                "api_key_json_key": "API_KEY",
                "auth_header": True,
                "auth_cache_ttl_seconds": 60,
            }],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        srv, store = self._server_from_config(cfg_path)
        try:
            root = f"http://127.0.0.1:{srv.server_port}"
            req = urllib.request.Request(root + "/v1/chat/completions", data=json.dumps({"model": "fake/tiny-model", "messages": [{"role": "user", "content": "hi"}]}).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                r.read()
            self.assertEqual(count.read_text(), "1")

            FakeOpenAIHandler.forced_error_status = 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req)
            self.assertEqual(ctx.exception.code, 503)
            self.assertGreaterEqual(srv.auth_cache.stats()["invalidations"], 1)

            FakeOpenAIHandler.forced_error_status = None
            with urllib.request.urlopen(req) as r:
                r.read()
            self.assertEqual(count.read_text(), "2")
        finally:
            srv.shutdown(); srv.server_close(); store.close()

    def test_bench_direct_call_invalidates_auth_cache_on_403(self):
        from scripts.bench_direct_vs_citadel import direct_call
        secret_script = Path(self.tmp.name) / "secret.py"
        count = Path(self.tmp.name) / "cnt.txt"
        secret_script.write_text(
            "import json,os,sys\n"
            "p=sys.argv[1]\n"
            "n=int(open(p).read() or '0') if os.path.exists(p) else 0\n"
            "open(p,'w').write(str(n+1))\n"
            "print(json.dumps({'values':{'API_KEY':'tok-'+str(n+1)}}))\n"
        )
        endpoint = EndpointConfig(
            name="fake", base_url=self.base,
            api_key_command=f"{sys.executable} {secret_script} {count}",
            api_key_json_key="API_KEY", auth_header=True, auth_cache_ttl_seconds=60,
        )
        cache = AuthCache()
        FakeOpenAIHandler.forced_error_status = 403
        _, status, _ = direct_call(endpoint, "tiny-model", cache)
        self.assertEqual(status, 403)
        self.assertEqual(cache.stats()["invalidations"], 1)
        FakeOpenAIHandler.forced_error_status = None
        direct_call(endpoint, "tiny-model", cache)
        self.assertEqual(count.read_text(), "2")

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


class AdminStatusHTTPCase(unittest.TestCase):
    def test_admin_status_reports_effective_model_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            state_path = tmp_path / "state.sqlite"
            cfg_path.write_text(json.dumps({
                "state_path": str(state_path),
                "receipt_dir": str(tmp_path / "receipts"),
                "ram_gate": {"min_free_gb": 0},
                "concurrency_floor": 2,
                "policies": {
                    "default": {"expose_to_openclaw": True, "max_concurrent_requests": 1},
                    "fake/tiny-model": {"expose_to_openclaw": True, "max_concurrent_requests": 5},
                },
            }))
            config = load_config(cfg_path)
            store = StateStore(state_path)
            store.save_catalog([
                ModelRecord(
                    id="fake/tiny-model",
                    provider="fake",
                    endpoint="http://unused/v1",
                    route_model="tiny-model",
                    configured=True,
                    routeable=True,
                    healthy=True,
                    loaded=False,
                    state="cold",
                    benchmark_eligible=False,
                    expose_to_openclaw=True,
                    checked_at=1.0,
                ),
                ModelRecord(
                    id="fake/medium-model",
                    provider="fake",
                    endpoint="http://unused/v1",
                    route_model="medium-model",
                    configured=True,
                    routeable=True,
                    healthy=True,
                    loaded=False,
                    state="cold",
                    benchmark_eligible=False,
                    expose_to_openclaw=True,
                    checked_at=1.0,
                ),
            ])
            server = SimpleNamespace(
                config=config,
                store=store,
                auth_cache=AuthCache(),
                verbose=False,
                canary_interval=0.0,
                idle_reaper_interval=0.0,
            )
            try:
                client = handler_socket = worker = None
                worker_errors: list[BaseException] = []
                response_data = bytearray()
                response_error: BaseException | None = None
                try:
                    client, handler_socket = socket.socketpair()
                    client.settimeout(2)
                    handler_socket.settimeout(2)
                    client.sendall(b"GET /admin/status HTTP/1.1\r\nHost: citadel\r\nConnection: close\r\n\r\n")
                    client.shutdown(socket.SHUT_WR)

                    def run_handler():
                        try:
                            LMOHandler(handler_socket, ("local", 0), server)
                        except BaseException as exc:
                            worker_errors.append(exc)
                        finally:
                            try:
                                handler_socket.close()
                            except OSError:
                                pass

                    worker = threading.Thread(target=run_handler, daemon=False)
                    worker.start()
                    while True:
                        try:
                            chunk = client.recv(65536)
                        except (socket.timeout, OSError) as exc:
                            response_error = exc
                            break
                        if not chunk:
                            break
                        response_data.extend(chunk)
                finally:
                    for sock in (client, handler_socket):
                        if sock is not None:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                            try:
                                sock.close()
                            except OSError:
                                pass
                    if worker is not None:
                        worker.join(timeout=2)

                if worker is not None and worker.is_alive():
                    self.fail("admin status handler worker did not terminate")
                if worker_errors:
                    error = worker_errors[0]
                    self.fail(f"admin status handler failed in worker: {type(error).__name__}: {error}")
                if response_error is not None:
                    self.fail(f"timed out or failed reading admin status response: {response_error}")
                response = bytes(response_data)

                _, body = response.split(b"\r\n\r\n", 1)
                models = {record["id"]: record for record in json.loads(body)["models"]}
                catalog = {record["id"]: record for record in store.load_catalog()}
                self.assertEqual(set(models), set(catalog))
                for model_id, record in catalog.items():
                    self.assertEqual({key: models[model_id][key] for key in record}, record)
                self.assertEqual(models["fake/tiny-model"]["max_concurrent_requests"], 5)
                self.assertEqual(models["fake/medium-model"]["max_concurrent_requests"], 2)
                self.assertNotIn("max_concurrent_requests", catalog["fake/tiny-model"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
