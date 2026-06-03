from __future__ import annotations

import csv
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from lmo.auth import auth_headers, resolve_api_key
from lmo.config import EndpointConfig, load_config

PROMPT = "Reply exactly OK"
MAX_TOKENS = 16
TIMEOUT = 60
CITADEL_URL = "http://100.104.229.62:18100/v1/chat/completions"


def post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = TIMEOUT) -> tuple[float, int, dict[str, Any] | str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "ignore")
            elapsed = (time.perf_counter() - t0) * 1000
            try:
                return elapsed, r.status, json.loads(body or "{}")
            except Exception:
                return elapsed, r.status, body[:500]
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")
        elapsed = (time.perf_counter() - t0) * 1000
        try:
            parsed: dict[str, Any] | str = json.loads(body or "{}")
        except Exception:
            parsed = body[:500]
        return elapsed, exc.code, parsed


def extract_text(payload: dict[str, Any] | str) -> str:
    if isinstance(payload, str):
        return payload[:80]
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"][:80]
    choices = payload.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict) and msg.get("content") is not None:
            return str(msg.get("content"))[:80]
        if choices[0].get("text") is not None:
            return str(choices[0].get("text"))[:80]
    texts: list[str] = []
    for item in payload.get("output") or []:
        if isinstance(item, dict):
            for part in item.get("content") or []:
                if isinstance(part, dict):
                    text = part.get("text") or part.get("output_text")
                    if text:
                        texts.append(str(text))
    if texts:
        return "".join(texts)[:80]
    for cand in payload.get("candidates") or []:
        if isinstance(cand, dict):
            for part in (cand.get("content") or {}).get("parts") or []:
                if isinstance(part, dict) and part.get("text") is not None:
                    texts.append(str(part.get("text")))
    if texts:
        return "".join(texts)[:80]
    for part in payload.get("content") or []:
        if isinstance(part, dict) and part.get("text") is not None:
            texts.append(str(part.get("text")))
    return "".join(texts)[:80]


def error_summary(payload: dict[str, Any] | str) -> str:
    if isinstance(payload, str):
        return payload[:120]
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or err)[:160]
    if err is not None:
        return str(err)[:160]
    return ""


def direct_call(endpoint: EndpointConfig, route_model: str) -> tuple[float, int, dict[str, Any] | str]:
    kind = endpoint.kind.lower()
    headers: dict[str, str] = {}
    if kind not in {"google-generative-ai"}:
        headers.update(auth_headers(endpoint))
    if kind in {"openai-responses", "azure-openai-responses"}:
        body: dict[str, Any] = {
            "model": route_model,
            "input": [{"role": "user", "content": PROMPT}],
            "max_output_tokens": MAX_TOKENS,
        }
        body = {**endpoint.params, **body}
        return post_json(endpoint.base_url.rstrip("/") + "/responses", body, headers)
    if kind == "google-generative-ai":
        key = resolve_api_key(endpoint)
        body = {
            "contents": [{"role": "user", "parts": [{"text": PROMPT}]}],
            "generationConfig": {"maxOutputTokens": MAX_TOKENS},
        }
        url = endpoint.base_url.rstrip("/") + f"/models/{route_model}:generateContent?key={key}"
        return post_json(url, body, {})
    if kind == "anthropic-messages":
        body = {"model": route_model, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": MAX_TOKENS}
        url_base = endpoint.base_url.rstrip("/")
        url = url_base + ("/messages" if url_base.endswith("/v1") else "/v1/messages")
        return post_json(url, body, headers)
    body = {"model": route_model, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": MAX_TOKENS}
    body = {**endpoint.params, **body}
    return post_json(endpoint.base_url.rstrip("/") + "/chat/completions", body, headers)


def citadel_call(model_id: str) -> tuple[float, int, dict[str, Any] | str]:
    return post_json(CITADEL_URL, {"model": model_id, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": MAX_TOKENS})


def main() -> int:
    cfg_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("config/enterprise.example.json")
    out_csv = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/citadel-direct-bench.csv")
    out_json = out_csv.with_suffix(".json")
    cfg = load_config(cfg_path)
    endpoint_by_name = {e.name: e for e in cfg.endpoints}
    with urllib.request.urlopen("http://100.104.229.62:18100/admin/catalog", timeout=10) as r:
        records = json.loads(r.read().decode()).get("data", [])
    records = [r for r in records if r.get("routeable")]
    rows: list[dict[str, Any]] = []
    for idx, record in enumerate(records, 1):
        model_id = record["id"]
        provider = record["provider"]
        endpoint = endpoint_by_name.get(provider)
        row: dict[str, Any] = {"model": model_id, "provider": provider, "direct_ms": "", "direct_status": "", "direct_text": "", "direct_error": "", "citadel_ms": "", "citadel_status": "", "citadel_text": "", "citadel_error": "", "delta_ms": ""}
        print(f"[{idx}/{len(records)}] {model_id}", flush=True)
        if endpoint is None:
            row["direct_error"] = "missing_endpoint_config"
        else:
            try:
                ms, status, payload = direct_call(endpoint, record["route_model"])
                row["direct_ms"] = round(ms, 1)
                row["direct_status"] = status
                row["direct_text"] = extract_text(payload)
                if not (200 <= status < 300):
                    row["direct_error"] = error_summary(payload)
            except Exception as exc:  # noqa: BLE001
                row["direct_error"] = f"{type(exc).__name__}: {exc}"[:180]
        try:
            ms, status, payload = citadel_call(model_id)
            row["citadel_ms"] = round(ms, 1)
            row["citadel_status"] = status
            row["citadel_text"] = extract_text(payload)
            if not (200 <= status < 300):
                row["citadel_error"] = error_summary(payload)
        except Exception as exc:  # noqa: BLE001
            row["citadel_error"] = f"{type(exc).__name__}: {exc}"[:180]
        if isinstance(row.get("direct_ms"), float) and isinstance(row.get("citadel_ms"), float):
            row["delta_ms"] = round(float(row["citadel_ms"]) - float(row["direct_ms"]), 1)
        rows.append(row)
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        with out_csv.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader(); writer.writerows(rows)
        out_json.write_text(json.dumps(rows, indent=2) + "\n")
    ok_rows = [r for r in rows if isinstance(r.get("direct_ms"), float) and isinstance(r.get("citadel_ms"), float) and not r.get("direct_error") and not r.get("citadel_error")]
    deltas = [float(r["delta_ms"]) for r in ok_rows]
    summary = {
        "rows": len(rows),
        "both_ok": len(ok_rows),
        "median_delta_ms": round(statistics.median(deltas), 1) if deltas else None,
        "median_direct_ms": round(statistics.median(float(r["direct_ms"]) for r in ok_rows), 1) if ok_rows else None,
        "median_citadel_ms": round(statistics.median(float(r["citadel_ms"]) for r in ok_rows), 1) if ok_rows else None,
        "csv": str(out_csv),
        "json": str(out_json),
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
