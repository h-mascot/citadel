#!/usr/bin/env bash
# Promote a clean Citadel source commit into the pinned Enterprise runtime.
set +x
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SOURCE_ROOT="${CITADEL_SOURCE_ROOT:-$(cd -- "$SCRIPT_DIR/.." && pwd)}"
SERVICE_ROOT="${CITADEL_SERVICE_ROOT:-$HOME/Services/Citadel}"
APP_DIR="$SERVICE_ROOT/app"
RELEASES_DIR="$SERVICE_ROOT/releases"
DEPLOYED_SHA_FILE="$SERVICE_ROOT/DEPLOYED_SHA"
PREVIOUS_APP_FILE="$SERVICE_ROOT/PREVIOUS_APP"
PREVIOUS_SHA_FILE="$SERVICE_ROOT/PREVIOUS_SHA"
PLIST="${CITADEL_SERVICE_PLIST:-$HOME/Library/LaunchAgents/ai.enterprise.citadel.plist}"
FLEET_PLIST="${CITADEL_FLEET_SYNC_PLIST:-$HOME/Library/LaunchAgents/ai.enterprise.citadel.fleet-sync.plist}"
LABEL="ai.enterprise.citadel"
PYTHON_BIN="${CITADEL_PYTHON:-/opt/homebrew/bin/python3}"
HOST="${CITADEL_HOST:-100.104.229.62}"
PORT="${CITADEL_PORT:-18100}"
BASE_URL="${CITADEL_BASE_URL:-http://${HOST}:${PORT}}"
WAIT_SECONDS="${CITADEL_DEPLOY_WAIT_SECONDS:-30}"
RUNTIME_CONFIG="${CITADEL_RUNTIME_CONFIG:-}"

REF="HEAD"
SMOKE_MODEL=""
SKIP_TESTS=0
STAGE_DIR=""
OLD_KIND="none"
OLD_TARGET=""
APP_CHANGED=0
PROXY_AUTH_ENABLED=0

# shellcheck source=proxy-secret.sh
source "$SCRIPT_DIR/proxy-secret.sh"

