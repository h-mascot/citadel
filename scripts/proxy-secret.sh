#!/usr/bin/env bash

# Shared fail-closed loader for the Citadel proxy credential. This file is
# sourced by launch and deployment scripts; it never writes the credential.

citadel_proxy_secret_die() {
  printf 'ERROR: %s\n' "$*" >&2
  return 1
}

citadel_load_proxy_secret() {
  set +x
  local secret_file="${CITADEL_PROXY_API_KEY_FILE:-/Users/enterprise/.citadel/secrets/proxy-api-key}"
  local mode owner token

  [[ -f "$secret_file" && ! -L "$secret_file" ]] ||
    citadel_proxy_secret_die "proxy secret file is missing or is not a regular file: $secret_file" || return 1

  if mode="$(stat -f '%Lp' "$secret_file" 2>/dev/null)" &&
     owner="$(stat -f '%u' "$secret_file" 2>/dev/null)"; then
    :
  else
    mode="$(stat -c '%a' "$secret_file" 2>/dev/null)" ||
      citadel_proxy_secret_die "cannot inspect proxy secret file permissions: $secret_file" || return 1
    owner="$(stat -c '%u' "$secret_file" 2>/dev/null)" ||
      citadel_proxy_secret_die "cannot inspect proxy secret file owner: $secret_file" || return 1
  fi

  [[ "$mode" == "600" ]] ||
    citadel_proxy_secret_die "proxy secret file must have mode 0600: $secret_file" || return 1
  [[ "$owner" == "$(id -u)" ]] ||
    citadel_proxy_secret_die "proxy secret file must be owned by the service user: $secret_file" || return 1
  [[ "$(wc -c < "$secret_file")" -le 4096 ]] ||
    citadel_proxy_secret_die "proxy secret file is unexpectedly large: $secret_file" || return 1

  token="$(< "$secret_file")"
  [[ -n "$token" ]] || citadel_proxy_secret_die "proxy secret file is empty: $secret_file" || return 1
  [[ "$token" =~ ^[A-Za-z0-9._~+/=-]+$ ]] ||
    citadel_proxy_secret_die "proxy secret file contains unsupported characters: $secret_file" || return 1

  export CITADEL_PROXY_API_KEY="$token"
  token=""
}
