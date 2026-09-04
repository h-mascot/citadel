from __future__ import annotations

from dataclasses import dataclass, field
import copy
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any
import urllib.request


DEFAULT_FALLBACK_REPLACEMENTS: dict[str, str] = {}
_PROXY_API_KEY_ENV_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_DRY_RUN_PROXY_API_KEY_PREFIX = "${"

try:  # Hermes config is YAML. Keep Citadel core stdlib-only for non-Hermes paths.
    import yaml  # type: ignore
except Exception:  # pragma: no cover - exercised only on hosts without PyYAML
    yaml = None  # type: ignore

from .auth import AuthCache
from .catalog import discover_catalog
from .config import LMOConfig


@dataclass(frozen=True)
class FleetTarget:
    id: str
    kind: str
    host: str = "local"
    ssh_host: str | None = None
    config_path: str = ""
    models_path: str | None = None
    enabled: bool = True
    python: str = "python3"


@dataclass(frozen=True)
class FleetSyncConfig:
    proxy_base_url: str = "http://127.0.0.1:18100/v1"
    health_url: str = "http://127.0.0.1:18100/admin/status"
    latest_receipt_path: Path = Path("~/.citadel/fleet-sync/latest.json").expanduser()
    backup_dir: Path = Path("~/.citadel/backups/fleet-sync").expanduser()
    fallback_replacements: dict[str, str] = field(default_factory=dict)
    targets: list[FleetTarget] = field(default_factory=list)
    proxy_api_key_env: str | None = None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def redacted_path(path: str) -> str:
    return path.replace(str(Path.home()), "~")


def _redacted_error(exc: Exception, secret: str | None = None) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if secret:
        message = message.replace(secret, "[REDACTED]")
    return message


def openclaw_model_block(record: dict[str, Any]) -> dict[str, Any]:
    context_window = int(record.get("context_window") or 32768)
    max_tokens = int(record.get("max_output_tokens") or min(context_window, 32768))
    block = {
        "id": record["id"],
        "name": record["id"],
        "api": "openai-completions",
        "reasoning": _supports_reasoning(record),
        "input": ["text"],
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        "contextWindow": context_window,
        "maxTokens": min(max_tokens, context_window),
    }
    return block


def _supports_reasoning(record: dict[str, Any]) -> bool:
    """Whether OpenClaw should expose thinking controls for this Citadel model.

    Citadel presents reasoning-capable upstreams through an OpenAI-compatible
    chat-completions facade. OpenClaw only shows the thinking selector when the
    synced model entry has ``reasoning: true``. Mark GPT-5 Responses routes and
    direct Anthropic Claude routes that Citadel translates to Anthropic adaptive
    thinking as reasoning-capable.
    """
    provider = str(record.get("provider") or "")
    route = str(record.get("route_model") or record.get("id") or "")
    model_id = str(record.get("id") or "")
    if provider == "openai-codex" and route.startswith("gpt-5"):
        return True
    if provider == "azure-openai-responses" or "azure-openai-responses" in {provider, model_id}:
        return route.startswith("gpt-5")
    if provider == "anthropic" and route in {"claude-opus-4-8", "claude-opus-4-6", "claude-sonnet-4-6"}:
        return True
    if model_id == "citadel/opus48" or str(record.get("alias_target") or "") == "anthropic/claude-opus-4-8":
        return True
    if model_id in {"citadel/frontier", "citadel/reviewer"}:
        return True
    return False


def alias_records_from_config(records: list[dict[str, Any]], cfg: LMOConfig) -> list[dict[str, Any]]:
    """Expose configured Citadel aliases to downstream OpenClaw/Hermes catalogs.

    Citadel's `/v1/models` includes alias model objects, but sync-fleet builds
    from `discover_catalog(...)`, which only returns concrete endpoint models.
    Without adding alias records here, agents can call aliases through Citadel
    but won't see/select them in their local model catalogs.
    """
    by_id = {str(r.get("id") or ""): r for r in records}
    by_route_model = {str(r.get("route_model") or ""): r for r in records}
    out: list[dict[str, Any]] = []
    for alias in cfg.model_aliases.values():
        if not alias.expose:
            continue
        target = by_id.get(alias.target) or by_route_model.get(alias.target)
        if not target:
            continue
        default_policy = cfg.policies.get("default")
        context_window = target.get("context_window") or (default_policy.context_window if default_policy else None)
        max_output_tokens = target.get("max_output_tokens") or (default_policy.max_output_tokens if default_policy else None)
        alias_record = dict(target)
        alias_record.update({
            "id": alias.id,
            "alias_target": alias.target,
            "configured": True,
            "routeable": True,
            "healthy": bool(target.get("healthy", True)),
            "loaded": bool(target.get("loaded", True)),
            "state": target.get("state") or "alias",
            "benchmark_eligible": False,
            "expose_to_openclaw": True,
            "error": None,
            "context_window": context_window,
            "max_output_tokens": max_output_tokens,
            "context_source": target.get("context_source") or "alias_target",
            "max_output_source": target.get("max_output_source") or "alias_target",
        })
        out.append(alias_record)
    return out


