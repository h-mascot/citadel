# Citadel

Citadel is Enterprise's local model control plane: catalog discovery, OpenAI-compatible routing, model residency/cooldown, benchmark leases, RAM safety gates, safe OpenClaw sync dry-runs/apply receipts, and launchd daemon packaging.

Status: MVP vertical slice built from the Enterprise Local Model Orchestrator SuperSpec, renamed to Citadel.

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
  - `GET /` one-page Citadel status UI
  - `GET /v1/models`
  - `POST /v1/chat/completions`
  - `POST /v1/completions`
- Fleet sync:
  - `GET /admin/fleet-sync`
  - `citadel sync-fleet --dry-run|--no-dry-run`
  - `citadel model onboard <model-id> --apply --yes` immediately syncs the newly configured model and exposed aliases into configured fleet targets; incomplete propagation returns non-zero with a partial receipt
  - LaunchAgent `ai.enterprise.citadel.fleet-sync` watches `config/enterprise.example.json`, retries every 600 seconds, and keeps the daily 04:20 sync as a backstop; idempotent no-ops preserve configs and backups
  - sync mutates catalog/allowlist files directly and does not itself restart agent gateways; runtime adoption must be verified separately
- Residency:
  - request active-count and `last_used_at` tracking
  - per-policy concurrency guard with `429 model_busy`
  - RAM gate before cold load and benchmark lease
  - Ollama-native load/warm/unload using `/api/generate` `keep_alive`
  - Ollama residency verification using `/api/ps`
  - idle TTL reaper that unloads idle models when policy allows
- CLI:
  - `citadel catalog`
  - `citadel status`
  - `citadel serve`
  - `citadel model <model-id> load|warm|probe|unload`
  - `citadel lease acquire|release`
  - `citadel sync-openclaw --dry-run --receipt-out <path> --gateway-smoke-url <url>`
  - `citadel smoke --base-url <url>`
  - compatibility alias: `lmo` / `python3 -m lmo`

## Run

Manual foreground run:

```bash
python3 -m lmo --config config/enterprise.example.json catalog --save
python3 -m lmo --config config/enterprise.example.json serve --host 127.0.0.1 --port 18100
```

Installed macOS service:

- LaunchAgent: `~/Library/LaunchAgents/ai.enterprise.citadel.plist`
- Label: `ai.enterprise.citadel`
- Service listener: `100.104.229.62:18100` on Enterprise's Tailscale IP.
- State path: `/Users/enterprise/.citadel/state.sqlite`

Caddy route:

- Gateway Caddy host: Enterprise / `100.104.229.62`
- Gateway service: Homebrew LaunchAgent `homebrew.mxcl.caddy`
- Gateway Caddyfile: `/opt/homebrew/etc/Caddyfile`
- Primary route: `http://citadel.e` -> `http://100.104.229.62:18100`
- Compatibility route: `http://localmodels.e` -> `http://100.104.229.62:18100`
- Client machines should resolve `citadel.e -> 100.104.229.62`.
- Stale clients resolving aliases to Ada `100.106.69.9` are temporarily forwarded by Ada's non-Caddy `systemd-socket-proxyd` compatibility listener to Enterprise Caddy.

Verify startup/services:

```bash
launchctl print gui/$(id -u)/homebrew.mxcl.caddy
launchctl print gui/$(id -u)/ai.enterprise.citadel
lsof -nP -iTCP:80 -iTCP:18100 -sTCP:LISTEN
curl --resolve citadel.e:80:100.104.229.62 http://citadel.e/admin/status
```

## Smoke

```bash
# Manual foreground service, if you started it with --host 127.0.0.1:
# python3 -m lmo smoke --base-url http://127.0.0.1:18100
# Installed Enterprise LaunchAgent:
python3 -m lmo smoke --base-url http://100.104.229.62:18100
python3 -m lmo sync-fleet --config config/enterprise.example.json --no-dry-run
python3 -m lmo sync-openclaw --config config/enterprise.example.json --dry-run \
  --proxy-base-url http://100.104.229.62:18100/v1 \
  --gateway-smoke-url http://100.104.229.62:18100/admin/status \
  --receipt-out /Users/enterprise/output/mc-778/citadel-openclaw-sync-dry-run.json
```

Fleet sync receipt:

```bash
cat /Users/enterprise/.citadel/fleet-sync/latest.json
launchctl print gui/$(id -u)/ai.enterprise.citadel.fleet-sync
```

Onboarding and retry behavior:

```bash
python3 -m lmo --config config/enterprise.example.json model onboard <model-id> --apply --yes
```

The onboarding receipt includes `fleet_sync`. It is marked `skipped` with reason `no_fleet_sync_targets` for a generic config, `ok: true` after complete propagation, and `partial: true` with a non-zero exit when the Citadel config applied but a fleet target failed. The fleet-sync LaunchAgent also reacts to edits of `config/enterprise.example.json` and retries on a bounded 600-second interval; the daily 04:20 trigger remains a backstop. Fleet sync mutates catalog and allowlist files but does not itself restart agent gateways; runtime adoption must be verified separately.

## Test / gate

```bash
python3 -m unittest discover -s tests -v
bash scripts/gate.sh
```

## Intelligent failover and Codex app-server

Configuration examples, provider and billing boundaries, and safe rollout
guidance are in [docs/intelligent-failover.md](docs/intelligent-failover.md).
Keep Codex profiles and account pools disabled until their executable, argv,
and external auth-home boundaries have been reviewed.

## Safety defaults

- Admin and proxy bind to `127.0.0.1` unless explicitly overridden.
- Launchd packaging is included under `packaging/launchd/`; this build does not load/unload launchd automatically.
- Default OpenClaw sync is dry-run only. Apply requires `--no-dry-run`, an existing config path, non-empty exposed catalog, backup creation, SHA256 receipt fields, and passing gateway smoke before/after mutation.
- Non-Ollama real load/unload commands remain blocked until exact safe commands are configured; see `docs/command-policy.md`.
- Ollama models are loaded/warmed/unloaded through native Ollama APIs (`/api/generate` with `keep_alive`, verified by `/api/ps`) rather than killing the Ollama service.
- BenchBoard local runs are lease-gated to one active lease by default and blocked when RAM gates fail.
- Catalog presence, route health, loaded state, request activity, and registry exposure are distinct fields.
- No default command targets OrbStack.
