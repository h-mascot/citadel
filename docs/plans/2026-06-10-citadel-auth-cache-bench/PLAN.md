# Plan: Citadel auth-header/API-key cache + fair p50/p95 benchmark rerun

**Task:** MC #826
**Date:** 2026-06-10
**Owner:** Book (Hermes, /Users/enterprise/.hermes)
**Repo:** /Users/enterprise/Code/citadel (canonical, Enterprise)

## Goal
Make Citadel's per-endpoint auth-header/API-key cache the universal source of truth for every code path that talks to a provider (proxy, sync-fleet, sync-openclaw, smoke, raw smoke), and rerun `bench_direct_vs_citadel.py` with repeated randomized trials to produce fair p50/p95 numbers across rows where both direct and Citadel returned 200.

## Why now
TodayDo + DailyReview flagged this as the gate for making cloud routes the default. Auth resolution currently costs a `subprocess.run` per request (Pioneer requires `ssh ada ...`), which would dominate the p50 vs direct. Cached auth brings Citadel's per-request overhead down to a single in-process dict lookup.

## Scope
1. `lmo/auth.py` — add `hits`/`misses`/`invalidations` counters to `AuthCache`, expose `stats()` and `reset_stats()`.
2. `lmo/fleet_sync.py` — `sync_fleet()` accepts and propagates an `auth_cache` so catalog discovery + per-target health reuses cached keys. Default behavior unchanged when not passed.
3. `lmo/catalog.py` — `discover_catalog()` already supports an `auth_cache` arg, but pass-through needs an idempotent no-op when `auth_cache_ttl_seconds <= 0` (already true).
4. `lmo/cli.py` — `cmd_sync_fleet`, `cmd_sync_openclaw`, `cmd_smoke`, `cmd_catalog` all build and pass an `AuthCache()` instance so the shared instance is used inside the CLI process. After smoke runs, print `auth_cache_stats` in the receipt so we have a receipt.
5. `scripts/bench_direct_vs_citadel.py` — extend to repeated randomized trials. For each model × trial pair, fire one direct and one citadel call in randomized order. Then compute p50/p95 across rows where BOTH returned 200. Keep CSV+JSON artifacts.
6. `tests/test_workflow.py` — add tests:
   - `test_auth_cache_stats_track_hits_misses_invalidations`
   - `test_sync_fleet_reuses_cached_auth_across_targets`
   - `test_smoke_reports_auth_cache_stats`
   - `test_bench_reports_p50_p95_for_both_ok_rows` (unit test the p50/p95 math without hitting network)
7. Run full pytest, confirm 36 + new tests all pass.
8. Live verification on Enterprise: `citadel sync-fleet --no-dry-run --receipt-out ...`, `citadel smoke`, `python scripts/bench_direct_vs_citadel.py` with N=5 trials × 9 models. Capture CSV/JSON.
9. Commit on the citadel dev branch, push, reload `ai.enterprise.citadel` LaunchAgent, re-verify.
10. Close task via `mc.sh review 826 "..."` with paths/evidence.

## Files touched
- `lmo/auth.py`
- `lmo/fleet_sync.py`
- `lmo/cli.py`
- `scripts/bench_direct_vs_citadel.py`
- `tests/test_workflow.py`
- `docs/plans/2026-06-10-citadel-auth-cache-bench/PLAN.md` (this file)

## Acceptance criteria
- [ ] `AuthCache.stats()` returns a dict with `hits`, `misses`, `invalidations`.
- [ ] `sync_fleet` receipt includes `auth_cache_stats` block.
- [ ] `citadel smoke --include-auth-stats` (or its receipt path) reports cache hits > 0 after a second invocation.
- [ ] `bench_direct_vs_citadel.py` writes CSV+JSON with one row per (model, trial, route), and emits a summary line with `p50`/`p95` for direct_ms, citadel_ms, and delta_ms filtered to both-200 rows.
- [ ] New tests pass; no existing test regresses.
- [ ] Live bench artifact present at `output/mc-826/bench-direct-vs-citadel-*.csv` and `.json` with a one-line summary emitted at end.

## Resume instructions
- Re-read this PLAN if context compacts.
- Continue from the first unchecked box under "Acceptance criteria".
- Re-verify launchctl + curl `/admin/status` after any restart.

## Progress log
- 2026-06-10T20:40Z — Surveyed repo. AuthCache with TTL + invalidation already in place; gap is sync_fleet/cli don't pass it, and bench is single-trial.