def openclaw_provider_block(
    records: list[dict[str, Any]],
    proxy_base_url: str,
    headers: dict[str, str] | None = None,
    proxy_api_key: str | None = None,
) -> dict[str, Any]:
    block = {
        "api": "openai-completions",
        "apiKey": proxy_api_key if proxy_api_key is not None else "citadel-local",
        "baseUrl": proxy_base_url,
        "models": [openclaw_model_block(r) for r in records],
        "timeoutSeconds": 1800,
    }
    if headers:
        block["headers"] = headers
    return block


def _record_matches_any(record: dict[str, Any], patterns: list[str]) -> bool:
    values = [
        str(record.get("id") or ""),
        str(record.get("provider") or ""),
        str(record.get("route_model") or ""),
    ]
    return any(fnmatch.fnmatchcase(value.lower(), pattern.lower()) for value in values for pattern in patterns)


def _select_records(records: list[dict[str, Any]], patterns: list[str]) -> list[dict[str, Any]]:
    return [record for record in records if _record_matches_any(record, patterns)]


def _dedupe_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for record in records:
        model_id = str(record.get("id") or "")
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        out.append(record)
    return out


def openclaw_provider_blocks(
    records: list[dict[str, Any]],
    proxy_base_url: str,
    headers: dict[str, str] | None = None,
    proxy_api_key: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Render Citadel as two OpenClaw provider buckets: Frontier and All.

    OpenClaw groups the model picker by provider. Keep the Citadel surface
    quiet: one curated frontier bucket plus one complete escape hatch.
    """
    frontier = _dedupe_records(_select_records(records, [
        "azure-openai-responses/gpt-5.5",
        "zai/glm-5.2",
        "citadel/opus48",
    ]))

    buckets: dict[str, list[dict[str, Any]]] = {
        # Keep the legacy `citadel/<model>` bucket alive so existing agents,
        # defaults, and fallback refs do not dangle when sync-fleet introduces
        # curated buckets. `citadel-all` remains the explicit escape hatch.
        "citadel": records,
        "citadel-frontier": frontier,
        "citadel-all": records,
    }
    return {
        name: openclaw_provider_block(
            bucket_records,
            proxy_base_url,
            headers=headers,
            proxy_api_key=proxy_api_key,
        )
        for name, bucket_records in buckets.items()
        if bucket_records
    }


def _is_citadel_provider_key(key: str) -> bool:
    return key == "citadel" or key.startswith("citadel-")


def _is_citadel_allowed_model_key(key: str) -> bool:
    return key.startswith("citadel/") or key.startswith("citadel-")


def _openclaw_policy_model_ref(provider_name: str, model_id: Any) -> str | None:
    """Return a policy-safe provider/model ref, excluding path-backed IDs."""
    if not isinstance(model_id, str) or not model_id:
        return None
    model_ref = f"{provider_name}/{model_id}"
    if model_id.startswith(("/", "\\")) or "//" in model_ref:
        return None
    return model_ref


def hermes_provider_block(
    records: list[dict[str, Any]],
    proxy_base_url: str,
    headers: dict[str, str] | None = None,
    proxy_api_key: str | None = None,
) -> dict[str, Any]:
    block = {
        "api_key": proxy_api_key if proxy_api_key is not None else "citadel-local",
        "base_url": proxy_base_url,
        "models": [r["id"] for r in records],
    }
    if headers:
        block["headers"] = headers
    return block


def replace_model_refs(value: Any, replacements: dict[str, str]) -> tuple[Any, int]:  # pyright: ignore[reportAssignmentType]
    """Recursively rewrite model references in routing/fallback config only.

    This intentionally does not touch model/provider catalogs; those still carry
    older siblings so operators can select them manually if needed.
    """
    if not replacements:
        return copy.deepcopy(value), 0
    if isinstance(value, str):
        replacement = replacements.get(value)
        if replacement is not None and replacement != value:
            return replacement, 1
        return value, 0
    if isinstance(value, list):
        changed = 0
        list_out: list[Any] = []
        for item in value:
            new_item, item_changed = replace_model_refs(item, replacements)
            list_out.append(new_item)
            changed += item_changed
        return list_out, changed
    if isinstance(value, dict):
        changed = 0
        dict_out: dict[str, Any] = {}
        for key, item in value.items():
            new_item, item_changed = replace_model_refs(item, replacements)
            dict_out[key] = new_item
            changed += item_changed
        return dict_out, changed
    return copy.deepcopy(value), 0


def dedupe_model_fallbacks(config: dict[str, Any]) -> None:
    """Remove duplicate fallback refs while preserving order after rewrites."""
    def walk(value: Any) -> None:
        if isinstance(value, dict):
            fallbacks = value.get("fallbacks")
            if isinstance(fallbacks, list):
                seen: set[str] = set()
                deduped = []
                for item in fallbacks:
                    marker = item if isinstance(item, str) else json.dumps(item, sort_keys=True)
                    if marker in seen:
                        continue
                    seen.add(marker)
                    deduped.append(item)
                value["fallbacks"] = deduped
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(config)


def merge_openclaw_provider(
    config: dict[str, Any],
    provider_block: dict[str, Any] | dict[str, dict[str, Any]],
    *,
    fallback_replacements: dict[str, str] | None = None,
    tool_free_model_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Upsert Citadel into OpenClaw's real provider registry shapes.

    OpenClaw uses `models.providers` in full gateway configs and top-level
    `providers` in per-agent model registries. Preserve non-Citadel providers,
    but replace stale Citadel buckets so old huge lists do not survive sync.
    Optional fallback replacements rewrite routing refs only; provider/model
    catalogs keep older siblings available.
    """
    if not isinstance(config, dict):
        raise ValueError("openclaw_config_must_be_json_object")
    if "models" in provider_block:
        provider_blocks: dict[str, dict[str, Any]] = {"citadel": provider_block}  # backward-compatible single-provider path
    else:
        provider_blocks = provider_block  # type: ignore[assignment]
    updated = copy.deepcopy(config)
    rewrites = fallback_replacements or DEFAULT_FALLBACK_REPLACEMENTS
    routing = updated.get("agents")
    if isinstance(routing, dict):
        updated_routing, _changed = replace_model_refs(routing, rewrites)
        updated["agents"] = updated_routing
        dedupe_model_fallbacks(updated)
    if isinstance(updated.get("models"), dict):
        providers = updated.setdefault("models", {}).setdefault("providers", {})
        if not isinstance(providers, dict):
            raise ValueError("unsupported_openclaw_models_providers_shape")
        for key in list(providers):
            if _is_citadel_provider_key(str(key)):
                del providers[key]
        providers.update(provider_blocks)
        # Gateway model override policy is checked against agents.defaults.models,
        # not just models.providers or the picker registry. Add Citadel refs there
        # so `--gateway --model <citadel-bucket>/<model-id>` is allowed after restart.
        agents = updated.setdefault("agents", {})
        if not isinstance(agents, dict):
            raise ValueError("unsupported_openclaw_agents_shape")
        defaults = agents.setdefault("defaults", {})
        if not isinstance(defaults, dict):
            raise ValueError("unsupported_openclaw_agents_defaults_shape")
        allowed_models = defaults.setdefault("models", {})
        if not isinstance(allowed_models, dict):
            raise ValueError("unsupported_openclaw_agents_defaults_models_shape")
        for key in list(allowed_models):
            if _is_citadel_allowed_model_key(str(key)):
                del allowed_models[key]
        for provider_name, block in provider_blocks.items():
            for model in block.get("models", []) or []:
                if isinstance(model, dict) and model.get("id"):
                    allowed_models.setdefault(f"{provider_name}/{model['id']}", {})
        # OpenClaw 2026.8+ enforces explicit CLI model overrides through a
        # separate modelPolicy.allow list. When that list is already
        # restrictive, add each propagated model ref explicitly so Citadel
        # models remain usable after sync. An absent or empty allow list means
        # unrestricted access, so leave it untouched rather than accidentally
        # converting it into an allow-list policy.
        model_policy = defaults.get("modelPolicy")
        if isinstance(model_policy, dict):
            policy_allow = model_policy.get("allow")
            if isinstance(policy_allow, list) and policy_allow:
                active_wildcards = {f"{provider_name}/*" for provider_name in provider_blocks}
                policy_allow[:] = [
                    item
                    for item in policy_allow
                    if not isinstance(item, str)
                    or not _is_citadel_allowed_model_key(item)
                    or item in active_wildcards
                ]
                existing = {item for item in policy_allow if isinstance(item, str)}
                for provider_name, block in provider_blocks.items():
                    for model in block.get("models", []) or []:
                        if not isinstance(model, dict) or not model.get("id"):
                            continue
                        model_ref = _openclaw_policy_model_ref(provider_name, model["id"])
                        if model_ref is None:
                            continue
                        if model_ref not in existing:
                            policy_allow.append(model_ref)
                            existing.add(model_ref)
        if tool_free_model_ids is not None:
            active_refs: set[str] = set()
            for provider_name, block in provider_blocks.items():
                for model in block.get("models", []) or []:
                    if not isinstance(model, dict) or model.get("id") not in tool_free_model_ids:
                        continue
                    model_ref = _openclaw_policy_model_ref(provider_name, model["id"])
                    if model_ref is not None:
                        active_refs.add(model_ref)
            tools = updated.get("tools")
            if tools is None and active_refs:
                tools = updated.setdefault("tools", {})
            if tools is not None and not isinstance(tools, dict):
                raise ValueError("unsupported_openclaw_tools_shape")
            by_provider = tools.get("byProvider") if isinstance(tools, dict) else None
            if by_provider is None and active_refs:
                by_provider = tools.setdefault("byProvider", {})
            if by_provider is not None and not isinstance(by_provider, dict):
                raise ValueError("unsupported_openclaw_tools_by_provider_shape")
            if by_provider is None:
                return updated
            for key in list(by_provider):
                if (
                    isinstance(key, str)
                    and _is_citadel_allowed_model_key(key)
                    and key not in active_refs
                    and by_provider[key] == {"deny": ["*"]}
                ):
                    del by_provider[key]
            for model_ref in sorted(active_refs):
                policy = by_provider.setdefault(model_ref, {})
                if not isinstance(policy, dict):
                    raise ValueError("unsupported_openclaw_tool_policy_shape")
                deny = policy.setdefault("deny", [])
                if not isinstance(deny, list):
                    raise ValueError("unsupported_openclaw_tool_policy_deny_shape")
                if "*" not in deny:
                    deny.append("*")
        return updated
    providers = updated.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("unsupported_openclaw_providers_shape")
    for key in list(providers):
        if _is_citadel_provider_key(str(key)):
            del providers[key]
    providers.update(provider_blocks)
    return updated




def rewrite_hermes_routing_refs(config: dict[str, Any], replacements: dict[str, str]) -> dict[str, Any]:
    """Rewrite Hermes routing aliases/defaults while preserving provider model lists."""
    updated = copy.deepcopy(config)
    if not replacements:
        return updated
    for key in ("model", "delegation", "auxiliary", "model_aliases"):
        if key in updated:
            rewritten, _changed = replace_model_refs(updated[key], replacements)
            updated[key] = rewritten
    return updated

def merge_hermes_provider(config: dict[str, Any], provider_block: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("hermes_config_must_be_mapping")
    updated = rewrite_hermes_routing_refs(config, DEFAULT_FALLBACK_REPLACEMENTS)
    providers = updated.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("unsupported_hermes_providers_shape")
    providers["citadel"] = provider_block
    return updated


def parse_fleet_sync_config(raw: dict[str, Any] | None) -> FleetSyncConfig:
    raw = raw or {}
    targets = []
    for item in raw.get("targets", []) or []:
        target = FleetTarget(**item)
        if target.enabled:
            targets.append(target)
    return FleetSyncConfig(
        proxy_base_url=raw.get("proxy_base_url", "http://127.0.0.1:18100/v1"),
        proxy_api_key_env=_parse_proxy_api_key_env(raw.get("proxy_api_key_env")),
        health_url=raw.get("health_url", "http://127.0.0.1:18100/admin/status"),
        latest_receipt_path=Path(raw.get("latest_receipt_path", "~/.citadel/fleet-sync/latest.json")).expanduser(),
        backup_dir=Path(raw.get("backup_dir", "~/.citadel/backups/fleet-sync")).expanduser(),
        fallback_replacements=dict(raw.get("fallback_replacements", {}) or {}),
        targets=targets,
    )


def _parse_proxy_api_key_env(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _PROXY_API_KEY_ENV_PATTERN.fullmatch(value) is None:
        raise ValueError("fleet_sync.proxy_api_key_env must be a valid environment variable name")
    return value


def _proxy_api_key_for_rendering(fleet: FleetSyncConfig, *, dry_run: bool) -> str | None:
    """Resolve the configured proxy key without exposing it to receipts."""
    env_name = fleet.proxy_api_key_env
    if env_name is None:
        return None
    token = os.environ.get(env_name)
    if isinstance(token, str) and token and not any(char in token for char in "\x00\r\n"):
        return token
    if dry_run:
        # Dry-run does not write a client config; this non-secret marker lets
        # the prospective diff reflect that auth is configured without using
        # the public legacy placeholder or leaking a token.
        return f"{_DRY_RUN_PROXY_API_KEY_PREFIX}{env_name}}}"
    raise RuntimeError("fleet_sync.proxy_api_key_env_missing")


def gateway_health(url: str, timeout: float = 10.0) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(4096).decode("utf-8", "ignore")
            parsed: Any
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = body[:500]
            return {"ok": 200 <= r.status < 500, "status": r.status, "url": url, "body": parsed}
    except Exception as exc:  # noqa: BLE001 - operator receipt
        return {"ok": False, "url": url, "error": f"{type(exc).__name__}: {exc}"}


def _run_python(target: FleetTarget, code: str, args: list[str], input_text: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    if target.host == "local" and not target.ssh_host:
        cmd = [target.python, "-c", code, *args]
    else:
        ssh = target.ssh_host or target.host
        remote = " ".join([shlex.quote(target.python), "-c", shlex.quote(code), *[shlex.quote(a) for a in args]])
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh, remote]
    return subprocess.run(cmd, input=input_text, text=True, capture_output=True, timeout=timeout, check=False)


_READ_CODE = """
import pathlib, sys
p=pathlib.Path(sys.argv[1]).expanduser()
sys.stdout.write(p.read_text())
"""

_WRITE_CODE = """
import json, os, pathlib, shutil, sys, time
path=pathlib.Path(sys.argv[1]).expanduser()
backup_dir=pathlib.Path(sys.argv[2]).expanduser()
content=sys.stdin.read()
backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
os.chmod(backup_dir, 0o700)
ts=time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
backup=backup_dir / f'{path.name}.{ts}.{os.getpid()}.bak'
shutil.copy2(path, backup)
os.chmod(backup, 0o600)
tmp=path.with_name(f'.{path.name}.citadel-tmp-{os.getpid()}')
try:
    fd=os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(content)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
finally:
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
print(json.dumps({'backup_path': str(backup), 'bytes_written': len(content.encode('utf-8')), 'mode': '0600'}, sort_keys=True))
"""

_SECURE_MODE_CODE = """
import json, os, pathlib, stat, sys
path=pathlib.Path(sys.argv[1]).expanduser()
if not path.is_file():
    raise RuntimeError(f'fleet target is not a regular file: {path}')
before=stat.S_IMODE(path.stat().st_mode)
os.chmod(path, 0o600)
after=stat.S_IMODE(path.stat().st_mode)
if after != 0o600:
    raise RuntimeError(f'fleet target mode verification failed: {path}')
print(json.dumps({'mode_before': f'{before:04o}', 'mode_after': f'{after:04o}', 'mode_hardened': before != after}, sort_keys=True))
"""


def read_target_file(target: FleetTarget, path: str) -> str:
    proc = _run_python(target, _READ_CODE, [path], timeout=30)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"read failed: {path}").strip())
    return proc.stdout


def write_target_file(target: FleetTarget, path: str, content: str, backup_dir: str) -> dict[str, Any]:
    proc = _run_python(target, _WRITE_CODE, [path, backup_dir], input_text=content, timeout=45)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"write failed: {path}").strip())
    return json.loads(proc.stdout)


