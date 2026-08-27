#!/usr/bin/env bash
set -euo pipefail
provider="${1:?provider required}"
key_name="${2:-API_KEY}"
ssh ada "python3 - \"$provider\" \"$key_name\" <<'PY'
import json, pathlib, sys
provider = sys.argv[1]
key_name = sys.argv[2]
home = pathlib.Path.home()
candidates = [
    home / '.openclaw' / 'openclaw.json',
    home / 'hermes-migrate-staging' / 'openclaw.json',
]
candidates.extend(sorted(home.glob('archive/openclaw-retired-*/runtime/.openclaw/openclaw.json'), reverse=True))
value = None
for candidate in candidates:
    if not candidate.is_file():
        continue
    data = json.loads(candidate.read_text())
    providers = (data.get('models') or {}).get('providers') or {}
    cfg = providers.get(provider) or {}
    candidate_value = cfg.get('apiKey')
    if isinstance(candidate_value, dict):
        candidate_value = candidate_value.get('value') or candidate_value.get('key') or candidate_value.get('apiKey')
    if candidate_value:
        value = candidate_value
        break
if not value:
    raise SystemExit(f'missing apiKey for provider {provider} in OpenClaw migration configs')
print(json.dumps({'values': {key_name: value}}))
PY"
