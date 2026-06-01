# Enterprise Local Model Orchestrator Build Plan

## Goal
Build from the SuperSpec in thin, testable slices.

## Source
- SuperSpec index: http://100.104.229.62:3000/docs/source/crew-home/Output/Book/super-spec/local-model-orchestrator/index.md
- Local spec: /Users/enterprise/output/super-spec/2026-05-31-enterprise-local-model-orchestrator.md
- Hardening spec: /Users/enterprise/output/super-spec/2026-05-31-enterprise-local-model-orchestrator-pro-hardening.md
- MC task: #778

## Slices

- [x] Slice 1: read-only catalog and model records.
- [x] Slice 2: SQLite state/events/leases.
- [x] Slice 3: Admin API + `/v1/models` proxy surface.
- [x] Slice 4: `/v1/chat/completions` pass-through route.
- [x] Slice 5: CLI commands and dry-run OpenClaw sync report.
- [x] Slice 6: one-model cold-load/warm residency path for configured static models.
- [x] Slice 7: BenchBoard single active lease gate via CLI/API.
- [x] Slice 8: OpenClaw sync dry-run receipt with config hash and gateway smoke.
- [ ] Future: live OpenClaw apply mode with schema-confirmed backup, mutation, validation, restart, and rollback gate.
- [ ] Future: idle TTL background reaper and launchd production service install.

## Progress log
- 2026-06-01: MVP repo exists at /Users/enterprise/Code/enterprise-local-model-orchestrator.
- 2026-06-01: Added cold static model catalog state, one-model `ensure_ready` load/health/warm path, structured proxy 503s, model admin actions, status/model/smoke CLI commands, OpenClaw dry-run receipt hashing and gateway smoke.
- 2026-06-01: Added regression tests for static cold models, cold-load proxy, benchmark lease conflict, and OpenClaw dry-run receipt/smoke.

## Files touched
- /Users/enterprise/Code/enterprise-local-model-orchestrator/lmo/config.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/lmo/catalog.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/lmo/state.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/lmo/residency.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/lmo/server.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/lmo/cli.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/tests/test_workflow.py
- /Users/enterprise/Code/enterprise-local-model-orchestrator/config/enterprise.example.json
- /Users/enterprise/Code/enterprise-local-model-orchestrator/README.md

## Resume notes
Run `python3 -m unittest discover -s tests -v`, then live smoke with `python3 -m lmo catalog --config config/enterprise.example.json --save`, start `python3 -m lmo serve --config config/enterprise.example.json --host 127.0.0.1 --port 18100`, then curl `/v1/models` and run `lmo sync-openclaw --dry-run --gateway-smoke-url ... --receipt-out ...`.