def secure_target_file_mode(target: FleetTarget, path: str) -> dict[str, Any]:
    proc = _run_python(target, _SECURE_MODE_CODE, [path], timeout=30)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"mode hardening failed: {path}").strip())
    return json.loads(proc.stdout)


def render_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def render_yaml(data: dict[str, Any]) -> str:
    if yaml is None:
        raise RuntimeError("PyYAML is required to sync Hermes config")
    return yaml.safe_dump(data, sort_keys=False)


def attribution_headers_for_target(target: FleetTarget) -> dict[str, str]:
    raw_id = target.id.lower()
    if raw_id.startswith("ada"):
        agent = "Ada"
    elif raw_id.startswith("book"):
        agent = "Book"
    elif raw_id.startswith("spock"):
        agent = "Spock"
    elif raw_id.startswith("scotty"):
        agent = "Scotty"
    elif raw_id.startswith("zora"):
        agent = "Zora"
    elif raw_id.startswith("enterprise"):
        agent = "Enterprise"
    else:
        agent = target.id
    return {
        "X-OpenClaw-Agent": agent,
        "X-OpenClaw-Source": target.kind,
        "X-OpenClaw-Profile": target.id,
    }


def sync_one_target(
    target: FleetTarget,
    records: list[dict[str, Any]],
    fleet: FleetSyncConfig,
    *,
    dry_run: bool,
    proxy_api_key: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": target.id,
        "kind": target.kind,
        "host": target.ssh_host or target.host,
        "ok": False,
        "dry_run": dry_run,
        "files": [],
    }
    try:
        headers = attribution_headers_for_target(target)
        if proxy_api_key is None and fleet.proxy_api_key_env is not None:
            proxy_api_key = _proxy_api_key_for_rendering(fleet, dry_run=dry_run)
        if target.kind == "openclaw":
            provider_blocks = openclaw_provider_blocks(
                records,
                fleet.proxy_base_url,
                headers=headers,
                proxy_api_key=proxy_api_key,
            )
            bucket_counts = {name: len(block.get("models", []) or []) for name, block in provider_blocks.items()}
            paths = [target.config_path]
            if target.models_path and target.models_path not in paths:
                paths.append(target.models_path)
            for path in paths:
                original_text = read_target_file(target, path)
                original = json.loads(original_text)
                tool_free_model_ids = {
                    str(record.get("id"))
                    for record in records
                    if record.get("provider") == "openai-codex" and record.get("id")
                }
                updated = merge_openclaw_provider(
                    original,
                    provider_blocks,
                    fallback_replacements=fleet.fallback_replacements,
                    tool_free_model_ids=tool_free_model_ids,
                )
                rendered = render_json(updated)
                file_receipt = {
                    "path": redacted_path(path),
                    "sha256_before": sha256_text(original_text),
                    "sha256_after_expected": sha256_text(rendered),
                    "changed": updated != original,
                    "model_count": len(records),
                    "provider_count": len(provider_blocks),
                    "bucket_counts": bucket_counts,
                }
                if not dry_run:
                    write_info: dict[str, Any] | None = None
                    if file_receipt["changed"]:
                        backup_dir = str((fleet.backup_dir / target.id) if target.host == "local" and not target.ssh_host else Path(f"~/.citadel/backups/fleet-sync/{target.id}"))
                        write_info = write_target_file(target, path, rendered, backup_dir)
                    mode_info = secure_target_file_mode(target, path)
                    reread = read_target_file(target, path)
                    try:
                        verified = json.loads(reread) == updated
                    except (TypeError, ValueError):
                        verified = False
                    file_receipt.update({
                        "sha256_after": sha256_text(reread),
                        "backup_path": redacted_path(write_info["backup_path"]) if write_info else None,
                        **mode_info,
                        "verified": verified,
                    })
                result["files"].append(file_receipt)
        elif target.kind == "hermes":
            provider = hermes_provider_block(
                records,
                fleet.proxy_base_url,
                headers=headers,
                proxy_api_key=proxy_api_key,
            )
            original_text = read_target_file(target, target.config_path)
            if yaml is None:
                raise RuntimeError("PyYAML is required to sync Hermes config")
            parsed = yaml.safe_load(original_text) or {}
            previous_replacements = DEFAULT_FALLBACK_REPLACEMENTS.copy()
            try:
                DEFAULT_FALLBACK_REPLACEMENTS.clear()
                DEFAULT_FALLBACK_REPLACEMENTS.update(fleet.fallback_replacements)
                updated = merge_hermes_provider(parsed, provider)
            finally:
                DEFAULT_FALLBACK_REPLACEMENTS.clear()
                DEFAULT_FALLBACK_REPLACEMENTS.update(previous_replacements)
            rendered = render_yaml(updated)
            file_receipt = {
                "path": redacted_path(target.config_path),
                "sha256_before": sha256_text(original_text),
                "sha256_after_expected": sha256_text(rendered),
                "changed": updated != parsed,
                "model_count": len(provider["models"]),
            }
            if not dry_run:
                write_info = None
                if file_receipt["changed"]:
                    backup_dir = str((fleet.backup_dir / target.id) if target.host == "local" and not target.ssh_host else Path(f"~/.citadel/backups/fleet-sync/{target.id}"))
                    write_info = write_target_file(target, target.config_path, rendered, backup_dir)
                mode_info = secure_target_file_mode(target, target.config_path)
                reread = read_target_file(target, target.config_path)
                try:
                    verified = yaml.safe_load(reread) == updated
                except Exception:
                    verified = False
                file_receipt.update({
                    "sha256_after": sha256_text(reread),
                    "backup_path": redacted_path(write_info["backup_path"]) if write_info else None,
                    **mode_info,
                    "verified": verified,
                })
            result["files"].append(file_receipt)
        else:
            raise ValueError(f"unsupported_target_kind:{target.kind}")
        result["ok"] = all(f.get("verified", True if dry_run else False) for f in result["files"])
    except Exception as exc:  # noqa: BLE001 - receipt must survive partial fleet failures
        result["error"] = _redacted_error(exc, proxy_api_key)
        result["ok"] = False
    return result


