# Citadel speed and quality improvement — 2026-10-03

## Scope and guardrails

- Historical benchmark source: checkout `/Users/enterprise/.codex/worktrees/526c/citadel`, base `8f60b3c`.
- The final production code is the immutable release `94ab84501ea52417bbbd2fb58a07b655c4d35125`, with `/Users/enterprise/Services/Citadel/app` pointing to that release and `DEPLOYED_SHA` matching it. The documentation update is source-only and is not deployed.
- Production runtime configuration is external to the release at `/Users/enterprise/Services/Citadel/runtime/enterprise.example.json`, mode `0600`, SHA-256 `d402ba17f995b3072faecf5fa37700aaf70006d1de1819abc1c386da59a3b535`. The source example config and this external runtime config intentionally remain separate.
- This worker used hermetic loopback benchmarks. An earlier CLI status diagnostic opened the configured production SQLite through normal `StateStore` initialization and idempotently created `idx_model_snapshots_route_model`; no application rows or configuration files were intentionally rewritten. The final deployment gate used temporary state instead of production state.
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

The production entry is launchd `ai.enterprise.citadel` (PID `96972` when checked read-only), running Python 3.14.7 with `--config /Users/enterprise/Services/Citadel/runtime/enterprise.example.json`, working directory `/Users/enterprise/Services/Citadel/app`, and release symlink marker `94ab84501ea52417bbbd2fb58a07b655c4d35125`. The fleet-sync process was PID `5582`; its launchd `WatchPaths` points to the same external runtime config. The request path is:

```text
ThreadingHTTPServer → auth/alias/model lookup → StateStore admission/fairness
  → configured upstream or Codex app-server provider
  → stream/trace completion and lease cleanup

admin/status and the status UI are separate read/status paths.
```

The benchmark exercises the gateway path with a fresh temporary SQLite store and fake loopback upstream; it does not replay the live 1,580,363-event database. No startup, UI-rendering, accessibility, or browser-navigation improvement was measured.

## Final rollout and production verification

- Release `94ab84501ea52417bbbd2fb58a07b655c4d35125` was promoted after the full pre-deploy gate. The staged release contained 145 tracked Git paths, all exact matches for the immutable release blob set. Both launchd plists use the external runtime config; the service plist has no `WatchPaths`, while fleet-sync watches the external config.
- The protected rollback material is under `/Users/enterprise/Services/Citadel/backups/rollout-20261003T120327Z` (directory mode `0700`, manifest mode `0600`). The rollback entry point is:

  ```text
  CITADEL_RUNTIME_CONFIG=/Users/enterprise/Services/Citadel/runtime/enterprise.example.json \
  bash scripts/deploy-to-services.sh rollback \
    --service-root /Users/enterprise/Services/Citadel \
    --runtime-config /Users/enterprise/Services/Citadel/runtime/enterprise.example.json
  ```

- Direct `/admin/status` and Caddy `/admin/status` returned HTTP 200. Caddy `/v1/models` returned HTTP 200 with 145 models, while unauthenticated `/v1/models` returned HTTP 401.
- `citadel/sol` streamed successfully and resolved to `openai-codex/gpt-5.6-sol`; `citadel/gpt61-sol` completed non-streaming successfully and resolved to `openai-codex/gpt-6.1-sol`. The sanitized live traces and process evidence are recorded in the [code verification](/Users/enterprise/.agents/geordi/ledgers/citadel-rollout-20261003-code-verification.json), [HTTP verification](/Users/enterprise/.agents/geordi/ledgers/citadel-rollout-20261003-http-verification.json), [process verification](/Users/enterprise/.agents/geordi/ledgers/citadel-rollout-20261003-process-verification.json), and [live acceptance](/Users/enterprise/.agents/geordi/ledgers/citadel-rollout-20261003-live-acceptance.json) records.
- The bounded post-restart acceptance window completed 20 requests: 18 successes and 2 finite-window Azure `gpt-5.6-luna` upstream rate limits (`429`). No new lock-error occurrences were observed; stale leases were gone, and the one active request observed at capture time was current work.
- The final focused correction set passed 20 tests. The full pre-deploy pytest gate passed 696 tests, 2 skips, and 275 subtests. `scripts/gate.sh` now uses temporary state and authenticated live checks; the final deployment used the already-passed full gate before promotion.

### Cross-host status and diagnostic hygiene

