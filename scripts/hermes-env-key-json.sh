#!/usr/bin/env bash
set -euo pipefail
key_name="${1:?environment key required}"
env_path="${2:-/Users/enterprise/.hermes/.env}"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$script_dir/hermes_env_key_json.py" "$key_name" "$env_path"
