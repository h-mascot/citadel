# launchd packaging

This directory contains a user-level launchd plist for running Citadel as a local daemon on macOS.

## Files

- `ai.enterprise.citadel.plist` — daemon template bound to Enterprise's Tailscale IP `100.104.229.62:18100` so Enterprise Caddy can reach it.
- `ai.enterprise.citadel.fleet-sync.plist` — fleet sync job that runs `citadel sync-fleet --no-dry-run` on config edits, every 600 seconds while retrying unreachable targets, and daily at 04:20 as a backstop. Health checks, per-target partial results, readback hashes, and backups are recorded in the receipt.

`citadel model onboard <model-id> --apply --yes` reloads the applied config and performs the same non-dry-run sync immediately when fleet targets are configured. A partial receipt and non-zero exit mean the Citadel config was applied but one or more agents still need propagation; retrying is safe because unchanged target files are read back without another write or backup. Fleet sync mutates catalog and allowlist files but does not itself restart agent gateways; runtime adoption must be verified separately.

## Install manually

```bash
mkdir -p ~/Library/LaunchAgents ~/Library/Logs ~/.citadel/logs
cp packaging/launchd/ai.enterprise.citadel.plist ~/Library/LaunchAgents/
cp packaging/launchd/ai.enterprise.citadel.fleet-sync.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.fleet-sync.plist
launchctl enable "gui/$(id -u)/ai.enterprise.citadel"
launchctl enable "gui/$(id -u)/ai.enterprise.citadel.fleet-sync"
launchctl kickstart -k "gui/$(id -u)/ai.enterprise.citadel"
launchctl kickstart -k "gui/$(id -u)/ai.enterprise.citadel.fleet-sync"
```

## Verify

```bash
launchctl print "gui/$(id -u)/ai.enterprise.citadel"
launchctl print "gui/$(id -u)/ai.enterprise.citadel.fleet-sync"
python3 -m lmo smoke --base-url http://100.104.229.62:18100
cat /Users/enterprise/.citadel/fleet-sync/latest.json
```

After editing `config/enterprise.example.json`, launchd notices the file through `WatchPaths`. The 600-second interval retries transiently unreachable hosts, and the daily calendar trigger remains the recovery backstop. Inspect `targets`, `files`, `changed`, `sha256_after`, and `backup_path` in the receipt to distinguish a no-op, an applied update, and a partial fleet result.

## Uninstall

```bash
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.plist
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.fleet-sync.plist
rm ~/Library/LaunchAgents/ai.enterprise.citadel.plist
rm ~/Library/LaunchAgents/ai.enterprise.citadel.fleet-sync.plist
```

Packaging only: this build does not load or mutate launchd automatically.
