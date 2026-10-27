# DGX discovery recovery, 2026-10-27

- [x] Verify listener at configured address, authenticated catalog, deployed source.
- [x] Inspect callers and find unsafe stale fallback and unreleased waiters.
- [ ] Correct timeout-only fallback, expiry, and single-flight completion.
- [ ] Run regressions and relevant/full checks with captured exit statuses.
- [ ] Promote during a quiet window and verify authenticated catalog/chat.
- [ ] Exercise streaming, tools, measured 50–90K contexts and concurrency four.
- [ ] Record trace outcomes, limitations and source lineage.

Progress: release 125fa917 is live and catalog returned 125 models. Previous
rollback logs include unsupported discovery_* config fields. Health path is not
implemented; use authenticated /v1/models at 100.104.229.62:18100.

Files: lmo/live_alias.py, tests/test_live_alias.py, this plan and ACTIVE_PLAN.md.
Resume: read this plan, inspect git status and live app link before mutations.
Do not treat exit zero from a piped command as pytest/deploy success.
