# Enterprise Local Model Orchestrator

A local model control plane for Enterprise: catalog discovery, OpenAI-compatible routing, one-model cold-load/warm residency, benchmark leases, safe OpenClaw sync dry-runs/apply gates with receipts, and launchd daemon packaging.

Status: MVP vertical slice built from the SuperSpec.

## What works now

- Read-only catalog from configured OpenAI-compatible endpoints.
- Static configured model records for cold-but-routeable models when an endpoint is empty/down.
- SQLite state store for catalog snapshots, events, benchmark leases, request counters, and receipts.
- Admin API:
  - `GET /admin/status`
  - `GET /admin/catalog`
  - `POST /admin/catalog/refresh`
  - `POST /admin/models/<model-id>/load`
  - `POST /admin/models/<model-id>/warm`
  - `POST /admin/models/<model-id>/probe`
  - `POST /admin/models/<model-id>/unload`
  - `POST /admin/benchmark/lease`
  - `POST /admin/benchmark/release`
- OpenAI-compatible proxy surface:
  - `GET /v1/models`
  - `POST /v1/chat/completions`
  - `POST /v1/completions`
- Residency:
  - request active-count and `last_used_at` tracking
  - per-policy concurrency guard with `429 model_busy`
  - RAM gate before cold load and benchmark lease
  - Ollama-native load/warm/unload using `/api/generate` `keep_alive`
  - Ollama residency verification using `/api/ps`
  - idle TTL reaper that unloads idle models when policy allows
- CLI:
  - `lmo catalog`
  - `lmo status`
  - `lmo serve`
  - `lmo model <model-id> load|warm|probe|unload`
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
- Service listener: `100.104.229.62:18100` on Enterprise's Tailscale IP.

Caddy route:

- Gateway Caddy host: Enterprise / `100.104.229.62`
- Gateway service: Homebrew LaunchAgent `homebrew.mxcl.caddy`
- Gateway Caddyfile: `/opt/homebrew/etc/Caddyfile`
- Local model route: `http://localmodels.e` -> `http://100.104.229.62:18100`
- Client machines should resolve `localmodels.e -> 100.104.229.62`.
- Stale clients resolving aliases to Ada `100.106.69.9` are temporarily forwarded by Ada's non-Caddy `systemd-socket-proxyd` compatibility listener to Enterprise Caddy.

Verify startup/services:

```bash
launchctl print gui/$(id -u)/homebrew.mxcl.caddy
launchctl print gui/$(id -u)/ai.enterprise.local-model-orchestrator
lsof -nP -iTCP:80 -iTCP:18100 -sTCP:LISTEN
curl --resolve localmodels.e:80:100.104.229.62 http://localmodels.e/admin/status
```

## Smoke

```bash
# Manual foreground service, if you started it with --host 127.0.0.1:
# python3 -m lmo smoke --base-url http://127.0.0.1:18100
# Installed Enterprise LaunchAgent:
python3 -m lmo smoke --base-url http://100.104.229.62:18100
python3 -m lmo sync-openclaw --config config/enterprise.example.json --dry-run \
  --proxy-base-url http://100.104.229.62:18100/v1 \
  --gateway-smoke-url http://100.104.229.62:18100/admin/status \
  --receipt-out /Users/enterprise/output/mc-778/openclaw-sync-dry-run.json
```

## Test

```bash
python3 -m unittest discover -s tests -v
```

## Safety defaults

- Admin and proxy bind to `127.0.0.1` unless explicitly overridden.
- Launchd packaging is included under `packaging/launchd/`; this build does not load/unload launchd automatically.
- Default OpenClaw sync is dry-run only. Apply requires `--no-dry-run`, an existing config path, non-empty exposed catalog, backup creation, SHA256 receipt fields, and passing gateway smoke before/after mutation.
- Non-Ollama real load/unload commands remain blocked until exact safe commands are configured; see `docs/command-policy.md`.
- Ollama models are loaded/warmed/unloaded through native Ollama APIs (`/api/generate` with `keep_alive`, verified by `/api/ps`) rather than killing the Ollama service.
- BenchBoard local runs are lease-gated to one active lease by default and blocked when RAM gates fail.
- Catalog presence, route health, loaded state, request activity, and registry exposure are distinct fields.
- No default command targets OrbStack.