def codex_route_records_from_config(cfg: LMOConfig) -> list[dict[str, Any]]:
    """Build catalog records for configured Codex routes without probing them.

    Fleet propagation must be able to expand exposed aliases such as
    ``citadel/luna`` even though Codex app-server profiles are intentionally
    not started during sync. Canonical account-pool routes remain hidden from
    downstream clients; only their exposed aliases are eligible for export.
    """
    provider = getattr(cfg, "openai_codex", None)
    if provider is None or not bool(getattr(provider, "enabled", False)):
        return []
    routes = getattr(provider, "models", {}) or {}
    profiles = getattr(provider, "profiles", {}) or {}
    account_pools = getattr(provider, "account_pools", {}) or {}
    records: list[dict[str, Any]] = []
    for route_id, route in routes.items():
        provider_name = getattr(route, "provider", None)
        account_pool_id = getattr(route, "account_pool", None)
        if isinstance(route, dict):
            provider_name = route.get("provider")
            account_pool_id = route.get("account_pool")
        if provider_name != "openai-codex":
            continue
        pool = account_pools.get(account_pool_id) if hasattr(account_pools, "get") else None
        if pool is None or not bool(getattr(pool, "enabled", False)):
            if isinstance(pool, dict):
                pool_enabled = bool(pool.get("enabled", False))
            else:
                pool_enabled = False
            if pool is None or not pool_enabled:
                continue
        pool_authorization_group = getattr(pool, "authorization_group", None)
        pool_profile_ids = getattr(pool, "profiles", ())
        if isinstance(pool, dict):
            pool_authorization_group = pool.get("authorization_group")
            pool_profile_ids = pool.get("profiles", ())
        if not isinstance(pool_profile_ids, (list, tuple)):
            continue
        has_eligible_profile = False
        for profile_id in pool_profile_ids:
            profile = profiles.get(profile_id) if hasattr(profiles, "get") else None
            if profile is None:
                continue
            profile_enabled = bool(getattr(profile, "enabled", False))
            profile_contained = bool(getattr(profile, "containment_verified", False))
            profile_authorization_group = getattr(profile, "authorization_group", None)
            if isinstance(profile, dict):
                profile_enabled = bool(profile.get("enabled", False))
                profile_contained = bool(profile.get("containment_verified", False))
                profile_authorization_group = profile.get("authorization_group")
            if (
                profile_enabled
                and profile_contained
                and isinstance(pool_authorization_group, str)
                and bool(pool_authorization_group)
                and isinstance(profile_authorization_group, str)
                and profile_authorization_group == pool_authorization_group
            ):
                has_eligible_profile = True
                break
        if not has_eligible_profile:
            continue
        canonical_id = getattr(route, "id", route_id)
        upstream_model = getattr(route, "upstream_model", None)
        failure_domain = getattr(route, "failure_domain", None)
        if isinstance(route, dict):
            canonical_id = route.get("id", route_id)
            upstream_model = route.get("upstream_model")
            failure_domain = route.get("failure_domain")
        if not isinstance(canonical_id, str) or not canonical_id:
            continue
        records.append({
            "id": canonical_id,
            "provider": "openai-codex",
            "endpoint": "codex-app-server",
            "route_model": str(upstream_model or ""),
            "configured": True,
            "routeable": True,
            "healthy": True,
            "loaded": False,
            "state": "configured",
            "benchmark_eligible": False,
            "expose_to_openclaw": False,
            "error": None,
            "context_window": None,
            "max_output_tokens": None,
            "context_source": None,
            "max_output_source": None,
            "failure_domain": str(failure_domain or "openai-codex-service"),
        })
    return records


