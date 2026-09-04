# MTPLX governed unload receipt

- [x] Inspect wrapper, receipt schema, and focused route tests.
- [x] Add deterministic RED regressions for supervised MTPLX shutdown and fail-closed cases.
- [x] Run the focused regression suite on the base behavior and capture RED output.
- [x] Implement the minimum supervised launch and controlled-shutdown predicate.
- [x] Run focused tests, syntax/diff checks, CTRL gate, secret scan, and Codex review.
- [x] Commit locally on `fix/qwen38-mtplx-clean-shutdown`.

## Review

Implemented and verified on 2026-08-18.

- RED on base: 3 failed, 1 passed in the four new lifecycle regressions; controlled mapped `143` exited `143`, parent PID was absent, and SIGSEGV metadata was absent.
- Focused suite: `17 passed, 6 subtests passed`.
- CTRL: final worktree `182 passed, 1 skipped`; immutable base `177 passed, 1 skipped`; both gates exited `0`.
- Codex review: final helper exited `0` with no accepted/actionable findings. One real race finding was fixed by requiring signal forwarding before controlled normalization.
- Baseline review record: secret-pattern diff scan had no matches; plist/config were untouched at that stage.

## Exact-commit review follow-up

- [x] Add and run a RED P1 nested-watchdog reaping regression on `b81b335` (`137 != 0`, 1 failed, 17 deselected).
- [x] Implement named MTPLX 2.8.3 timeout ordering and packaging `ExitTimeOut`.
- [x] Add and run a RED P2 first-forwarded-signal latching regression on `b81b335` (`None != SIGTERM`, 1 failed, 19 deselected).
- [x] Implement exact forwarded-signal classification and receipt reporting.
- [x] Rerun focused tests, syntax/plist checks, CTRL, diff/secret scans, and fresh Codex review.
- [x] Amend the existing local commit only after all gates are clean; do not push.

### Exact-commit review results

- Timeout ordering: MTPLX 2.8.3 ladder `6.5s` < Citadel `10.0s` < launchd `ExitTimeOut=15s`; `RunAtLoad=false` and `KeepAlive=false` unchanged.
- P1 GREEN: slow nested-watchdog fixture reaped its grandchild and returned controlled `143` (`1 passed`).
- P2 GREEN: first successfully forwarded signal remains authoritative across a later unforwarded signal (`2 passed`).
- Focused suite: `20 passed, 6 subtests passed`; py_compile and plist lint passed.
- CTRL: `185 passed, 1 skipped`; gate exited `0`.
- Fresh Codex review: exit `0`, no accepted/actionable findings; review helper full suite `185 passed, 1 skipped, 11 subtests passed`.
- Changed-lines secret-pattern scan: no secret material found.

## P3 intelligent failover router (2026-09-02)

- [x] Add RED tests for the seven Sol-medium BLOCK counterexamples.
- [x] Implement the smallest bounded router repairs without changing legacy/observe behavior.
- [x] Enforce secondary readiness, throttle, and fairness gates fail-closed with lease cleanup.
- [x] Run router, planner/config, compile, and diff checks.

### Review

- Repaired observe status preservation, exhausted-budget counting, gate ordering/lease cleanup,
  invalid result fail-closed normalization, committed mapping propagation, bounded/redacted
  traces, and deterministic all-rate-limit retry metadata.
- Focused router suite: 31 tests passed. Planner/config regressions: 97 tests passed.
- `py_compile` and `git diff --check` passed. No staging, commit, push, deploy, restart,
  credential access, or P4+ changes performed.

## P3 final acquire-attempt lease repair (2026-09-02)

- [x] Add RED regressions for denied and malformed acquire-attempt mappings retaining a lease.
- [x] Confirm the three regressions fail before the router fix.
- [x] Read mapping leases before validation and release non-None leases on denied/malformed mappings.
- [x] Run router/planner/config suites, py_compile, diff checks, and HEAD/staging invariants.
- [x] Complete Jeff Dean review and record exact counts/files without staging or committing.

### Review

- RED: targeted regression ran 1 test with 3 failing subtests on the base behavior.
- GREEN: targeted regression ran 1 test with 3 passing subtests after the fix.
- Suites: router `36` tests, planner `72` tests, config `25` tests; all passed.
- `py_compile` passed for `lmo/failover_router.py`, `lmo/failover.py`, `lmo/config.py`,
  `tests/test_failover_router.py`, `tests/test_failover_planner.py`, and
  `tests/test_failover_config.py`.
- `git diff --check` passed; HEAD is `03970a9d6337311c28eee564972fd6a5752f03b7`;
  staged count is `0`.
- Jeff Dean review: the branch-local cleanup is minimal, maintainable, and preserves
  existing GateDecision and legacy behavior. UI review was not applicable.

## P4 commitment guard and streaming safety (2026-09-02)

- [x] Read the authoritative P4 requirements and cited evidence, plus README.md,
  ACTIVE_PLAN.md, the existing P3 router boundary, and focused tests.
- [x] Add focused commitment, streaming, client-disconnect, and idempotency tests.
- [x] Demonstrate RED before implementation: the focused discovery reported one
  import error for the missing `CommitGuard` symbol.
- [x] Implement the bounded monotonic commitment guard, first-complete-event header
  holding, no-second-status behavior, tool-output replay prohibition, client-disconnect
  cancellation, ambiguous timeout handling, and same-domain idempotent replay contract.
- [x] Run the exact P4 proof and P1-P3 regression suites, compile, diff, and invariants.

### Review

- GREEN: `test_failover_streaming.py` 13 tests; P1-P3 regressions were router 36,
  planner 72, and config 25 tests; all passed.
- `py_compile` and `git diff --check` passed. HEAD remains
  `03970a9d6337311c28eee564972fd6a5752f03b7`; the index remains empty; branch remains
  `codex/intelligent-failover`.
- P4 changes are limited to `lmo/failover_router.py` and the new
  `tests/test_failover_streaming.py`; this task record is the only documentation edit.
  Existing dirty P1-P3 WIP remains untouched.
- Jeff Dean review: the P4 boundary is cohesive and request-local, preserves the
  existing P3 accounting/gate `finally` paths, bounds held stream data and registry
  state, and keeps trace fields value-only/redacted. UI review was not applicable.
- The advisory review helper could not provide a clean test-backed review because its
  nested runner selected Python 3.9 for the existing `slots=True` WIP; its reported
  findings were pre-existing P1-P3 scope and were left unchanged.
- No staging, commit, push, deploy, restart, credential access, or P5+ work performed.

## P11 documentation and aggregate proof (2026-09-02)

- [x] Document disabled and observe-only configuration examples for Codex
  app-server profiles, account pools, and request-local failover.
- [x] Document the boundary between ChatGPT OAuth/Codex app-server profiles and
  OpenAI Platform API-key endpoints, including independent quotas and billing.
- [x] Document process, credential, streaming, and rollout safety expectations,
  plus the aggregate focused proof commands.
- [x] Record current test-injection-only limitations, separate Codex/failover
  rollout tracks, and explicit production blockers whose architecture and
  thresholds remain decisions required before P12.
- [x] Run the failover and Codex focused suites with `ResourceWarning` fatal,
  the auth-file absence check, `git diff --check`, compile, and worktree
  invariants.

### Review

P11 changes are documentation-only: `docs/intelligent-failover.md`, this task
record, and the README link. Examples are intentionally disabled or
observe-only and contain no credentials. No P12+ work, staging, commit, push,
deploy, restart, or auth-home access was performed.
