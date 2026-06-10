from __future__ import annotations

import csv
import json
import random
import statistics
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lmo.auth import AuthCache
from lmo.config import load_config  # noqa: E402
from scripts.bench_direct_vs_citadel import citadel_call, direct_call, error_summary, extract_text  # noqa: E402

MODELS = [
    "azure-openai-responses/gpt-5.5",
    "azure-openai-responses/gpt-5.4",
    "azure-openai-responses/gpt-5.4-mini",
    "google/gemini-3.1-flash-lite",
    "google/gemini-3.5-flash",
    "kimi-code/kimi-for-coding",
    "minimax/MiniMax-M2.5",
    "xai/grok-3-fast",
    "zai/glm-5-turbo",
]


def run_one(kind: str, record: dict, endpoint_by_name: dict, cache: AuthCache):
    if kind == "direct":
        return direct_call(endpoint_by_name[record["provider"]], record["route_model"], cache)
    return citadel_call(record["id"])


def main() -> int:
    cfg = load_config("config/enterprise.example.json")
    endpoint_by_name = {e.name: e for e in cfg.endpoints}
    with urllib.request.urlopen("http://100.104.229.62:18100/admin/catalog", timeout=10) as r:
        catalog = {r["id"]: r for r in json.loads(r.read().decode())["data"]}
    rows = []
    cache = AuthCache()
    print("warming citadel cache", flush=True)
    for model in MODELS:
        if model in catalog:
            ms, status, payload = citadel_call(model)
            print("warm", model, status, round(ms, 1), extract_text(payload) or error_summary(payload), flush=True)
            time.sleep(0.2)
    jobs = []
    for model in MODELS:
        if model not in catalog:
            continue
        for trial in range(1, 4):
            jobs.append((model, trial, "direct"))
            jobs.append((model, trial, "citadel"))
    random.Random(42).shuffle(jobs)
    for i, (model, trial, kind) in enumerate(jobs, 1):
        record = catalog[model]
        ms, status, payload = run_one(kind, record, endpoint_by_name, cache)
        text = extract_text(payload)
        err = error_summary(payload) if not (200 <= status < 300) else ""
        row = {"model": model, "provider": record["provider"], "trial": trial, "route": kind, "ms": round(ms, 1), "status": status, "text": text, "error": err}
        rows.append(row)
        print(f"[{i}/{len(jobs)}] {kind:7} {model:42} {status} {ms:.1f}ms {text or err}", flush=True)
        time.sleep(0.15)
    out = Path("output/cloud-cache-bench-20260603.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["model", "provider", "trial", "route", "ms", "status", "text", "error"])
        writer.writeheader(); writer.writerows(rows)
    pairs = []
    for model in MODELS:
        for trial in range(1, 4):
            d = next((r for r in rows if r["model"] == model and r["trial"] == trial and r["route"] == "direct" and r["status"] == 200), None)
            c = next((r for r in rows if r["model"] == model and r["trial"] == trial and r["route"] == "citadel" and r["status"] == 200), None)
            if d and c:
                pairs.append({"model": model, "trial": trial, "direct_ms": float(d["ms"]), "citadel_ms": float(c["ms"]), "delta_ms": float(c["ms"]) - float(d["ms"])})
    print("SUMMARY")
    if pairs:
        print(json.dumps({
            "pairs": len(pairs),
            "median_direct_ms": round(statistics.median(p["direct_ms"] for p in pairs), 1),
            "median_citadel_ms": round(statistics.median(p["citadel_ms"] for p in pairs), 1),
            "median_delta_ms": round(statistics.median(p["delta_ms"] for p in pairs), 1),
            "csv": str(out),
        }, indent=2))
        by_model = {}
        for model in MODELS:
            mp = [p for p in pairs if p["model"] == model]
            if mp:
                by_model[model] = round(statistics.median(p["delta_ms"] for p in mp), 1)
        print(json.dumps(by_model, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
