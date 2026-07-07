#!/usr/bin/env bash
set -euo pipefail
provider="${1:?provider required}"
key_name="${2:-API_KEY}"
ssh ada "python3 - \"$provider\" \"$key_name\" <<'PY'
import json, pathlib, sys
provider = sys.argv[1]
key_name = sys.argv[2]
path = pathlib.Path.home() / '.openclaw' / 'openclaw.json'
if not path.is_file():
    # Fallback to archived openclaw path
    candidates = list(pathlib.Path.home().glob('archive/openclaw-retired-*/runtime/.openclaw/openclaw.json'))
    if candidates:
        path = candidates[0]
data = json.loads(path.read_text())
providers = (data.get('models') or {}).get('providers') or {}
cfg = providers.get(provider) or {}
value = cfg.get('apiKey')
if isinstance(value, dict):
    value = value.get('value') or value.get('key') or value.get('apiKey')
if not value:
    raise SystemExit(f'missing apiKey for provider {provider}')
print(json.dumps({'values': {key_name: value}}))
PY"
