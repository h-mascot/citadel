#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

python3 -m unittest discover -s tests -v

# CLI/state smoke. This does not require the launchd service to be running.
python3 -m lmo --config config/enterprise.example.json status > /tmp/citadel-gate-status.json
python3 - <<'PY'
import json
obj=json.load(open('/tmp/citadel-gate-status.json'))
assert obj.get('ok') is True, obj
print({'cli_status_ok': obj.get('ok'), 'catalog': len(obj.get('catalog', [])), 'ram_gate_ok': (obj.get('ram_gate') or {}).get('ok')})
PY

# If the live service is up on Enterprise, require direct and Caddy-routed smokes.
if lsof -nP -iTCP:18100 -sTCP:LISTEN >/dev/null 2>&1; then
  curl --noproxy '*' -sS --max-time 20 http://100.104.229.62:18100/admin/status > /tmp/citadel-gate-direct-status.json
  python3 - <<'PY'
import json
obj=json.load(open('/tmp/citadel-gate-direct-status.json'))
assert obj.get('ok') is True, obj
print({'direct_status_ok': obj.get('ok'), 'catalog_count': obj.get('catalog_count')})
PY

  curl --noproxy '*' --resolve citadel.e:80:100.104.229.62 -sS --max-time 20 http://citadel.e/admin/status > /tmp/citadel-gate-route-status.json
  python3 - <<'PY'
import json
obj=json.load(open('/tmp/citadel-gate-route-status.json'))
assert obj.get('ok') is True, obj
print({'citadel_route_status_ok': obj.get('ok'), 'catalog_count': obj.get('catalog_count')})
PY

  curl --noproxy '*' --resolve citadel.e:80:100.104.229.62 -sS --max-time 20 http://citadel.e/v1/models > /tmp/citadel-gate-models.json
  python3 - <<'PY'
import json
obj=json.load(open('/tmp/citadel-gate-models.json'))
count=len(obj.get('data', []))
assert count > 0, obj
print({'citadel_route_models': count})
PY
else
  echo "live_service_skipped=port_18100_not_listening"
fi