usage() {
  printf '%s\n' \
    'Usage: scripts/deploy-to-services.sh <command> [options]' \
    '' \
    'Commands:' \
    '  check       Validate the clean source checkout without changing Services.' \
    '  check-launch-agents  Validate installed service and fleet-sync runtime paths.' \
    '  promote     Test, archive, install, restart, and smoke the selected commit.' \
    '  rollback    Switch back to PREVIOUS_APP, or to a supplied release SHA.' \
    '  status      Show source/deployment identity and live listener health.' \
    '  verify      Check config and run a routed generation smoke without restart.' \
    '' \
    'Options for check/promote:' \
    '  --ref REF             Git ref to promote (default: HEAD).' \
    '  --service-root DIR    Runtime root (default: ~/Services/Citadel).' \
    '  --runtime-config PATH Absolute runtime config (default: installed LaunchAgent, then runtime/config).' \
    '                        Also accepts absolute CITADEL_RUNTIME_CONFIG.' \
    '  --smoke-model MODEL   Override the automatic Codex alias generation smoke.' \
    '  --skip-tests          Skip pytest; compile and config validation still run.' \
    '  -h, --help            Show this help.' \
    '' \
    'Options for rollback:' \
    '  [SHA]                 Release SHA under ~/Services/Citadel/releases.' \
    '  --service-root DIR    Runtime root (default: ~/Services/Citadel).' \
    '  --runtime-config PATH Absolute runtime config (also accepts CITADEL_RUNTIME_CONFIG).' \
    '  -h, --help            Show this help.' \
    '' \
    'Promotion contract:' \
    '  1. Source must have no staged, unstaged, or untracked changes.' \
    '  2. Tests, Python compilation, and config loading must pass.' \
    '  3. A git archive is installed under releases/<full-sha>.' \
    '  4. app is a stable symlink to the selected immutable release.' \
    '  5. LaunchAgent ai.enterprise.citadel is restarted and /v1/models is non-empty.' \
    '  6. On failure after the switch, the previous app target is restored.' \
    '' \
    'State lives outside releases at ~/.citadel/state.sqlite. The source checkout' \
    'remains editable; only committed, verified archives reach Services.'
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

info() {
  printf '[citadel-deploy] %s\n' "$*"
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

parse_common_options() {
  while (($#)); do
    case "$1" in
      --ref)
        (($# >= 2)) || die "--ref requires a value"
        REF="$2"
        shift 2
        ;;
      --service-root)
        (($# >= 2)) || die "--service-root requires a value"
        SERVICE_ROOT="$2"
        APP_DIR="$SERVICE_ROOT/app"
        RELEASES_DIR="$SERVICE_ROOT/releases"
        DEPLOYED_SHA_FILE="$SERVICE_ROOT/DEPLOYED_SHA"
        PREVIOUS_APP_FILE="$SERVICE_ROOT/PREVIOUS_APP"
        PREVIOUS_SHA_FILE="$SERVICE_ROOT/PREVIOUS_SHA"
        shift 2
        ;;
      --runtime-config)
        (($# >= 2)) || die "--runtime-config requires a value"
        [[ -n "$2" ]] || die "--runtime-config requires a non-empty path"
        RUNTIME_CONFIG="$2"
        validate_runtime_config_path
        shift 2
        ;;
      --smoke-model)
        (($# >= 2)) || die "--smoke-model requires a value"
        SMOKE_MODEL="$2"
        shift 2
        ;;
      --skip-tests)
        SKIP_TESTS=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        die "unknown option: $1"
        ;;
    esac
  done
}

source_git() {
  git -C "$SOURCE_ROOT" "$@"
}

source_sha() {
  source_git rev-parse --verify "$REF^{commit}"
}

validate_runtime_config_path() {
  if [[ -n "$RUNTIME_CONFIG" && "$RUNTIME_CONFIG" != /* ]]; then
    die "runtime config path must be absolute: $RUNTIME_CONFIG"
  fi
}

runtime_config_for_tree() {
  local tree="$1"
  if [[ -n "$RUNTIME_CONFIG" ]]; then
    printf '%s\n' "$RUNTIME_CONFIG"
  else
    "$PYTHON_BIN" "$SCRIPT_DIR/deploy_to_services.py" discover-runtime-config \
      "$PLIST" "$APP_DIR" "$SERVICE_ROOT" "$tree"
  fi
}

assert_source_checkout() {
  [[ -d "$SOURCE_ROOT/.git" || -f "$SOURCE_ROOT/.git" ]] || die "not a Git checkout: $SOURCE_ROOT"
  source_git diff --quiet || die "source has unstaged changes; commit or stash them first"
  source_git diff --cached --quiet || die "source has staged changes; commit them first"
  [[ -z "$(source_git status --porcelain)" ]] || die "source has untracked/ignored-status changes; clean it first"
}

validate_tree() {
  local tree="$1"
  local config="${2:-$(runtime_config_for_tree "$tree")}"
  [[ -f "$config" ]] || die "missing deployment config: $config"
  [[ -x "$PYTHON_BIN" ]] || die "Python runtime is not executable: $PYTHON_BIN"

  info "compiling Python modules"
  "$PYTHON_BIN" -m compileall -q "$tree/lmo" "$tree/scripts"

  info "loading deployment config"
  PYTHONPATH="$tree" "$PYTHON_BIN" -c '
import sys
from lmo.config import load_config
cfg = load_config(sys.argv[1])
print(f"config load OK: policies={len(cfg.policies)} model_roots={len(cfg.model_roots)} model_aliases={len(cfg.model_aliases)}")
' "$config"
}

validate_source() {
  assert_source_checkout
  local sha checked_out_sha
  sha="$(source_sha)"
  checked_out_sha="$(source_git rev-parse --verify HEAD^{commit})"
  [[ "$sha" == "$checked_out_sha" ]] || die "--ref resolves to $sha, but checkout HEAD is $checked_out_sha; checkout the requested ref first"
  info "source is clean: $sha"
  if (( SKIP_TESTS == 0 )); then
    info "running full pytest suite"
    # The runtime config is a deploy-script input, not test-suite ambient
    # state. Keep external-config promotion hermetic for subprocess fixtures.
    (cd "$SOURCE_ROOT" && env -u CITADEL_RUNTIME_CONFIG "$PYTHON_BIN" -m pytest tests/ -q)
  else
    info "pytest skipped by explicit flag"
  fi
  validate_tree "$SOURCE_ROOT" "$(runtime_config_for_tree "$SOURCE_ROOT")"
}

validate_installed_launch_agents() {
  local launcher="$APP_DIR/scripts/run-with-proxy-secret.sh"
  local config="$(runtime_config_for_tree "$APP_DIR")"
  "$PYTHON_BIN" "$SCRIPT_DIR/deploy_to_services.py" validate-launch-agents \
    "$PLIST" "$FLEET_PLIST" "$APP_DIR" "$launcher" "$config"
  info "installed service and fleet-sync LaunchAgent paths OK"
}

configure_proxy_auth() {
  local config="$(runtime_config_for_tree "$APP_DIR")"
  local env_name
  PROXY_AUTH_ENABLED=0
  [[ -f "$config" ]] || return 0
  env_name="$($PYTHON_BIN "$SCRIPT_DIR/deploy_to_services.py" proxy-auth-env "$config")"
  [[ -n "$env_name" ]] || return 0
  citadel_load_proxy_secret || exit 1
  PROXY_AUTH_ENABLED=1
}

curl_citadel() {
  if (( PROXY_AUTH_ENABLED == 0 )); then
    curl "$@"
    return
  fi
  printf 'header = "Authorization: Bearer %s"\n' "$CITADEL_PROXY_API_KEY" |
    env -u CITADEL_PROXY_API_KEY curl --config - "$@"
}

make_release() {
  local sha="$1"
  local release_dir="$RELEASES_DIR/$sha"
  mkdir -p "$RELEASES_DIR"

  if [[ -d "$release_dir" ]]; then
    info "release already present: $release_dir"
    validate_tree "$release_dir" "$(runtime_config_for_tree "$release_dir")"
    return 0
  fi

  STAGE_DIR="$(mktemp -d "$RELEASES_DIR/.staging.XXXXXX")"
  info "archiving $sha into $STAGE_DIR"
  # Keep git archive and tar separate.  macOS tar may close a pipe after
  # extracting the complete payload, which makes a correct archive look like
  # a failed promotion under pipefail.
  local archive_path archive_rc tar_rc
  archive_path="$(mktemp "${TMPDIR:-/tmp}/citadel-release.XXXXXX.tar")"
  set +e
  source_git archive --format=tar --output="$archive_path" "$sha"
  archive_rc=$?
  if (( archive_rc == 0 )); then
    tar -xf "$archive_path" -C "$STAGE_DIR"
    tar_rc=$?
  else
    tar_rc=0
  fi
  rm -f "$archive_path"
  set -e
  (( archive_rc == 0 )) || die "git archive failed (status $archive_rc)"
  (( tar_rc == 0 )) || die "failed to extract release archive (tar status $tar_rc)"
  validate_tree "$STAGE_DIR" "$(runtime_config_for_tree "$STAGE_DIR")"
  mv "$STAGE_DIR" "$release_dir"
  STAGE_DIR=""
  info "immutable release installed: $release_dir"
}

read_deployed_sha() {
  if [[ -f "$DEPLOYED_SHA_FILE" ]]; then
    tr -d '[:space:]' < "$DEPLOYED_SHA_FILE"
  fi
}

capture_current_app() {
  OLD_KIND="none"
  OLD_TARGET=""
  if [[ -L "$APP_DIR" ]]; then
    OLD_KIND="symlink"
    OLD_TARGET="$(readlink "$APP_DIR")"
  elif [[ -e "$APP_DIR" ]]; then
    OLD_KIND="directory"
    local old_sha stamp legacy
    old_sha="$(read_deployed_sha || true)"
    [[ -n "$old_sha" ]] || old_sha="unknown"
    stamp="$(date +%Y%m%dT%H%M%S)"
    legacy="$RELEASES_DIR/legacy-${stamp}-${old_sha}"
    [[ ! -e "$legacy" ]] || die "legacy backup path already exists: $legacy"
    OLD_TARGET="$legacy"
  fi
}

restore_previous_app() {
  set +e
  if [[ -L "$APP_DIR" ]]; then
    unlink "$APP_DIR"
  elif [[ -e "$APP_DIR" ]]; then
    local failed_path="$RELEASES_DIR/failed-$(date +%Y%m%dT%H%M%S)-$$"
    mv "$APP_DIR" "$failed_path"
  fi
  case "$OLD_KIND" in
    symlink)
      ln -s "$OLD_TARGET" "$APP_DIR"
      ;;
    directory)
      mv "$OLD_TARGET" "$APP_DIR"
      ;;
    none)
      ;;
  esac
  APP_CHANGED=0
  set -e
}

reload_service_launch_agent() {
  local domain="gui/$(id -u)"
  local service="$domain/$LABEL"

  if launchctl print "$service" >/dev/null 2>&1; then
    info "booting out loaded LaunchAgent $LABEL"
    launchctl bootout "$domain" "$PLIST" || return 1
  fi
  info "bootstrapping LaunchAgent $LABEL from $PLIST"
  launchctl bootstrap "$domain" "$PLIST" || return 1
  launchctl kickstart -k "$service" || return 1
}

rollback_on_exit() {
  local rc=$?
  if (( rc != 0 )) && (( APP_CHANGED == 1 )); then
    info "promotion failed after app switch; restoring previous target"
    restore_previous_app || true
    if ! reload_service_launch_agent; then
      info "rollback LaunchAgent reload failed; service remains stopped"
    fi
  fi
  exit "$rc"
}

switch_app_to() {
  local target="$1"
  capture_current_app
  if [[ "$OLD_KIND" == "directory" ]]; then
    mkdir -p "$RELEASES_DIR"
    APP_CHANGED=1
    mv "$APP_DIR" "$OLD_TARGET"
    info "preserved previous app at $OLD_TARGET"
  fi
  local link_tmp="$SERVICE_ROOT/.app.next.$$"
  [[ ! -e "$link_tmp" && ! -L "$link_tmp" ]] || die "temporary app link exists: $link_tmp"
  ln -s "$target" "$link_tmp"
  if [[ -L "$APP_DIR" ]]; then
    APP_CHANGED=1
    unlink "$APP_DIR"
  fi
  mv -f "$link_tmp" "$APP_DIR"
  APP_CHANGED=1
}

write_atomic() {
  local path="$1"
  local value="$2"
  local tmp="${path}.tmp.$$"
  printf '%s\n' "$value" > "$tmp"
  mv -f "$tmp" "$path"
}

models_count() {
  "$PYTHON_BIN" -c '
import json, sys
data = json.load(sys.stdin)
count = len(data.get("data", []))
if count < 1:
    raise SystemExit("/v1/models returned no models")
print(count)
'
}

wait_for_models() {
  local i body count
  for i in $(seq 1 "$WAIT_SECONDS"); do
    if body="$(curl_citadel -fsS --max-time 5 "$BASE_URL/v1/models" 2>/dev/null)"; then
      if count="$(printf '%s' "$body" | models_count 2>/dev/null)"; then
        info "live /v1/models OK: $count models"
        return 0
      fi
    fi
    sleep 1
  done
  return 1
}

prepare_chat_smoke() {
  local config
  config="$(runtime_config_for_tree "$APP_DIR")" || return 1
  SMOKE_MODEL="$("$PYTHON_BIN" "$SCRIPT_DIR/deploy_to_services.py" smoke-model "$config" "$SMOKE_MODEL")" || return 1
}

wait_for_smoke_model() {
  local deadline=$((SECONDS + WAIT_SECONDS)) body
  while (( SECONDS < deadline )); do
    if body="$(curl_citadel -fsS --max-time 5 "$BASE_URL/v1/models" 2>/dev/null)" &&
       printf '%s' "$body" | "$PYTHON_BIN" "$SCRIPT_DIR/deploy_to_services.py" smoke-ready "$SMOKE_MODEL"; then
      return 0
    fi
    sleep 1
  done
  die "smoke alias $SMOKE_MODEL did not become ready within $WAIT_SECONDS seconds"
}

run_chat_smoke() {
  [[ -n "$SMOKE_MODEL" ]] || return 0
  wait_for_smoke_model
  local request response
  request="$("$PYTHON_BIN" -c '
import json, sys
print(json.dumps({"model": sys.argv[1], "messages": [{"role": "user", "content": "Reply with exactly: CITADEL_DEPLOY_OK"}], "max_tokens": 2048, "tool_choice": "none", "thinking": {"type": "disabled"}}))
' "$SMOKE_MODEL")"
  # Send generation once only. An accepted turn must never be replayed.
  response="$(curl_citadel -fsS --max-time 90 -X POST "$BASE_URL/v1/chat/completions" -H 'Content-Type: application/json' --data "$request")" || die "chat smoke request failed for model $SMOKE_MODEL"
  printf '%s' "$response" | "$PYTHON_BIN" -c '
import json, sys
content = json.load(sys.stdin)["choices"][0]["message"]["content"]
if not isinstance(content, str) or content.strip() != "CITADEL_DEPLOY_OK":
    raise SystemExit("chat smoke did not return the expected marker")
print("chat smoke OK: CITADEL_DEPLOY_OK")
'
}

ensure_codex_runtime_dirs() {
  local config="$(runtime_config_for_tree "$APP_DIR")"
  "$PYTHON_BIN" "$SCRIPT_DIR/ensure_codex_runtime_dirs.py" "$config"
}

restart_and_verify() {
  configure_proxy_auth
  ensure_codex_runtime_dirs
  info "reloading $LABEL from its installed LaunchAgent"
  reload_service_launch_agent || die "failed to reload LaunchAgent $LABEL"
  wait_for_models || die "live /v1/models did not become ready within ${WAIT_SECONDS}s"
  run_chat_smoke
}

promote() {
  validate_source
  local sha release_dir old_sha
  sha="$(source_sha)"
  old_sha="$(read_deployed_sha || true)"
  make_release "$sha"
  release_dir="$RELEASES_DIR/$sha"
  validate_installed_launch_agents
  prepare_chat_smoke

  if [[ "$old_sha" == "$sha" && -L "$APP_DIR" && "$(readlink "$APP_DIR")" == "$release_dir" ]]; then
    info "already deployed: $sha"
    return 0
  fi

  trap rollback_on_exit EXIT
  switch_app_to "$release_dir"
  restart_and_verify

  mkdir -p "$SERVICE_ROOT"
  if [[ -n "$OLD_TARGET" ]]; then
    write_atomic "$PREVIOUS_APP_FILE" "$OLD_TARGET"
  fi
  if [[ -n "$old_sha" ]]; then
    write_atomic "$PREVIOUS_SHA_FILE" "$old_sha"
  fi
  write_atomic "$DEPLOYED_SHA_FILE" "$sha"
  APP_CHANGED=0
  trap - EXIT
  info "PROMOTION OK: $sha"
  info "runtime: $APP_DIR -> $release_dir"
}

rollback() {
  local requested="${1:-}" target target_sha current_target current_sha
  if [[ -n "$requested" ]]; then
    [[ "$requested" =~ ^[0-9a-f]{40}$ ]] || die "rollback argument must be a full release SHA"
    target="$RELEASES_DIR/$requested"
    target_sha="$requested"
  else
    [[ -f "$PREVIOUS_APP_FILE" ]] || die "no PREVIOUS_APP recorded; supply a release SHA"
    target="$(tr -d '\n' < "$PREVIOUS_APP_FILE")"
    target_sha="$(tr -d '[:space:]' < "$PREVIOUS_SHA_FILE" 2>/dev/null || true)"
  fi
  [[ -d "$target" ]] || die "rollback target is not a directory: $target"
  validate_tree "$target" "$(runtime_config_for_tree "$target")"
  if [[ -n "$RUNTIME_CONFIG" ]]; then
    validate_installed_launch_agents
  fi

  if [[ -L "$APP_DIR" ]]; then
    current_target="$(readlink "$APP_DIR")"
  else
    die "cannot rollback: $APP_DIR is not a managed symlink"
  fi
  current_sha="$(read_deployed_sha || true)"
  [[ "$current_target" != "$target" ]] || die "already on rollback target: $target"

  OLD_KIND="symlink"
  OLD_TARGET="$current_target"
  trap rollback_on_exit EXIT
  switch_app_to "$target"
  restart_and_verify

  mkdir -p "$SERVICE_ROOT"
  write_atomic "$PREVIOUS_APP_FILE" "$OLD_TARGET"
  if [[ -n "$current_sha" ]]; then
    write_atomic "$PREVIOUS_SHA_FILE" "$current_sha"
  fi
  if [[ -n "$target_sha" ]]; then
    write_atomic "$DEPLOYED_SHA_FILE" "$target_sha"
  elif [[ "$target" =~ /([0-9a-f]{40})$ ]]; then
    write_atomic "$DEPLOYED_SHA_FILE" "${BASH_REMATCH[1]}"
  else
    write_atomic "$DEPLOYED_SHA_FILE" "rollback-target"
  fi
  APP_CHANGED=0
  trap - EXIT
  info "ROLLBACK OK: $target"
}

status() {
  require_command git
  require_command curl
  printf 'source_root=%s\n' "$SOURCE_ROOT"
  printf 'source_branch=%s\n' "$(source_git branch --show-current 2>/dev/null || printf unknown)"
  printf 'source_head=%s\n' "$(source_git rev-parse --short HEAD 2>/dev/null || printf unknown)"
  printf 'service_root=%s\n' "$SERVICE_ROOT"
  printf 'deployed_sha=%s\n' "$(read_deployed_sha || printf unknown)"
  if [[ -L "$APP_DIR" ]]; then
    printf 'app_target=%s\n' "$(readlink "$APP_DIR")"
  elif [[ -e "$APP_DIR" ]]; then
    printf 'app_target=UNMANAGED_DIRECTORY\n'
  else
    printf 'app_target=MISSING\n'
  fi
  launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E 'state =|working directory|pid =' | head -6 || true
  configure_proxy_auth
  if body="$(curl_citadel -fsS --max-time 5 "$BASE_URL/v1/models" 2>/dev/null)"; then
    printf '%s' "$body" | models_count | sed 's/^/live_models=/'
  else
    printf 'live_models=UNREACHABLE\n'
  fi
}

main() {
  validate_runtime_config_path
  if (($# == 0)); then
    usage
    exit 2
  fi
  case "$1" in
    -h|--help)
      usage
      ;;
    check)
      shift
      parse_common_options "$@"
      validate_source
      info "CHECK OK"
      ;;
    check-launch-agents)
      shift
      parse_common_options "$@"
      validate_installed_launch_agents
      info "LAUNCH AGENT CHECK OK"
      ;;
    promote)
      shift
      parse_common_options "$@"
      promote
      ;;
    rollback)
      shift
      local_requested=""
      while (($#)); do
        case "$1" in
          --service-root)
            (($# >= 2)) || die "--service-root requires a value"
            SERVICE_ROOT="$2"
            APP_DIR="$SERVICE_ROOT/app"
            RELEASES_DIR="$SERVICE_ROOT/releases"
            DEPLOYED_SHA_FILE="$SERVICE_ROOT/DEPLOYED_SHA"
            PREVIOUS_APP_FILE="$SERVICE_ROOT/PREVIOUS_APP"
            PREVIOUS_SHA_FILE="$SERVICE_ROOT/PREVIOUS_SHA"
            shift 2
            ;;
          --runtime-config)
            (($# >= 2)) || die "--runtime-config requires a value"
            [[ -n "$2" ]] || die "--runtime-config requires a non-empty path"
            RUNTIME_CONFIG="$2"
            validate_runtime_config_path
            shift 2
            ;;
          -h|--help)
            usage
            exit 0
            ;;
          -*)
            die "unknown rollback option: $1"
            ;;
          *)
            [[ -z "$local_requested" ]] || die "rollback accepts only one SHA"
            local_requested="$1"
            shift
            ;;
        esac
      done
      rollback "$local_requested"
      ;;
    verify)
      shift
      parse_common_options "$@"
      validate_installed_launch_agents
      prepare_chat_smoke
      configure_proxy_auth
      wait_for_models || die "live models are unavailable"
      run_chat_smoke
      info "VERIFY OK"
      ;;
    status)
      shift
      while (($#)); do
        case "$1" in
          --service-root)
            (($# >= 2)) || die "--service-root requires a value"
            SERVICE_ROOT="$2"
            APP_DIR="$SERVICE_ROOT/app"
            RELEASES_DIR="$SERVICE_ROOT/releases"
            DEPLOYED_SHA_FILE="$SERVICE_ROOT/DEPLOYED_SHA"
            PREVIOUS_APP_FILE="$SERVICE_ROOT/PREVIOUS_APP"
            PREVIOUS_SHA_FILE="$SERVICE_ROOT/PREVIOUS_SHA"
            shift 2
            ;;
          --runtime-config)
            (($# >= 2)) || die "--runtime-config requires a value"
            [[ -n "$2" ]] || die "--runtime-config requires a non-empty path"
            RUNTIME_CONFIG="$2"
            validate_runtime_config_path
            shift 2
            ;;
          -h|--help)
            usage
            exit 0
            ;;
          *)
            die "unknown status option: $1"
            ;;
        esac
      done
      status
      ;;
    *)
      die "unknown command: $1 (use --help)"
      ;;
  esac
}

main "$@"
