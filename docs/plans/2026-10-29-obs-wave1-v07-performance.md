# Citadel Observability Wave 1 — V07 performance benchmark

Status: harness ready; full measurement pending `.lane/v07-run-authorized`.

The assigned harness is [scripts/bench_obs_wave1_ttfb.py](../../scripts/bench_obs_wave1_ttfb.py). It exercises a deterministic local upstream, Citadel’s real HTTP server, and a real HTTP client over loopback. The upstream emits identical SSE bytes for both chunking modes; only its write chunk size changes.

## Measurement definition

Streamed TTFB is measured from the return of `HTTPConnection.endheaders(body)`—the request headers and body have been sent—to the first nonempty result returned by `HTTPResponse.read`. Response headers do not count.

Each mode uses a file-backed SQLite database and the same build, environment, logging level, request body, upstream fixture, and runtime settings. The only mode difference is `observability_wave1_enabled`.

## Required run

- Small and large upstream write chunks × concurrency 1 and 16.
- Five off/on alternations, represented as ten mode blocks with five blocks per mode.
- At least 100 warmups per mode/scenario/block and 1,000 measured requests per mode/scenario.
- Healthy-writer queue behavior and a separate enabled c16 SQLite contention run.
- p50, p95, p99, throughput, block variation, raw samples, queue/persistence status, retained queue bytes, process max RSS, environment, and exact measured commit SHA.

The checked-in fleet example was inspected during harness construction. Its maximum configured `max_concurrent_requests` is 10, below required c16, so no additional fleet scenario was added.

## Current readiness evidence

- AST parse passed.
- Ruff lint and format checks passed.
- Bounded smoke completed over the real HTTP path; smoke artifacts are in `.lane/v07-smoke-r2.json` and `.lane/v07-smoke-r2.md`.
- A non-smoke invocation without `.lane/v07-run-authorized` was refused before starting servers.

The smoke run is a method check only and does not establish V07 acceptance. A scenario with invalid samples, writer contention, or block variation above the configured noise threshold is reported as inconclusive; it is not treated as a pass.

The full raw receipt and this report will be overwritten by the harness after the parent commits it and creates the authorization sentinel.
