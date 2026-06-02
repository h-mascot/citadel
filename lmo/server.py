from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

from .catalog import discover_catalog
from .config import LMOConfig, Policy
from .ram import evaluate_ram_gate, macos_memory_status
from .residency import ensure_ready, health_check, load_model, unload_record, warm_model
from .state import StateStore


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, sort_keys=True).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _model_metadata(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "configured": record.get("configured"),
        "routeable": record.get("routeable"),
        "loaded": record.get("loaded"),
        "healthy": record.get("healthy"),
        "runtime_state": record.get("state"),
        "active_requests": record.get("active_requests", 0),
        "last_used_at": record.get("last_used_at"),
        "benchmark_eligible": record.get("benchmark_eligible"),
        "registry_exposed": record.get("expose_to_openclaw"),
        "provider": record.get("provider"),
        "context_window": record.get("context_window"),
        "max_output_tokens": record.get("max_output_tokens"),
        "context_source": record.get("context_source"),
        "max_output_source": record.get("max_output_source"),
    }


def _model_object(record: dict[str, Any]) -> dict[str, Any]:
    metadata = _model_metadata(record)
    return {
        "id": record["id"],
        "object": "model",
        "owned_by": record["provider"],
        "context_window": record.get("context_window"),
        "contextWindow": record.get("context_window"),
        "max_output_tokens": record.get("max_output_tokens"),
        "maxTokens": record.get("max_output_tokens"),
        "metadata": metadata,
    }


