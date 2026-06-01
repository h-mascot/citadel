# Enterprise Local Model Orchestrator

A local model control plane for Enterprise: catalog discovery, OpenAI-compatible routing, benchmark leases, and safe OpenClaw sync dry-runs.

Status: MVP vertical slice.

## What works now

- Read-only catalog from configured OpenAI-compatible endpoints.
- SQLite state store for catalog snapshots, events, and benchmark leases.
- Admin API:
  - `GET /admin/status`
  - `GET /admin/catalog`
  - `POST /admin/catalog/refresh`
  - `POST /admin/benchmark/lease`
  - `POST /admin/benchmark/release`
- OpenAI-compatible proxy surface:
  - `GET /v1/models`
  - `POST /v1/chat/completions`
- CLI:
  - `lmo catalog`
  - `lmo serve`
  - `lmo lease acquire|release`
  - `lmo sync-openclaw --dry-run`
- Residency admin actions:
  - `POST /admin/models/<model-id>/warm`
  - `POST /admin/models/<model-id>/load`
  - `POST /admin/models/<model-id>/unload`
  - load/unload execute only explicit command arrays from policy; no command means no-op refusal.

## Run

```bash
python3 -m lmo catalog --config config/enterprise.example.json
python3 -m lmo serve --config config/enterprise.example.json --host 127.0.0.1 --port 18100
```

## Test

```bash
python3 -m unittest discover -s tests -v
```

## Safety defaults

- No launchd/service mutation in this MVP.
- OpenClaw sync is dry-run only unless future code adds backup+hash+smoke gates.
- BenchBoard local runs are lease-gated to one active lease by default.
- Catalog presence, route health, and loaded/residency state are distinct fields.
