# launchd packaging

This directory contains a user-level launchd plist for running Citadel as a local daemon on macOS.

## Files

- `ai.enterprise.citadel.plist` — daemon template bound to Enterprise's Tailscale IP `100.104.229.62:18100` so Enterprise Caddy can reach it.
- `ai.enterprise.citadel.fleet-sync.plist` — daily 04:20 fleet sync job that runs `citadel sync-fleet --no-dry-run` with health checks and receipts.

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

## Uninstall

```bash
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.plist
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.fleet-sync.plist
rm ~/Library/LaunchAgents/ai.enterprise.citadel.plist
rm ~/Library/LaunchAgents/ai.enterprise.citadel.fleet-sync.plist
```

Packaging only: this build does not load or mutate launchd automatically.
