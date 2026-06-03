# Citadel OpenClaw Model Categories — 2026-06-03

## Goal

Spock's OpenClaw provider picker showed one large `citadel` provider bucket. Implement Citadel-backed category buckets in the fleet sync output so OpenClaw agents get smaller provider groups.

## Tasks

- [x] Add bucket rendering in `lmo/fleet_sync.py`.
- [x] Prune stale `citadel*` provider/model refs during sync.
- [x] Add tests for category buckets and stale ref removal.
- [x] Run gates.
- [x] Apply fleet sync and verify Spock readback.

## Result

Implemented OpenClaw provider buckets:

- `citadel` / `citadel-daily`: 11 models
- `citadel-frontier`: 12 models
- `citadel-code`: 32 models
- `citadel-local-fast`: 11 models
- `citadel-local-large`: 28 models
- `citadel-experimental`: 4 models
- `citadel-all`: 61 models

## Verification

- `python3 -m pytest -q` → 20 passed
- `bash scripts/gate.sh` → OK; catalog 61
- `python3 -m lmo --config config/enterprise.example.json sync-fleet --no-dry-run` → ok true
- Spock readback from `~/.openclaw/agents/main/agent/models.json` and `~/.openclaw/openclaw.json` shows 8 Citadel buckets with the counts above.
- Restarted Spock `openclaw-gateway.service` successfully; new PID `1563240`.
