# Enterprise Local Model Orchestrator

A local model control plane for Enterprise: catalog discovery, OpenAI-compatible routing, one-model cold-load/warm residency, benchmark leases, and safe OpenClaw sync dry-runs with receipts.

Status: MVP vertical slice built from the SuperSpec.

## What works now

- Read-only catalog from configured OpenAI-compatible endpoints.
- Static configured model records for cold-but-routeable models when an endpoint is empty/down.
- SQLite state store for catalog snapshots, events, benchmark leases, and receipts.
- Admin API:
  - `GET /admin/status`
  - `GET /admin/catalog`
  - `POST /admin/catalog/refresh`
  - `POST /admin/models/<model-id>/load`
  - `POST /admin/models/<model-id>/warm`
  - `POST /admin/models/<model-id>/unload`
  - `POST /admin/benchmark/lease`
  - `POST /admin/benchmark/release`
- OpenAI-compatible proxy surface:
  - `GET /v1/models`
  - `POST /v1/chat/completions`
- CLI:
  - `lmo catalog`
  - `lmo status`
  - `lmo serve`
  - `lmo model <model-id> load|warm|unload`
  - `lmo lease acquire|release`
  - `lmo sync-openclaw --dry-run --receipt-out <path> --gateway-smoke-url <url>`
  - `lmo smoke --base-url <url>`

## Run

Manual foreground run:

```bash
python3 -m lmo --config config/enterprise.example.json catalog --save
python3 -m lmo --config config/enterprise.example.json serve --host 127.0.0.1 --port 18100
```

Installed macOS service:

- LaunchAgent: `~/Library/LaunchAgents/ai.enterprise.local-model-orchestrator.plist`
- Label: `ai.enterprise.local-model-orchestrator`
- Service port: `127.0.0.1:18100`

Caddy route:

- Caddy LaunchAgent: `~/Library/LaunchAgents/homebrew.mxcl.caddy.plist`
- Caddyfile: `/opt/homebrew/etc/Caddyfile`
- Local model route: `http://localmodels.e:8080` -> `127.0.0.1:18100`
- Local fallback: `http://localhost:18180` -> `127.0.0.1:18100`
- Portless `http://localmodels.e` requires root-managed Caddy on port 80 plus DNS/hosts for `localmodels.e`.

Verify startup/services:

```bash
launchctl print gui/$(id -u)/homebrew.mxcl.caddy
launchctl print gui/$(id -u)/ai.enterprise.local-model-orchestrator
lsof -nP -iTCP:8080 -iTCP:18100 -sTCP:LISTEN
curl --resolve localmodels.e:8080:127.0.0.1 http://localmodels.e:8080/admin/status
```

## Smoke

```bash
python3 -m lmo smoke --base-url http://127.0.0.1:18100
python3 -m lmo sync-openclaw --config config/enterprise.example.json --dry-run \
  --gateway-smoke-url http://127.0.0.1:18100/admin/status \
  --receipt-out /Users/enterprise/output/mc-778/openclaw-sync-dry-run.json
```

## Test

```bash
python3 -m unittest discover -s tests -v
```

## Safety defaults

- Admin and proxy bind to `127.0.0.1` unless explicitly overridden.
- No launchd/service mutation in this MVP without an explicit per-model command.
- Default OpenClaw sync is dry-run only. Non-dry-run exits blocked until live schema/backup/restart gates are approved.
- BenchBoard local runs are lease-gated to one active lease by default.
- Catalog presence, route health, loaded state, and registry exposure are distinct fields.
- No default command targets OrbStack.
