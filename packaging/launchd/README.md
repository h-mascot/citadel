# launchd packaging

This directory contains a user-level launchd plist for running LMO as a local daemon on macOS.

## Files

- `ai.enterprise.local-model-orchestrator.plist` — daemon template bound to `127.0.0.1:18100`.

## Install manually

```bash
mkdir -p ~/Library/LaunchAgents ~/Library/Logs
cp packaging/launchd/ai.enterprise.local-model-orchestrator.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.local-model-orchestrator.plist
launchctl enable "gui/$(id -u)/ai.enterprise.local-model-orchestrator"
launchctl kickstart -k "gui/$(id -u)/ai.enterprise.local-model-orchestrator"
```

## Verify

```bash
launchctl print "gui/$(id -u)/ai.enterprise.local-model-orchestrator"
python3 -m lmo smoke --base-url http://127.0.0.1:18100
```

## Uninstall

```bash
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/ai.enterprise.local-model-orchestrator.plist
rm ~/Library/LaunchAgents/ai.enterprise.local-model-orchestrator.plist
```

Packaging only: this build does not load or mutate launchd automatically.
