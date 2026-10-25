#!/usr/bin/env python3
"""Bounded, sanitized StateStore hot-path benchmark.

This benchmark never opens a network connection or reads a production
database. It builds a temporary SQLite store with production-shaped row
counts, measures the old full-catalog lookup against the optimized lookup,
and records the current admission/completion lifecycle and SQL statement
count. When run from the unchanged base revision, the optimized lookup
automatically falls back to the legacy implementation so the command line
and workload remain identical.
"""

from __future__ import annotations

import argparse
import cProfile
from datetime import datetime, timezone
import io
import json
import platform
from pathlib import Path
import pstats
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lmo.catalog import ModelRecord  # noqa: E402
from lmo.state import StateStore  # noqa: E402


def percentile(values: list[int], fraction: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    if lower == upper:
        return float(ordered[lower])
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize_ns(values: list[int]) -> dict[str, float]:
    return {
        "p50_ms": round(percentile(values, 0.50) / 1_000_000, 4),
        "p95_ms": round(percentile(values, 0.95) / 1_000_000, 4),
        "p99_ms": round(percentile(values, 0.99) / 1_000_000, 4),
        "mean_ms": round(statistics.mean(values) / 1_000_000, 4),
    }


def setup_store(root: Path, model_count: int, trace_count: int) -> StateStore:
    store = StateStore(root / "state.sqlite")
    records = [
        ModelRecord(
            id=f"provider/model-{index:03d}",
            provider="provider",
            endpoint="http://127.0.0.1:1/v1",
            route_model=f"model-{index:03d}",
            configured=True,
            routeable=True,
            healthy=True,
            loaded=True,
            state="ready",
            benchmark_eligible=False,
            expose_to_openclaw=True,
            context_window=131072,
            max_output_tokens=4096,
            failure_domain="synthetic",
        )
        for index in range(model_count)
    ]
    store.save_catalog(records)

    # Add sanitized trace rows directly in one setup transaction. The request
    # path itself still uses StateStore.save_trace in production.
    now = time.time()
    trace_rows = [
        (
            f"old-{index}",
            now - index,
            "sanitized",
            "/v1/chat/completions",
            "provider/model-000",
            json.dumps(
                {
                    "trace_id": f"old-{index}",
                    "ts": now - index,
                    "model_requested": "provider/model-000",
                    "status": 200,
                    "ok": True,
                }
            ),
        )
        for index in range(trace_count)
    ]
    with store._lock, store.conn:
        store.conn.executemany(
            "insert into traces "
            "(trace_id, ts, caller, path, model_requested, payload, ok) "
            "values (?, ?, ?, ?, ?, ?, 1)",
            trace_rows,
        )
    return store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", type=int, default=104)
    parser.add_argument("--traces", type=int, default=10008)
    parser.add_argument("--batches", type=int, default=5)
    parser.add_argument("--trials", type=int, default=400)
    parser.add_argument("--out-json", type=Path)
    args = parser.parse_args(argv)
    if min(args.models, args.traces, args.batches, args.trials) <= 0:
        parser.error("benchmark sizes must be positive")

    target = "provider/model-050" if args.models > 50 else f"provider/model-{args.models - 1:03d}"
    batches: list[dict[str, object]] = []
    sql_statements: list[str] = []
    with tempfile.TemporaryDirectory(prefix="citadel-state-bench-") as temporary:
        root = Path(temporary)
        for batch in range(args.batches):
            store = setup_store(root / str(batch), args.models, args.traces)

            def legacy_lookup() -> dict[str, object] | None:
                return next(
                    (
                        record
                        for record in store.load_catalog()
                        if record.get("id") == target or record.get("route_model") == target
                    ),
                    None,
                )

            optimized_lookup = getattr(store, "find_model", None)
            lookup_implementation = "indexed_find_model" if optimized_lookup else "legacy_full_catalog"

            def candidate_lookup() -> dict[str, object] | None:
                if optimized_lookup is None:
                    return legacy_lookup()
                return optimized_lookup(target)

            for _ in range(50):
                legacy_lookup()
                candidate_lookup()

            old_lookup: list[int] = []
            new_lookup: list[int] = []
            for _ in range(args.trials):
                started = time.perf_counter_ns()
                legacy_lookup()
                old_lookup.append(time.perf_counter_ns() - started)
                started = time.perf_counter_ns()
                candidate_lookup()
                new_lookup.append(time.perf_counter_ns() - started)

            trace: list[str] = []
            store.conn.set_trace_callback(trace.append)
            request_id = f"single-{batch}"
            store.try_begin_request(
                target,
                10,
                request={"trace_id": request_id, "caller": "sanitized/client"},
                fairness={},
            )
            store.end_request(target, ok=True, request_id=request_id)
            store.conn.set_trace_callback(None)
            if not sql_statements:
                sql_statements = trace

            lifecycle: list[int] = []
            for trial in range(args.trials):
                request_id = f"batch-{batch}-{trial}"
                started = time.perf_counter_ns()
                admitted = store.try_begin_request(
                    target,
                    10,
                    request={"trace_id": request_id, "caller": "sanitized/client"},
                    fairness={},
                )
                if not admitted.get("ok"):
                    raise RuntimeError(f"synthetic admission failed: {admitted}")
                store.end_request(target, ok=True, request_id=request_id)
                lifecycle.append(time.perf_counter_ns() - started)

            batches.append(
                {
                    "batch": batch,
                    "legacy_full_catalog_lookup": summarize_ns(old_lookup),
                    "candidate_lookup": {
                        "implementation": lookup_implementation,
                        **summarize_ns(new_lookup),
                    },
                    "admit_finish_lifecycle": summarize_ns(lifecycle),
                }
            )
            store.close()

        profile_store = setup_store(root / "profile", args.models, args.traces)
        profile = cProfile.Profile()
        profile.enable()
        for trial in range(100):
            request_id = f"profile-{trial}"
            profile_store.try_begin_request(
                target,
                10,
                request={"trace_id": request_id, "caller": "sanitized/client"},
                fairness={},
            )
            profile_store.end_request(target, ok=True, request_id=request_id)
        profile.disable()
        profile_output = io.StringIO()
        pstats.Stats(profile, stream=profile_output).sort_stats("cumulative").print_stats(18)
        profile_store.close()

    result = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "models": args.models,
            "traces": args.traces,
            "batches": args.batches,
            "trials_per_batch": args.trials,
            "target": target,
        },
        "batches": batches,
        "sql_statement_count_one_lifecycle": len(sql_statements),
        "sql_statements_one_lifecycle": sql_statements,
        "profile_top": profile_output.getvalue(),
        "network": "none",
    }
    encoded = json.dumps(result, indent=2) + "\n"
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(encoded)
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
