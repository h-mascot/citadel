#!/usr/bin/env bash
set -euo pipefail
provider="${1:?provider required}"
key_name="${2:-API_KEY}"
[[ "$provider" =~ ^[A-Za-z0-9._-]+$ ]] || {
    printf 'ERROR: provider contains unsafe characters\n' >&2
    exit 2
}
[[ "$key_name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || {
    printf 'ERROR: key name contains unsafe characters\n' >&2
    exit 2
}

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec ssh ada python3 - "$provider" "$key_name" < "$script_dir/ada_openclaw_key_json.py"
