# Citadel speed and quality improvement — 2026-10-03

## Scope and guardrails

- Checkout: `/Users/enterprise/.codex/worktrees/526c/citadel`, base `8f60b3c`.
- Local main `/Users/enterprise/Code/citadel` is clean at the same commit.
- Production Python files are byte-identical to local main; the deployed symlink marker is `33c747e5c03780535ddae23115f82590ccfd1667`.
- This worker used hermetic loopback benchmarks. The final CLI status smoke opened the configured production SQLite through normal `StateStore` initialization and idempotently created `idx_model_snapshots_route_model`; no application rows or configuration files were intentionally rewritten. The root task separately performed authenticated read-only status/models/pool GETs and one minimal live `gpt-6.1-sol` generation smoke; that smoke returned `429 accounts_busy` after 30.1028 seconds and is recorded at `/Users/enterprise/.agents/geordi/ledgers/citadel-speed-quality-20261003-live-smoke.json`.
- The implementation target is the local gateway admission/accounting path; upstream model latency and account capacity are separate.

## Baseline evidence (before code changes)

Production read-only command:

```text
sqlite3 -readonly /Users/enterprise/.citadel/state.sqlite "select 'models', count(*) from model_snapshots union all select 'traces', count(*) from traces union all select 'events', count(*) from events union all select 'active', count(*) from active_model_requests;"
models|104
traces|10008
events|1580363
active|4
state size: 338M
```

Matched synthetic commands (the base capture was run from an archive of `8f60b3c`; the after capture was run from this worktree):

```text
# Before, from base 8f60b3c.
python3 scripts/bench_state_hot_path.py --models 104 --traces 10008 \
  --batches 5 --trials 400 \
  --out-json docs/analysis/artifacts/2026-10-03-state-before-matched.json
python3 scripts/bench_proxy_hot_path.py --trials 40 --concurrency 8 \
  --concurrent-trials 8 \
  --out-json docs/analysis/artifacts/2026-10-03-http-before.json

# After, from this worktree.
python3 scripts/bench_state_hot_path.py --models 104 --traces 10008 \
  --batches 5 --trials 400 \
  --out-json docs/analysis/artifacts/2026-10-03-state-after-final.json
python3 scripts/bench_proxy_hot_path.py --trials 40 --concurrency 8 \
  --concurrent-trials 8 \
  --out-json docs/analysis/artifacts/2026-10-03-http-after.json
```

Environment: Python 3.14.7, macOS 26.4 arm64, 18 CPUs, 128 GiB RAM, APFS SSD.

Raw artifacts: the original 600-trial pre-change capture is [2026-10-03-state-before.json](./artifacts/2026-10-03-state-before.json); matched base and final state captures are [2026-10-03-state-before-matched.json](./artifacts/2026-10-03-state-before-matched.json) and [2026-10-03-state-after-final.json](./artifacts/2026-10-03-state-after-final.json). The exploratory after capture is retained at [2026-10-03-state-after.json](./artifacts/2026-10-03-state-after.json). Matched HTTP captures are [2026-10-03-http-before.json](./artifacts/2026-10-03-http-before.json) and [2026-10-03-http-after.json](./artifacts/2026-10-03-http-after.json).

Matched state p50/p95 distributions, independently sorted by p50 before → after (rows are not paired batches):

```text
model lookup: 0.5428/0.8252 ms → 0.0369/0.0868 ms
              0.5572/0.9713 ms → 0.0405/0.0948 ms
              0.5594/0.9177 ms → 0.0413/0.1027 ms
              0.5646/0.9586 ms → 0.0453/0.1044 ms
              0.5949/1.1370 ms → 0.0479/0.1513 ms
admit+finish:  3.5054/4.9499 ms → 2.7198/3.6984 ms
              3.7981/5.3410 ms → 2.9473/4.0069 ms
              4.1329/8.1317 ms → 3.1859/4.4147 ms
              4.1452/5.8335 ms → 3.1892/4.2999 ms
              4.2002/6.5402 ms → 3.2243/5.3840 ms
```

The matched state run reduced one lifecycle from 21 to 16 SQL statements. The 100-cycle profiles recorded 500 explicit commits and 1300 executes before, versus 200 explicit commits plus 200 connection-context exits and 1000 executes after; cumulative SQLite commit/execute time was 0.272/0.171 seconds before and 0.166/0.144 seconds after. All five batches are shown; no fastest batch was selected.

Hermetic HTTP before → after: sequential non-stream p50/p95 10.222/11.204 ms → 7.802/9.370 ms; sequential stream 11.485/18.187 ms → 7.818/10.207 ms; concurrent 64/64 HTTP 200 in both runs, p50/p95 82.766/95.050 ms → 64.033/72.046 ms. Unknown model was 404 with zero upstream-request delta and synthetic upstream failure was 502 in both runs. All traffic stayed on loopback.

