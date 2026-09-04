#!/usr/bin/env bash
set +x
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=proxy-secret.sh
source "$SCRIPT_DIR/proxy-secret.sh"

(($#)) || {
  printf 'ERROR: command required\n' >&2
  exit 2
}

citadel_load_proxy_secret
exec "$@"