def read_latest_fleet_receipt(path: Path) -> dict[str, Any] | None:
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"failed_to_read_latest_receipt:{type(exc).__name__}: {exc}", "path": str(path)}


def sync_fleet(cfg: LMOConfig, fleet: FleetSyncConfig, *, dry_run: bool, receipt_out: Path | None = None, auth_cache: AuthCache | None = None) -> dict[str, Any]:
    """Run the fleet sync. The same AuthCache is used for catalog discovery and
    gateway-health probe so a CLI process can show cache hits in its receipt."""
    cache = auth_cache or AuthCache()
    proxy_api_key_error: str | None = None
    try:
        # Resolve before any target write. The value is held only in memory and
        # is never placed in the receipt or an operator-facing error string.
        proxy_api_key = _proxy_api_key_for_rendering(fleet, dry_run=dry_run)
    except RuntimeError as exc:
        proxy_api_key = None
        proxy_api_key_error = str(exc)
    discovered_records = [
        r.to_dict()
        for r in discover_catalog(cfg.endpoints, cfg.policies, cfg.model_roots, cache)
        if r.routeable
    ]
    routeable_records = _dedupe_records(codex_route_records_from_config(cfg) + discovered_records)
    exposed_records = [
        r
        for r in routeable_records
        if r["expose_to_openclaw"] and r.get("provider") != "openai-codex"
    ]
    records = _dedupe_records(exposed_records + alias_records_from_config(routeable_records, cfg))
    health = gateway_health(fleet.health_url)
    receipt: dict[str, Any] = {
        "operation": "sync_fleet",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "dry_run": dry_run,
        "proxy_base_url": fleet.proxy_base_url,
        "health": health,
        "model_count": len(records),
        "model_ids_sample": [r["id"] for r in records[:10]],
        "auth_cache_stats": cache.stats(),
        "targets": [],
    }
    if proxy_api_key_error is not None:
        receipt["ok"] = False
        receipt["error"] = proxy_api_key_error
    elif not records:
        receipt["ok"] = False
        receipt["error"] = "no_routeable_exposed_models"
    elif health.get("ok") is not True:
        receipt["ok"] = False
        receipt["error"] = "citadel_health_check_failed"
    else:
        if fleet.proxy_api_key_env is None:
            # Preserve the legacy call shape for unconfigured fleet auth.
            receipt["targets"] = [
                sync_one_target(target, records, fleet, dry_run=dry_run)
                for target in fleet.targets
            ]
        else:
            receipt["targets"] = [
                sync_one_target(
                    target,
                    records,
                    fleet,
                    dry_run=dry_run,
                    proxy_api_key=proxy_api_key,
                )
                for target in fleet.targets
            ]
        receipt["ok"] = bool(receipt["targets"]) and all(t.get("ok") for t in receipt["targets"])
    out = receipt_out or fleet.latest_receipt_path
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return receipt
