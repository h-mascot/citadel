# Citadel Fleet Sync + UI Plan — 2026-06-03

## Objective

Make Citadel the fleet model source of truth:

- add Citadel provider/model list to Book/Hermes and OpenClaw agents Ada, Spock, Scotty, Zora
- add daily automated fleet sync with health check receipts
- add simple Citadel one-page UI showing service/catalog/fleet sync health

## Scope

- Citadel repo: `/Users/enterprise/Code/citadel`
- Citadel service: launchd `ai.enterprise.citadel`, `100.104.229.62:18100`
- Caddy route: `http://citadel.e` / `http://localmodels.e`
- Fleet targets:
  - Enterprise OpenClaw main local
  - Book Hermes local
  - Ada via SSH `ada`
  - Spock via SSH `spock`
  - Scotty via SSH `scotty`
  - Zora via SSH `mascotm3` with `~/.openclaw-zora`

## Tasks

- [ ] Inspect current Citadel code/test layout.
- [ ] Implement sync receipt/status layer and tests.
- [ ] Implement one-page UI and API endpoint.
- [ ] Implement fleet sync script or CLI with backups/receipts.
- [ ] Install daily launchd job.
- [ ] Run immediate fleet sync.
- [ ] Verify config readback on all agents.
- [ ] Verify UI/API and Citadel route smoke.

## Safety

- Backup every config before mutation.
- Do not remove legacy providers yet; add Citadel alongside them for rollback.
- Do not change runtime versions.
- Do not expose secrets in receipts.

## Progress Log

- Created plan.
