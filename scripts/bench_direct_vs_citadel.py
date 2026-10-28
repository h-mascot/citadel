from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lmo.auth import AuthCache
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


def direct_call(endpoint: EndpointConfig, route_model: str, cache: AuthCache) -> tuple[float, int, dict[str, Any] | str]:
    kind = endpoint.kind.lower()
    headers: dict[str, str] = {}
    if kind not in {"google-generative-ai"}:
        headers.update(cache.auth_headers(endpoint))
    if kind in {"openai-responses", "azure-openai-responses"}:
        body: dict[str, Any] = {
            "model": route_model,
            "input": [{"role": "user", "content": PROMPT}],
            "max_output_tokens": MAX_TOKENS,
        }
        body = {**endpoint.params, **body}
        result = post_json(endpoint.base_url.rstrip("/") + "/responses", body, headers)
        if result[1] in {401, 403}:
            cache.invalidate(endpoint)
        return result
    if kind == "google-generative-ai":
        key = cache.resolve_api_key(endpoint)
        body = {
            "contents": [{"role": "user", "parts": [{"text": PROMPT}]}],
            "generationConfig": {"maxOutputTokens": MAX_TOKENS},
        }
        url = endpoint.base_url.rstrip("/") + f"/models/{route_model}:generateContent?key={key}"
        result = post_json(url, body, {})
        if result[1] in {401, 403}:
            cache.invalidate(endpoint)
        return result
    if kind == "anthropic-messages":
        body = {"model": route_model, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": MAX_TOKENS}
        url_base = endpoint.base_url.rstrip("/")
        url = url_base + ("/messages" if url_base.endswith("/v1") else "/v1/messages")
        result = post_json(url, body, headers)
        if result[1] in {401, 403}:
            cache.invalidate(endpoint)
        return result
    body = {"model": route_model, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": MAX_TOKENS}
    body = {**endpoint.params, **body}
    result = post_json(endpoint.base_url.rstrip("/") + "/chat/completions", body, headers)
    if result[1] in {401, 403}:
        cache.invalidate(endpoint)
    return result


def citadel_call(model_id: str) -> tuple[float, int, dict[str, Any] | str]:
    return post_json(CITADEL_URL, {"model": model_id, "messages": [{"role": "user", "content": PROMPT}], "max_tokens": MAX_TOKENS})


def percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolation percentile. Returns None for empty input."""
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    s = sorted(values)
    k = (len(s) - 1) * pct
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return float(s[f])
    return float(s[f] + (s[c] - s[f]) * (k - f))


def build_jobs(models: list[str], trials: int, routes: tuple[str, ...] = ("direct", "citadel")) -> list[tuple[str, int, str]]:
    jobs: list[tuple[str, int, str]] = []
    for model in models:
        for trial in range(1, trials + 1):
            for route in routes:
                jobs.append((model, trial, route))
    return jobs


def run_jobs(
    jobs: list[tuple[str, int, str]],
    catalog: dict[str, dict[str, Any]],
    endpoint_by_name: dict[str, EndpointConfig],
    cache: AuthCache,
    *,
    seed: int,
    inter_call_sleep: float = 0.0,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    rng.shuffle(jobs)
    rows: list[dict[str, Any]] = []
    for i, (model, trial, kind) in enumerate(jobs, 1):
        record = catalog.get(model)
        if record is None:
            rows.append({
                "model": model, "trial": trial, "route": kind,
                "ms": "", "status": "", "text": "", "error": "model_not_in_catalog",
            })
            continue
        provider = record["provider"]
        endpoint = endpoint_by_name.get(provider)
        text, err, ms, status = "", "", "", 0
        try:
            if kind == "direct":
                if endpoint is None:
                    raise RuntimeError("missing_endpoint_config")
                ms, status, payload = direct_call(endpoint, record["route_model"], cache)
            else:
                ms, status, payload = citadel_call(model)
            text = extract_text(payload)
            err = error_summary(payload) if not (200 <= status < 300) else ""
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"[:180]
            status = 0
        ms_val = round(ms, 1) if isinstance(ms, (int, float)) else ""
        row = {
            "model": model,
            "provider": provider,
            "trial": trial,
            "route": kind,
            "ms": ms_val,
            "status": status,
            "text": text,
            "error": err,
        }
        rows.append(row)
        print(f"[{i}/{len(jobs)}] {kind:7} {model:42} t{trial} {status} {ms_val}ms {text or err}", flush=True)
        if inter_call_sleep > 0:
            time.sleep(inter_call_sleep)
    return rows


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute p50/p95 across rows where BOTH direct and citadel returned 200 for the same (model, trial)."""
    by_pair: dict[tuple[str, int], dict[str, dict[str, Any]]] = {}
    for r in rows:
        if not isinstance(r.get("ms"), (int, float)):
            continue
        if not (200 <= int(r.get("status") or 0) < 300):
            continue
        slot = by_pair.setdefault((r["model"], r["trial"]), {})
        slot[r["route"]] = r

    direct_vals: list[float] = []
    citadel_vals: list[float] = []
    delta_vals: list[float] = []
    pair_rows: list[dict[str, Any]] = []
    for (model, trial), slot in by_pair.items():
        d = slot.get("direct")
        c = slot.get("citadel")
        if not d or not c:
            continue
        dms = float(d["ms"])
        cms = float(c["ms"])
        direct_vals.append(dms)
        citadel_vals.append(cms)
        delta_vals.append(cms - dms)
        pair_rows.append({"model": model, "trial": trial, "direct_ms": round(dms, 1), "citadel_ms": round(cms, 1), "delta_ms": round(cms - dms, 1)})

    out: dict[str, Any] = {
        "rows": len(rows),
        "rows_200": sum(1 for r in rows if 200 <= int(r.get("status") or 0) < 300),
        "pairs_both_200": len(direct_vals),
        "p50_direct_ms": round(percentile(direct_vals, 0.50), 1) if direct_vals else None,
        "p95_direct_ms": round(percentile(direct_vals, 0.95), 1) if direct_vals else None,
        "p50_citadel_ms": round(percentile(citadel_vals, 0.50), 1) if citadel_vals else None,
        "p95_citadel_ms": round(percentile(citadel_vals, 0.95), 1) if citadel_vals else None,
        "p50_delta_ms": round(percentile(delta_vals, 0.50), 1) if delta_vals else None,
        "p95_delta_ms": round(percentile(delta_vals, 0.95), 1) if delta_vals else None,
    }
    return out, pair_rows


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bench_direct_vs_citadel")
    p.add_argument("--config", default="config/enterprise.example.json")
    p.add_argument("--trials", type=int, default=5, help="Number of trials per (model, route) pair")
    p.add_argument("--seed", type=int, default=20260610)
    p.add_argument("--models", nargs="*", help="Restrict to these catalog model IDs; default = all routeable")
    p.add_argument("--out-csv", default=None, help="Per-trial CSV path; default output/<ts>.csv")
    p.add_argument("--out-json", default=None, help="Per-trial JSON path; default alongside CSV")
    p.add_argument("--inter-call-sleep", type=float, default=0.0)
    args = p.parse_args(argv)

    cfg = load_config(args.config)
    endpoint_by_name = {e.name: e for e in cfg.endpoints}
    with urllib.request.urlopen("http://100.104.229.62:18100/admin/catalog", timeout=10) as r:
        catalog_list = json.loads(r.read().decode()).get("data", [])
    catalog_list = [r for r in catalog_list if r.get("routeable")]
    catalog = {r["id"]: r for r in catalog_list}

    if args.models:
        models = [m for m in args.models if m in catalog]
    else:
        models = sorted(catalog.keys())

    cache = AuthCache()
    jobs = build_jobs(models, args.trials)
    rows = run_jobs(jobs, catalog, endpoint_by_name, cache, seed=args.seed, inter_call_sleep=args.inter_call_sleep)

    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_csv = Path(args.out_csv) if args.out_csv else Path(f"output/bench-direct-vs-citadel-{ts}.csv")
    out_json = Path(args.out_json) if args.out_json else out_csv.with_suffix(".json")
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["model", "provider", "trial", "route", "ms", "status", "text", "error"]
    with out_csv.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    out_json.write_text(json.dumps(rows, indent=2) + "\n")

    summary, pair_rows = summarize(rows)
    summary["trials_per_pair"] = args.trials
    summary["models"] = len(models)
    summary["auth_cache_stats"] = cache.stats()
    summary["csv"] = str(out_csv)
    summary["json"] = str(out_json)
    summary["pairs"] = pair_rows
    summary["trials"] = rows  # full per-call rows for downstream consumption
    out_json.write_text(json.dumps(summary, indent=2) + "\n")

    one_line = (
        f"BENCH pairs={summary['pairs_both_200']}/{len(models)} trials={args.trials} "
        f"p50 direct={summary['p50_direct_ms']}ms citadel={summary['p50_citadel_ms']}ms delta={summary['p50_delta_ms']}ms | "
        f"p95 direct={summary['p95_direct_ms']}ms citadel={summary['p95_citadel_ms']}ms delta={summary['p95_delta_ms']}ms | "
        f"auth_cache hits={summary['auth_cache_stats']['hits']} misses={summary['auth_cache_stats']['misses']} "
        f"invalidations={summary['auth_cache_stats']['invalidations']} cached_endpoints={summary['auth_cache_stats']['cached_endpoints']}"
    )
    print("SUMMARY", json.dumps(summary, indent=2))
    print(one_line, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
