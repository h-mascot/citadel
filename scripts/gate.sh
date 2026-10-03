#!/usr/bin/env bash
set +x
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

GATE_TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/citadel-gate.XXXXXXXX")"
trap 'rm -rf -- "$GATE_TMP_DIR"' EXIT
GATE_CONFIG="$GATE_TMP_DIR/config.json"
GATE_STATE="$GATE_TMP_DIR/state.sqlite"
GATE_STATUS="$GATE_TMP_DIR/status.json"

python3 "$ROOT/scripts/gate_helper.py" isolate-config \
  "$ROOT/config/enterprise.example.json" "$GATE_CONFIG" "$GATE_STATE" "$GATE_TMP_DIR/receipts"

python3 -m unittest discover -s tests -v

# CLI/state smoke. This does not require the launchd service to be running.
python3 -m lmo --config "$GATE_CONFIG" status > "$GATE_STATUS"
python3 "$ROOT/scripts/gate_helper.py" assert-status "$GATE_STATUS" "$GATE_STATE"

# The proxy secret is held in memory and streamed to curl's config stdin; it
# is never placed in a command argument, curl environment, or filesystem.
curl_citadel() {
  printf 'header = "Authorization: Bearer %s"\n' "$CITADEL_PROXY_API_KEY" |
    env -u CITADEL_PROXY_API_KEY curl --config - --fail "$@"
}

# Default to the existing lsof-based behavior. Tests can use "always" or
# "never" to make live checking deterministic without contacting production.
GATE_LIVE_CHECKS="${CITADEL_GATE_LIVE_CHECKS:-auto}"
case "$GATE_LIVE_CHECKS" in
  auto)
    if lsof -nP -iTCP:18100 -sTCP:LISTEN >/dev/null 2>&1; then
      GATE_LIVE_UP=1
    else
      GATE_LIVE_UP=0
    fi
    ;;
  always|1|true)
    GATE_LIVE_UP=1
    ;;
  never|0|false)
    GATE_LIVE_UP=0
    ;;
  *)
    printf 'ERROR: CITADEL_GATE_LIVE_CHECKS must be auto, always, or never\n' >&2
    exit 2
    ;;
esac

# If the live service is up on Enterprise, require direct and Caddy-routed smokes.
if (( GATE_LIVE_UP )); then
  # Load only after the service is confirmed live, so an offline gate does not
  # need access to the production credential.
  # shellcheck source=proxy-secret.sh
  source "$ROOT/scripts/proxy-secret.sh"
  citadel_load_proxy_secret

  GATE_DIRECT_STATUS="$GATE_TMP_DIR/direct-status.json"
  GATE_ROUTE_STATUS="$GATE_TMP_DIR/route-status.json"
  GATE_MODELS="$GATE_TMP_DIR/models.json"

  curl_citadel --noproxy '*' -sS --max-time 20 http://100.104.229.62:18100/admin/status > "$GATE_DIRECT_STATUS"
  python3 "$ROOT/scripts/gate_helper.py" assert-admin-status "$GATE_DIRECT_STATUS" direct

  curl_citadel --noproxy '*' --resolve citadel.e:80:100.104.229.62 -sS --max-time 20 http://citadel.e/admin/status > "$GATE_ROUTE_STATUS"
  python3 "$ROOT/scripts/gate_helper.py" assert-admin-status "$GATE_ROUTE_STATUS" citadel_route

  curl_citadel --noproxy '*' --resolve citadel.e:80:100.104.229.62 -sS --max-time 20 http://citadel.e/v1/models > "$GATE_MODELS"
  python3 "$ROOT/scripts/gate_helper.py" assert-models "$GATE_MODELS"
else
  if [[ "$GATE_LIVE_CHECKS" == "never" || "$GATE_LIVE_CHECKS" == "0" || "$GATE_LIVE_CHECKS" == "false" ]]; then
    echo "live_service_skipped=disabled"
  else
    echo "live_service_skipped=port_18100_not_listening"
  fi
fi
