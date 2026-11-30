# Citadel — Vision

Citadel is the local model control plane for the Enterprise fleet: one place to
discover, route, load, and account for every model we serve ourselves.

## Who it serves

Herald Labs engineers and agents who need local models to be dependable — the
right model answering, RAM-safe, with receipts. Nobody should have to guess
which endpoint is live or whether a benchmark run starved a serving lane.

## What works today

- Read-only catalog discovery from configured OpenAI-compatible endpoints, plus
  static records for cold-but-routeable models.
- OpenAI-compatible proxy surface (`/v1/models`, `/v1/chat/completions`,
  `/v1/completions`) and an admin API (status, catalog refresh, load/warm/
  probe/unload, benchmark leases).
- SQLite state: catalog snapshots, events, leases, request counters, receipts.
- Fleet sync with dry-run/apply receipts and a launchd backstop
  (`ai.enterprise.citadel.fleet-sync`).
- Residency, cooldown, and RAM safety gates.
- The DGX serving route was restored 2026-11-26 and monitoring now verifies
  requests reach the correct model.

## Roadmap

- [ ] Sustained monitoring on the DGX and GLM lanes with alerting on
      wrong-model or starved-route responses
- [ ] Usage intelligence: per-lane token/cost accounting wired into the
      provider-usage reports
- [ ] One-page operator runbook for on-call: what to check when a route 0ms-fails
- [ ] Benchmark lease fairness: prevent suite runs from evicting serving models
