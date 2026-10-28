# 2026-06-28 — MC #924 GPT-5.5 attribution and usage visibility

## Task
Keep GPT-5.5 routed, add caller attribution, usage visibility, and concurrency control so saturation is debuggable.

## Acceptance criteria
- GPT-5.5 remains routeable through Citadel and has an explicit concurrency policy.
- Citadel request traces include caller attribution from fleet-synced headers and client request/session fields.
- Operators can inspect active and recent usage by caller/model via CLI/API/dashboard.
- Saturation/concurrency errors report active callers and retry guidance.
- Focused tests pass.
- Live Citadel readback proves the route and visibility surface are loaded.

## Checklist
- [x] Inspect existing Citadel request routing/state/fleet-sync code.
- [x] Tighten usage accounting and active-request reconciliation.
- [x] Update tests for attribution/usage/concurrency behavior.
- [x] Run focused tests and JSON/config checks.
- [x] Verify live `/admin/who`, `/v1/models`, and GPT-5.5 smoke.
- [x] Close Mission Control #924 with evidence.

## Files touched
- `lmo/state.py`
- `lmo/server.py`
- `lmo/fleet_sync.py`
- `lmo/cli.py`
- `tests/test_workflow.py`
- `config/enterprise.example.json`
- `docs/plans/ACTIVE_PLAN.md`
- `docs/plans/2026-06-28-mc-924-gpt55-attribution-usage/PLAN.md`

## Progress log
- Started by adopting existing uncommitted implementation in the Citadel checkout.
- Verified current focused unittest suite once: `python3 -m unittest tests.test_workflow -v` passed 73 tests.

## Resume instructions
Re-read this plan, run `git diff`, inspect `lmo/state.py`, `lmo/server.py`, and `lmo/fleet_sync.py`, then continue from the first unchecked item. Before final status, run focused tests and close MC #924 via `mc.sh review` or `mc.sh block`.

- Implemented and verified. Focused unittest suite: `python3 -m unittest tests.test_workflow -v` passed 75 tests. Live GPT-5.5 smoke returned `MC924_OK`, response_model `gpt-5.5`, trace `175cc4bc-40d2-4fad-934b-9aee77e5d9b4` with caller `Book/mc-924-live-smoke/book-hermes` and usage total_tokens=30. Live `/v1/models` shows `azure-openai-responses/gpt-5.5`, `citadel/frontier`, and `citadel/reviewer`. Fleet sync dry-run ok for 6 targets.
