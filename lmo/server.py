from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode, urlparse

from .catalog import discover_catalog
from .auth import AuthCache
from .config import EndpointConfig, LMOConfig, Policy
from .fleet_sync import parse_fleet_sync_config, read_latest_fleet_receipt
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


def _html_response(handler: BaseHTTPRequestHandler, status: int, body: str) -> None:
    data = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _dashboard_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Citadel</title>
<style>
:root{color-scheme:dark;--bg:#0b0d12;--panel:#121620;--panel2:#181d2a;--text:#edf2ff;--muted:#8e99b4;--ok:#35d08f;--bad:#ff6b6b;--warn:#ffd166;--line:#263047;--accent:#7aa2ff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at top left,#1a2440 0,#0b0d12 32rem);font:14px/1.45 ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:var(--text)}main{max-width:1180px;margin:0 auto;padding:32px 20px 48px}.hero{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;margin-bottom:22px}h1{font-size:34px;margin:0;letter-spacing:-.04em}.sub{color:var(--muted);margin-top:6px}.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}.card{background:linear-gradient(180deg,var(--panel),#0f131c);border:1px solid var(--line);border-radius:18px;padding:18px;box-shadow:0 20px 70px rgba(0,0,0,.22)}.wide{grid-column:span 2}.full{grid-column:1/-1}.label{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.08em}.value{font-size:28px;font-weight:700;margin-top:8px}.chip{display:inline-flex;align-items:center;gap:7px;border:1px solid var(--line);border-radius:999px;padding:6px 10px;background:var(--panel2);color:var(--muted)}.dot{width:9px;height:9px;border-radius:999px;background:var(--warn)}.ok .dot{background:var(--ok)}.bad .dot{background:var(--bad)}table{width:100%;border-collapse:collapse;margin-top:10px}th,td{text-align:left;border-bottom:1px solid var(--line);padding:10px 8px;vertical-align:top}th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.06em}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#cbd5ff}.muted{color:var(--muted)}button{border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:10px;padding:8px 12px;cursor:pointer}button:hover{border-color:var(--accent)}@media(max-width:850px){.grid{grid-template-columns:1fr}.wide{grid-column:auto}.hero{display:block}}
</style>
</head>
<body><main>
<div class="hero"><div><h1>Citadel</h1><div class="sub">Central model gateway · fleet sync · health receipts</div></div><button onclick="load()">Refresh</button></div>
<section class="grid">
  <div class="card"><div class="label">Service</div><div id="service" class="value">—</div><div id="serviceSub" class="sub">Loading</div></div>
  <div class="card"><div class="label">Catalog</div><div id="catalog" class="value">—</div><div class="sub">routeable models</div></div>
  <div class="card"><div class="label">Fleet sync</div><div id="fleet" class="value">—</div><div id="fleetSub" class="sub">No receipt yet</div></div>
  <div class="card"><div class="label">RAM gate</div><div id="ram" class="value">—</div><div id="ramSub" class="sub">—</div></div>
  <div class="card wide"><div class="label">Fleet targets</div><table><thead><tr><th>Target</th><th>Kind</th><th>Status</th><th>Models</th></tr></thead><tbody id="targets"><tr><td class="muted" colspan="4">Loading</td></tr></tbody></table></div>
  <div class="card wide"><div class="label">Recent events</div><table><thead><tr><th>Event</th><th>Detail</th></tr></thead><tbody id="events"><tr><td class="muted" colspan="2">Loading</td></tr></tbody></table></div>
</section>
</main>
<script>
const chip=(ok,text)=>`<span class="chip ${ok===true?'ok':ok===false?'bad':''}"><span class="dot"></span>${text}</span>`;
async function load(){
 const [s,f]=await Promise.all([fetch('/admin/status').then(r=>r.json()),fetch('/admin/fleet-sync').then(r=>r.json())]);
 document.getElementById('service').innerHTML=chip(s.ok,'Live');
 document.getElementById('serviceSub').textContent=s.host||'enterprise';
 document.getElementById('catalog').textContent=s.catalog_count ?? '—';
 const mem=s.memory||{}; document.getElementById('ram').innerHTML=chip(s.ram_gate?.ok, s.ram_gate?.ok?'OK':'Check');
 document.getElementById('ramSub').textContent=`free ${mem.free_gb ?? '?'}GB · swap ${mem.swap_used_gb ?? '?'}GB`;
 const latest=f.latest; document.getElementById('fleet').innerHTML=latest?chip(latest.ok, latest.ok?'OK':'Issue'):'—';
 document.getElementById('fleetSub').textContent=latest?`${latest.timestamp} · ${latest.model_count||0} models`:'No sync receipt';
 const targets=(latest&&latest.targets)||[]; document.getElementById('targets').innerHTML=targets.length?targets.map(t=>`<tr><td class="mono">${t.id}</td><td>${t.kind}</td><td>${chip(t.ok,t.ok?'synced':'failed')}</td><td>${(t.files||[])[0]?.model_count ?? '—'}</td></tr>`).join(''):'<tr><td class="muted" colspan="4">No targets in latest receipt</td></tr>';
 const events=(s.recent_events||[]).slice(0,8); document.getElementById('events').innerHTML=events.length?events.map(e=>`<tr><td class="mono">${e.event_type||e.type||'event'}</td><td class="muted">${JSON.stringify(e.payload||e).slice(0,140)}</td></tr>`).join(''):'<tr><td class="muted" colspan="2">No events</td></tr>';
}
load().catch(e=>{document.getElementById('service').innerHTML=chip(false,'Error');document.getElementById('serviceSub').textContent=e.message});
</script>
</body></html>"""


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


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") in {"text", "input_text", None} and part.get("text") is not None:
                    parts.append(str(part.get("text")))
                elif part.get("content") is not None:
                    parts.append(str(part.get("content")))
            elif part is not None:
                parts.append(str(part))
        return "\n".join(parts)
    return "" if content is None else str(content)


def _chat_text(body: dict[str, Any]) -> str:
    chunks = []
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            role = message.get("role") or "user"
            text = _message_text(message.get("content"))
            if text:
                chunks.append(f"{role}: {text}")
    return "\n".join(chunks)


def _openai_chat_response(record: dict[str, Any], content: str, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": f"citadel-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": record["route_model"],
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": usage or {},
    }


def _extract_responses_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    texts: list[str] = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict):
                text = part.get("text") or part.get("output_text")
                if text:
                    texts.append(str(text))
    return "".join(texts)


def _extract_google_text(payload: dict[str, Any]) -> str:
    texts: list[str] = []
    for cand in payload.get("candidates") or []:
        content = cand.get("content") if isinstance(cand, dict) else None
        for part in (content or {}).get("parts") or []:
            if isinstance(part, dict) and part.get("text") is not None:
                texts.append(str(part.get("text")))
    return "".join(texts)


def _extract_anthropic_text(payload: dict[str, Any]) -> str:
    texts: list[str] = []
    for part in payload.get("content") or []:
        if isinstance(part, dict) and part.get("text") is not None:
            texts.append(str(part.get("text")))
    return "".join(texts)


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

    def _endpoint_for(self, record: dict[str, Any]) -> EndpointConfig | None:
        provider = record.get("provider")
        return next((e for e in self.server.config.endpoints if e.name == provider), None)

    def _prepare_upstream_body(self, body: dict[str, Any], record: dict[str, Any], endpoint: EndpointConfig | None) -> dict[str, Any]:
        upstream_body = dict(body)
        if endpoint and endpoint.params:
            upstream_body = {**endpoint.params, **upstream_body}
        upstream_body["model"] = record["route_model"]
        compat = endpoint.compat if endpoint else {}
        if compat.get("supportsDeveloperRole") is False or compat.get("supports_developer_role") is False:
            for message in upstream_body.get("messages") or []:
                if isinstance(message, dict) and message.get("role") == "developer":
                    message["role"] = "system"
        if compat.get("requiresStringContent") or compat.get("requires_string_content"):
            for message in upstream_body.get("messages") or []:
                if isinstance(message, dict) and not isinstance(message.get("content"), str):
                    content = message.get("content")
                    if isinstance(content, list):
                        message["content"] = "\n".join(str(part.get("text") if isinstance(part, dict) and "text" in part else part) for part in content)
                    else:
                        message["content"] = "" if content is None else str(content)
        if compat.get("strictMessageKeys") or compat.get("strict_message_keys"):
            allowed = {"role", "content", "name"}
            for idx, message in enumerate(upstream_body.get("messages") or []):
                if isinstance(message, dict):
                    upstream_body["messages"][idx] = {k: v for k, v in message.items() if k in allowed}
        return upstream_body

    def _policy_for(self, record: dict[str, Any]) -> Policy:
        return self.server.config.policies.get(record["id"]) or self.server.config.policies.get(record["provider"]) or self.server.config.policies["default"]

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            _html_response(self, 200, _dashboard_html())
            return
        if path == "/admin/status":
            active = self.server.store.active_lease()
            memory = macos_memory_status()
            fleet = parse_fleet_sync_config(self.server.config.fleet_sync)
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
                "fleet_sync": {
                    "target_count": len(fleet.targets),
                    "latest_receipt_path": str(fleet.latest_receipt_path),
                    "latest": read_latest_fleet_receipt(fleet.latest_receipt_path),
                },
            })
            return
        if path == "/admin/fleet-sync":
            fleet = parse_fleet_sync_config(self.server.config.fleet_sync)
            _json_response(self, 200, {
                "ok": True,
                "target_count": len(fleet.targets),
                "latest_receipt_path": str(fleet.latest_receipt_path),
                "latest": read_latest_fleet_receipt(fleet.latest_receipt_path),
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
            records = discover_catalog(self.server.config.endpoints, self.server.config.policies, self.server.config.model_roots, self.server.auth_cache)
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
        endpoint: EndpointConfig | None = None
        try:
            endpoint = self._endpoint_for(record)
            kind = (endpoint.kind if endpoint else "openai").lower()
            headers = {"Content-Type": "application/json"}
            if endpoint and kind != "google-generative-ai":
                headers.update(self.server.auth_cache.auth_headers(endpoint))
            if kind in {"openai-responses", "azure-openai-responses"}:
                input_messages = []
                for message in body.get("messages") or []:
                    if isinstance(message, dict):
                        role = "system" if message.get("role") == "developer" else message.get("role", "user")
                        input_messages.append({"role": role, "content": _message_text(message.get("content"))})
                upstream_body: dict[str, Any] = {"model": record["route_model"], "input": input_messages or _chat_text(body)}
                if body.get("max_tokens") is not None:
                    upstream_body["max_output_tokens"] = body.get("max_tokens")
                if body.get("temperature") is not None and not (endpoint and (endpoint.compat.get("supportsTemperature") is False or endpoint.compat.get("supports_temperature") is False)):
                    upstream_body["temperature"] = body.get("temperature")
                if endpoint and endpoint.params:
                    upstream_body = {**endpoint.params, **upstream_body}
                url = record["endpoint"].rstrip("/") + "/responses"
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=self.server.proxy_timeout) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                response_obj = _openai_chat_response(record, _extract_responses_text(payload), payload.get("usage") or {})
                ok = True
                _json_response(self, 200, response_obj)
            elif kind == "google-generative-ai":
                key = self.server.auth_cache.resolve_api_key(endpoint) if endpoint else None
                if not key:
                    raise RuntimeError("missing_google_api_key")
                contents = []
                system_parts = []
                for message in body.get("messages") or []:
                    if not isinstance(message, dict):
                        continue
                    role = message.get("role", "user")
                    text = _message_text(message.get("content"))
                    if role in {"system", "developer"}:
                        system_parts.append({"text": text})
                    elif text:
                        contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]})
                upstream_body: dict[str, Any] = {"contents": contents or [{"role": "user", "parts": [{"text": _chat_text(body)}]}]}
                if system_parts:
                    upstream_body["systemInstruction"] = {"parts": system_parts}
                generation_config: dict[str, Any] = {}
                if body.get("max_tokens") is not None:
                    generation_config["maxOutputTokens"] = body.get("max_tokens")
                if body.get("temperature") is not None:
                    generation_config["temperature"] = body.get("temperature")
                if generation_config:
                    upstream_body["generationConfig"] = generation_config
                url = record["endpoint"].rstrip("/") + f"/models/{record['route_model']}:generateContent?" + urlencode({"key": key})
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=self.server.proxy_timeout) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                ok = True
                _json_response(self, 200, _openai_chat_response(record, _extract_google_text(payload), payload.get("usageMetadata") or {}))
            elif kind == "anthropic-messages":
                messages = []
                system_text = []
                for message in body.get("messages") or []:
                    if not isinstance(message, dict):
                        continue
                    role = message.get("role", "user")
                    text = _message_text(message.get("content"))
                    if role in {"system", "developer"}:
                        system_text.append(text)
                    elif text:
                        messages.append({"role": "assistant" if role == "assistant" else "user", "content": text})
                upstream_body = {"model": record["route_model"], "messages": messages or [{"role": "user", "content": _chat_text(body)}], "max_tokens": int(body.get("max_tokens") or 1024)}
                if system_text:
                    upstream_body["system"] = "\n".join(system_text)
                if body.get("temperature") is not None:
                    upstream_body["temperature"] = body.get("temperature")
                url_base = record["endpoint"].rstrip("/")
                url = url_base + ("/messages" if url_base.endswith("/v1") else "/v1/messages")
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=self.server.proxy_timeout) as r:
                    payload = json.loads(r.read().decode("utf-8", "ignore") or "{}")
                ok = True
                _json_response(self, 200, _openai_chat_response(record, _extract_anthropic_text(payload), payload.get("usage") or {}))
            else:
                upstream_body = self._prepare_upstream_body(body, record, endpoint)
                url = record["endpoint"].rstrip("/") + "/" + upstream_path
                req = urllib.request.Request(url, data=json.dumps(upstream_body).encode(), headers=headers, method="POST")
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
            if endpoint and exc.code in {401, 403}:
                self.server.auth_cache.invalidate(endpoint)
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
    def __init__(self, addr: tuple[str, int], config: LMOConfig, store: StateStore, *, verbose: bool = False, proxy_timeout: float = 300, auth_cache: AuthCache | None = None):
        super().__init__(addr, LMOHandler)
        self.config = config
        self.store = store
        self.verbose = verbose
        self.proxy_timeout = proxy_timeout
        self.auth_cache = auth_cache or AuthCache()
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
    auth_cache = AuthCache()
    records = discover_catalog(config.endpoints, config.policies, config.model_roots, auth_cache)
    store.save_catalog(records)
    return LMOHTTPServer((host, port), config, store, verbose=verbose, auth_cache=auth_cache)
