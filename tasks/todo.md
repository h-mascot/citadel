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