class LMOHandler(BaseHTTPRequestHandler):
    server: "LMOHTTPServer"

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _read_body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length", "0") or "0")
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def _find_record(self, model_id: str) -> dict[str, Any] | None:
        return next((r for r in self.server.store.load_catalog() if r.get("id") == model_id or r.get("route_model") == model_id), None)

    def _policy_for(self, record: dict[str, Any]) -> Policy:
        return self.server.config.policies.get(record["id"]) or self.server.config.policies.get(record["provider"]) or self.server.config.policies["default"]

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/admin/status":
            active = self.server.store.active_lease()
            memory = macos_memory_status()
            _json_response(self, 200, {
                "ok": True,
                "host": "enterprise",
                "catalog_count": len(self.server.store.load_catalog()),
                "active_lease": active,
                "memory": memory,
                "ram_gate": evaluate_ram_gate(memory, self.server.config.ram_gate),
                "models": self.server.store.load_catalog(),
                "recent_events": self.server.store.recent_events(20),
                "idle_reaper": {"enabled": self.server.idle_reaper_interval > 0, "interval_seconds": self.server.idle_reaper_interval},
            })
            return
        if path == "/admin/catalog":
            _json_response(self, 200, {"data": self.server.store.load_catalog()})
            return
        if path == "/v1/models":
            models = [
                _model_object(r)
                for r in self.server.store.load_catalog()
                if r.get("routeable")
            ]
            _json_response(self, 200, {"object": "list", "data": models})
            return
        _json_response(self, 404, {"error": "not_found", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/admin/catalog/refresh":
            records = discover_catalog(self.server.config.endpoints, self.server.config.policies, self.server.config.model_roots)
            self.server.store.save_catalog(records)
            _json_response(self, 200, {"ok": True, "count": len(records), "data": [r.to_dict() for r in records]})
            return
        if path == "/admin/benchmark/lease":
            body = self._read_body()
            gate = evaluate_ram_gate(macos_memory_status(), self.server.config.ram_gate)
            if not gate.get("ok"):
                _json_response(self, 503, {"ok": False, "reason": "ram_gate_blocked", "gate": gate})
                return
            holder = body.get("holder") or body.get("owner") or "unknown"
            result = self.server.store.acquire_lease(holder, body.get("model_id") or body.get("model"), int(body.get("ttl_seconds", 3600)))
            _json_response(self, 201 if result.get("ok") else 409, result)
            return
        if path == "/admin/benchmark/release":
            body = self._read_body()
            result = self.server.store.release_lease(str(body.get("lease_id", "")))
            _json_response(self, 200 if result.get("ok") else 404, result)
            return
        if path.startswith("/admin/models/"):
            self._admin_model_action(path)
            return
        if path == "/v1/chat/completions":
            self._proxy_completion("chat/completions")
            return
        if path == "/v1/completions":
            self._proxy_completion("completions")
            return
        _json_response(self, 404, {"error": "not_found", "path": path})

    def _admin_model_action(self, path: str) -> None:
        parts = path.split("/")
        if len(parts) < 5:
            _json_response(self, 404, {"error": "not_found", "path": path})
            return
        action = parts[-1]
        model_id = "/".join(parts[3:-1])
        record = self._find_record(model_id)
        if not record:
            _json_response(self, 404, {"error": "model_not_found", "model": model_id})
            return
        policy = self._policy_for(record)
        if action == "load":
            gate = evaluate_ram_gate(macos_memory_status(), self.server.config.ram_gate)
            if not gate.get("ok"):
                _json_response(self, 503, {"model_id": record["id"], "action": action, "result": {"ok": False, "stage": "ram_gate", "gate": gate}})
                return
            with self.server.load_lock:
                result = ensure_ready(record, policy)
            if result.get("ok"):
                self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
        elif action == "unload":
            result = unload_record(record, policy, reason="manual")
            if result.get("ok"):
                self.server.store.update_model_payload(record["id"], healthy=False, loaded=False, state="cold", error=None, last_unload_reason="manual", last_unload_result=result)
        elif action == "warm":
            result = warm_model(record["endpoint"], record["route_model"], policy.warmup_prompt, timeout=policy.warmup_timeout_seconds, provider=record.get("provider"), keep_alive=policy.ollama_keep_alive)
        elif action == "probe":
            result = health_check(record["endpoint"], record["route_model"], provider=record.get("provider"), timeout=policy.health_timeout_seconds)
            self.server.store.update_model_payload(record["id"], healthy=bool(result.get("ok")), loaded=bool(result.get("ok")), state="ready" if result.get("ok") else "cold", last_probe=result)
        elif action == "raw-load-command":
            result = load_model(policy)
        else:
            _json_response(self, 404, {"error": "unknown_model_action", "action": action})
            return
        self.server.store.record_event(f"model_{action}", {"model_id": record["id"], "result": result})
        _json_response(self, 200 if result.get("ok") else 409, {"model_id": record["id"], "action": action, "result": result})

    def _proxy_completion(self, upstream_path: str) -> None:
        body = self._read_body()
        requested = str(body.get("model") or "")
        record = self._find_record(requested)
        if not record or not record.get("routeable"):
            _json_response(self, 404, {"error": {"type": "model_not_routeable", "model": requested, "stage": "route"}})
            return
        policy = self._policy_for(record)
        if int(record.get("active_requests", 0) or 0) >= policy.max_concurrent_requests:
            _json_response(self, 429, {"error": {"type": "model_busy", "model": requested, "active_requests": record.get("active_requests", 0), "max_concurrent_requests": policy.max_concurrent_requests}})
            return
        if not (record.get("healthy") and record.get("loaded") and record.get("state") in {"ready", "idle"}):
            gate = evaluate_ram_gate(macos_memory_status(), self.server.config.ram_gate)
            if not gate.get("ok"):
                _json_response(self, 503, {"error": {"type": "ram_gate_blocked", "model": requested, "stage": "ram_gate", "detail": gate, "retryable": True}})
                return
            with self.server.load_lock:
                fresh_record = self._find_record(record["id"]) or record
                result = ensure_ready(fresh_record, policy)
                self.server.store.record_event("proxy_ensure_ready", {"model_id": record["id"], "result": result})
                if not result.get("ok"):
                    self.server.store.update_model_payload(record["id"], healthy=False, loaded=False, state="failed", error=json.dumps(result, sort_keys=True)[:1000], last_error_at=time.time())
                    _json_response(self, 503, {"error": {"type": "local_model_unavailable", "model": requested, "stage": result.get("stage"), "detail": result, "retryable": True}})
                    return
                self.server.store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
                record = self._find_record(record["id"]) or record
        self.server.store.begin_request(record["id"])
        ok = False
        error: str | None = None
        try:
            upstream_body = dict(body)
            upstream_body["model"] = record["route_model"]
            url = record["endpoint"].rstrip("/") + "/" + upstream_path
            req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=self.server.proxy_timeout) as r:
                response = r.read()
                ok = 200 <= r.status < 300
                self.send_response(r.status)
                self.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
        except urllib.error.HTTPError as exc:
            response = exc.read()
            error = f"HTTPError:{exc.code}"
            self.send_response(exc.code)
            self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            _json_response(self, 502, {"error": {"type": "upstream_failed", "model": requested, "stage": "proxy", "detail": error}})
        finally:
            self.server.store.end_request(record["id"], ok=ok, error=error)


class LMOHTTPServer(ThreadingHTTPServer):
    def __init__(self, addr: tuple[str, int], config: LMOConfig, store: StateStore, *, verbose: bool = False, proxy_timeout: float = 300):
        super().__init__(addr, LMOHandler)
        self.config = config
        self.store = store
        self.verbose = verbose
        self.proxy_timeout = proxy_timeout
        self.load_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.idle_reaper_interval = float(config.idle_reaper_interval_seconds)
        self.reaper_thread: threading.Thread | None = None
        if self.idle_reaper_interval > 0:
            self.reaper_thread = threading.Thread(target=self._idle_reaper_loop, daemon=True)
            self.reaper_thread.start()

    def server_close(self) -> None:
        self.stop_event.set()
        if self.reaper_thread and self.reaper_thread.is_alive():
            self.reaper_thread.join(timeout=2)
        super().server_close()

    def _idle_reaper_loop(self) -> None:
        while not self.stop_event.wait(self.idle_reaper_interval):
            self.run_idle_reaper_once()

    def run_idle_reaper_once(self) -> list[dict[str, Any]]:
        results = []
        for record, policy, idle_for in self.store.idle_unload_candidates(self.config.policies):
            self.store.record_event("idle_unload_scheduled", {"model_id": record["id"], "idle_for_seconds": idle_for, "ttl_seconds": policy.idle_ttl_seconds})
            self.store.update_model_payload(record["id"], state="unloading")
            result = unload_record(record, policy, reason="idle_ttl_expired")
            if result.get("ok"):
                self.store.update_model_payload(record["id"], healthy=False, loaded=False, state="cold", error=None, last_unload_reason="idle_ttl_expired", last_unload_result=result)
                self.store.record_event("unload_succeeded", {"model_id": record["id"], "reason": "idle_ttl_expired", "result": result})
            else:
                self.store.update_model_payload(record["id"], state="failed", error=json.dumps(result, sort_keys=True)[:1000], last_unload_result=result, last_error_at=time.time())
                self.store.record_event("unload_failed", {"model_id": record["id"], "reason": "idle_ttl_expired", "result": result})
            results.append({"model_id": record["id"], "result": result})
        return results


def create_server(host: str, port: int, config: LMOConfig, store: StateStore, *, verbose: bool = False) -> LMOHTTPServer:
    records = discover_catalog(config.endpoints, config.policies, config.model_roots)
    store.save_catalog(records)
    return LMOHTTPServer((host, port), config, store, verbose=verbose)
