# launchd packaging

This directory contains a user-level launchd plist for running Citadel as a local daemon on macOS.

## Files

- `ai.enterprise.citadel.plist` — daemon template bound to Enterprise's Tailscale IP `100.104.229.62:18100` so Enterprise Caddy can reach it.

## Install manually

```bash
mkdir -p ~/Library/LaunchAgents ~/Library/Logs ~/.citadel/logs
cp packaging/launchd/ai.enterprise.citadel.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.plist
launchctl enable "gui/$(id -u)/ai.enterprise.citadel"
launchctl kickstart -k "gui/$(id -u)/ai.enterprise.citadel"
```

## Verify

```bash
launchctl print "gui/$(id -u)/ai.enterprise.citadel"
python3 -m lmo smoke --base-url http://100.104.229.62:18100
```

## Uninstall

```bash
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.citadel.plist
rm ~/Library/LaunchAgents/ai.enterprise.citadel.plist
```

Packaging only: this build does not load or mutate launchd automatically.