- On Scotty's `castlemascot-r1`, the cancelled Kimi fallback was removed and the fallback hot reload completed. Both the default and main-agent fallback lists are now `[openai/gpt-5.5, citadel-frontier/zai/glm-5.2]`; the retained backup and health evidence are separate from this report.
- Spock's Tailscale SSH remains policy-denied. No alternate route was used, so that cross-host follow-up remains open.
- During investigation, an overbroad config/process-environment diagnostic exposed credential values in private tool output. No values are included in this report or its linked artifacts, and no credential rotation was performed.

## Incident addendum: credential-helper recovery

- Causal evidence separates two incidents. Before the production rollout, the GLM helper timed out at `10:39Z` when invoked through Homebrew Bash; the same helper resolved through `/bin/bash`. After the rollout, the Azure helper began failing at `14:30:26Z` because Ada no longer had any of the retired OpenClaw candidate files; there were 54 such failures by `15:00Z`.
- The local main helper paths were activated by a clean fast-forward to `4905db6` at `2026-10-03T15:08:04Z`. The Azure helper now reads the current Hermes provider key first and retains the old OpenClaw fallback; the core Citadel release remains `94ab84501ea52417bbbd2fb58a07b655c4d35125`.
- Read-only checks of the absolute main-path helpers succeeded with output suppressed: Azure `exit=0` in 1.088 seconds and Hermes `exit=0` in 0.039 seconds. No service restart, release-symlink change, runtime-config edit, credential edit, or secret output was involved. These helper checks do not establish that all upstream routes are healthy; HTTP acceptance and broader route health remain separate evidence.
- Finite post-activation HTTP acceptance, with one authenticated request per route and no retries, returned HTTP 200 for Azure `gpt-5.6-luna` in 2.53 seconds and ZAI `glm-5.3` in 3.01 seconds; both returned the expected `CITADEL_OK` body. This confirms those two paths only. An earlier Astra smoke returned `429 model_busy`, although successful Astra traffic was also observed; all routes are not claimed healthy.

## Implemented changes

- `StateStore.try_begin_request` reconciles one model's active count and persists the admission writes in one StateStore transaction, skips active-row JSON decoding when fairness is disabled, and writes `request_started` in the same transaction; this is not a cross-connection snapshot guarantee.
- `StateStore.end_request` commits lease deletion/counter cleanup before the optional `request_finished` event, so event-write failure cannot strand capacity; event recording remains a separate durable commit.
- `StateStore.find_model` plus a `route_model` index replaces full-catalog JSON decoding for request routing while preserving the old lexicographic collision precedence.
- Added rollback, fairness, collision, observer-verified `RAISE(FAIL)`/`RAISE(ROLLBACK)`, and next-admission regression tests.
- A real `iter_turn_events` generator stayed suspended holding the transport `RLock` after terminal response/close. The provider now explicitly closes the event iterator before active-turn release on terminal, typed/error, disconnect, and buffered exits; post-output failures remain accepted/non-replayable, and rare close failures are logged without replacing the original classification.

## Verification

- Historical focused baseline: `python3 -m unittest tests.test_codex_provider tests.test_state_performance tests.test_workflow tests.test_citadel_2026_07_02_hardening -q` passed 135 tests, and the same-input before/after state and HTTP captures above passed.
- The final focused correction set passed 20 tests in 14.310 seconds. The full pre-deploy pytest gate passed 696 tests, 2 skips, and 275 subtests in 184.29 seconds.
- The original gate hang was in Homebrew Bash heredoc handling; moving inline Python into helper files resolved it. A separate macOS git-archive/tar broken-pipe failure was resolved with file-backed archive creation and extraction. The HTTP-response-before-cleanup test race now waits for actual `end_request` completion, and the stale DeepSeek assertion now matches the unchanged configured backend.
- Independent review found no actionable deployment-diff regressions. The final patch keeps completion cleanup durable before optional event insertion and explicitly closes provider event iterators on terminal/error/buffered paths, logging rare close failures without replacing the original classification.

Deployment and restart were completed for the production release; no push was made. This report update is documentation-only and is not deployed. The CLI diagnostic's idempotent schema-index creation remains disclosed above; the final gate used temporary state. The live Azure account-capacity rate limits remain a separate operational issue, and the gateway savings measured here are local loopback savings rather than an attribution of upstream latency.

## Ranked follow-ups

1. Monitor upstream provider quota and account capacity, especially the finite-window Azure `gpt-5.6-luna` `429`s; these remain outside the local gateway patch.
2. Preserve and rehearse the external-config rollback path using `/Users/enterprise/Services/Citadel/backups/rollout-20261003T120327Z` and the command recorded above.
3. Treat cross-host adoption as only partially complete: Scotty's Kimi cleanup and fallback hot reload are complete, while Spock's SSH route remains policy-denied.
