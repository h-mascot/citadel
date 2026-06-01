# Enterprise Local Model Orchestrator Build Plan

## Goal
Build from the SuperSpec in thin, testable slices.

## Source
- SuperSpec index: http://100.104.229.62:3000/docs/source/crew-home/Output/Book/super-spec/local-model-orchestrator/index.md
- MC task: #778

## Slices

- [x] Slice 1: read-only catalog and model records.
- [x] Slice 2: SQLite state/events/leases.
- [x] Slice 3: Admin API + `/v1/models` proxy surface.
- [x] Slice 4: `/v1/chat/completions` pass-through route.
- [x] Slice 5: CLI commands and dry-run OpenClaw sync report.
- [x] Slice 6: residency admin actions for warm/load/unload. Warm verified on `ollama/llama3.2:3b`; load/unload require explicit per-model command policy.
- [ ] Slice 7: backup+hash+gateway-smoke OpenClaw sync apply mode.

## Resume notes
Run `python3 -m unittest discover -s tests -v`, then `python3 -m lmo catalog --config config/enterprise.example.json`.