Before the patch, the successful lifecycle loaded active lease rows even when fairness was disabled, reconciled/reloaded the same model snapshot multiple times, and performed separate admission/event and completion/event commits. These are local, measured costs before upstream work.

Root's live baseline (sanitized metadata) is recorded separately at:

- `/Users/enterprise/.agents/geordi/ledgers/citadel-speed-quality-20261003-live-baseline.json`
- `/Users/enterprise/.agents/geordi/ledgers/citadel-speed-quality-20261003-http-baseline.json`

At 10:37:51Z, the live past-hour sample was 331 requests, 318 successful, 10 `accounts_busy` (30–37s), and 3 upstream failures. Those account/upstream observations are not attributed to the local gateway patch.

## System map and production identity

The production entry is launchd `ai.enterprise.citadel` (PID 49636 when checked read-only), running Python 3.14.7 as `python -m lmo --config /Users/enterprise/Services/Citadel/app/config/enterprise.example.json serve --host 100.104.229.62 --port 18100`, with working directory `/Users/enterprise/Services/Citadel/app` and release symlink marker `33c747e5c03780535ddae23115f82590ccfd1667`. The request path is:

```text
ThreadingHTTPServer → auth/alias/model lookup → StateStore admission/fairness
  → configured upstream or Codex app-server provider
  → stream/trace completion and lease cleanup

admin/status and the status UI are separate read/status paths.
```

The benchmark exercises the gateway path with a fresh temporary SQLite store and fake loopback upstream; it does not replay the live 1,580,363-event database. No startup, UI-rendering, accessibility, or browser-navigation improvement was measured.

## Implemented changes

- `StateStore.try_begin_request` reconciles one model's active count and persists the admission writes in one StateStore transaction, skips active-row JSON decoding when fairness is disabled, and writes `request_started` in the same transaction; this is not a cross-connection snapshot guarantee.
- `StateStore.end_request` commits lease deletion/counter cleanup before the optional `request_finished` event, so event-write failure cannot strand capacity; event recording remains a separate durable commit.
- `StateStore.find_model` plus a `route_model` index replaces full-catalog JSON decoding for request routing while preserving the old lexicographic collision precedence.
- Added rollback, fairness, collision, observer-verified `RAISE(FAIL)`/`RAISE(ROLLBACK)`, and next-admission regression tests.
- A real `iter_turn_events` generator stayed suspended holding the transport `RLock` after terminal response/close. The provider now explicitly closes the event iterator before active-turn release on terminal, typed/error, disconnect, and buffered exits; post-output failures remain accepted/non-replayable, and rare close failures are logged without replacing the original classification.

## Verification

- Combined focused command passed: `python3 -m unittest tests.test_codex_provider tests.test_state_performance tests.test_workflow tests.test_citadel_2026_07_02_hardening -q` — 135 tests, 66.482 seconds, `OK`.
- `python3 -m compileall -q lmo scripts tests/test_state_performance.py` passed, and `git diff --check` passed.
- The same-input before/after state and HTTP captures above passed. State coverage includes fairness-disabled row skipping, lexical collision precedence, admission atomicity, and observer-verified cleanup after both SQLite `RAISE(FAIL)` and `RAISE(ROLLBACK)` completion-event failures.
- The full `bash scripts/gate.sh` was attempted. Its unittest phase hung in `tests.test_deploy_to_services.DeployToServicesCliTests.test_check_launch_agents_rejects_checkout_paths` (the test has no timeout); it was interrupted after roughly two minutes. The full gate is therefore not claimed green, and this run does not establish that the hang predated the patch.
- Independent `codex-review --mode local --full-access` completed with `No actionable regressions were found`; its focused state/provider/integration checks and benchmark smoke runs passed. The final patch keeps completion cleanup durable before optional event insertion and explicitly closes provider event iterators on terminal/error/buffered paths, logging rare close failures without replacing the original classification.

This worker did not deploy, restart, push, or merge. The CLI smoke did perform the documented idempotent schema-index creation in production; no application rows or configuration files were intentionally changed. The live account-capacity failure remains a separate operational issue until separately fixed and deployed; the gateway savings measured here are local loopback savings and do not explain the observed account wait.

## Ranked follow-ups

1. Roll out and rehearse recovery/account-capacity checks separately; the live `accounts_busy` wait remains the dominant observed latency.
2. Capture and verify the reproducible production release/config marker during the next deployment and rerun direct/Caddy status plus a minimal generation smoke.
3. Resolve stale cancelled Kimi callers and the fleet Spock sync failure before treating cross-host adoption as complete.
