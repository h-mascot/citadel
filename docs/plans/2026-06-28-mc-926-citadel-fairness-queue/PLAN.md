# 2026-06-28 — MC #926 Citadel fairness queue

## Objective
Add Citadel GPT-5.5 admission control so interactive agents keep bounded access while cron/background traffic is capped and queued.

## Context
- Henry asked to continue from the Citadel cron/concurrency audit.
- MC #925 found GPT-5.5 is routeable after stale-counter reconciliation, but still unsafe under shared cap pressure.
- Desired policy: keep GPT-5.5, do not route off it, add queueing/fairness, keep cron pressure low, and verify Kimi/GLM still work.
- The Citadel checkout already contains uncommitted MC #924 attribution/usage changes; this plan builds on that state.

## Assumptions
- Source of truth is `/Users/enterprise/Code/citadel`.
- Live service is `ai.enterprise.citadel` on Enterprise.
- Runtime config can be updated after code tests pass, then service restarted and smoke-tested.

## Steps
- [x] Add config shape for model fairness/queue policy.
- [x] Implement per-model admission checks: global cap, per-caller burst, reserved interactive slots, cron/background cap.
- [x] Add short queue retry loop before returning `model_busy`/`model_throttled`.
- [x] Update GPT-5.5 enterprise config example and live config.
- [x] Add regression tests for fairness and queueing.
- [x] Run focused unit tests.
- [x] Sync to Enterprise, restart Citadel, and run GPT-5.5/Kimi/GLM live smokes.
- [x] Attach evidence to MC #926 and move it to review.

## Acceptance Criteria
- GPT-5.5 route remains healthy through Citadel.
- One caller cannot consume the whole GPT-5.5 lane.
- Cron/background traffic is capped separately from interactive traffic.
- A request can wait briefly for a busy lane instead of immediately failing.
- Busy responses include active callers and fairness/queue context.
- Focused tests pass locally and on Enterprise.
- Live smoke proves GPT-5.5, Kimi K2.7, and GLM 5.2 route after restart.

## Progress Log
- 2026-06-28 15:25 UTC: Plan created for MC #926 after MC API task creation.
- 2026-06-28 15:35 UTC: Added config parsing, fairness admission checks, proxy queue loop, enterprise example policy, and regression tests. Targeted unittest slice passed.
- 2026-06-28 15:41 UTC: Full local workflow suite passed: `python3 -m unittest tests.test_workflow -v` ran 78 tests OK. Also made RAM gate fail closed when metrics are unavailable and thresholds are configured.
- 2026-06-28 15:49 UTC: Pulled the Enterprise-only stale-lease regression into the local mirror, fixed active lease expiry to require both `ts` and payload `started_at` to be stale, and reran the full local suite: 79 tests OK.
- 2026-06-28 17:18 UTC: Synced to Enterprise, restarted `ai.enterprise.citadel`, and ran CTRL full: pytest `88 passed, 3 subtests passed`; unittest gate `84 tests OK`; live admin checks OK.
- 2026-06-28 17:33 UTC: Accepted Codex review P2 and fixed startup active-lease handling: startup clears persisted active leases, hot admission reconciliation is non-deleting. Reran Enterprise CTRL full: pytest `88 passed, 3 subtests passed`; unittest gate `84 tests OK`.
- 2026-06-28 17:45 UTC: Fixed Kimi K2.7 compatibility by honoring `supportsTemperature: false` in the generic OpenAI proxy path. Final gate `84 tests OK`; final Codex review reported no accepted/actionable findings.
- 2026-06-28 17:46 UTC: Final live smokes passed after restart: GPT-5.5 trace `fa4c1aa5-631b-429c-b2cf-2620bb41f487`, Kimi K2.7 trace `588e5651-18a5-449f-8aa1-8bcd48350346`, GLM 5.2 trace `1434086c-51b8-4fd2-9943-6b2753dfb5c0`.

## Files Touched
- `docs/plans/2026-06-28-mc-926-citadel-fairness-queue/PLAN.md`
- `docs/plans/ACTIVE_PLAN.md`
- `lmo/config.py`
- `lmo/cli.py`
- `lmo/fleet_sync.py`
- `lmo/state.py`
- `lmo/server.py`
- `lmo/ram.py`
- `tests/test_workflow.py`
- `config/enterprise.example.json`
- `scripts/ctrl-full-runner.sh`

## Resume Instructions
1. Re-read `docs/plans/ACTIVE_PLAN.md` and this plan.
2. Run `git status --short` in `/Users/enterprise/Code/citadel`.
3. Inspect `lmo/config.py`, `lmo/state.py`, `lmo/server.py`, `tests/test_workflow.py`, and `config/enterprise.example.json`.
4. Continue from the first unchecked step, then verify before reporting completion.
