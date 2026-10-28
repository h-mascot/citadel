#!/usr/bin/env python3
from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Mapping


_PLACEHOLDERS = {
    "changeme",
    "none",
    "null",
    "placeholder",
    "replace-me",
    "replace_me",
    "your-api-key",
    "your_api_key",
}


def _usable_value(value: object) -> str | None:
    if isinstance(value, Mapping):
        for key in ("value", "key", "apiKey", "api_key"):
            nested = _usable_value(value.get(key))
            if nested:
                return nested
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value.lower() in _PLACEHOLDERS or (value.startswith("${") and value.endswith("}")):
        return None
    return value


def _hermes_provider_key(home: pathlib.Path, provider: str) -> str | None:
    config_path = home / ".hermes" / "config.yaml"
    if not config_path.is_file():
        return None
    try:
        import yaml

        data = yaml.safe_load(config_path.read_text(errors="ignore"))
    except Exception:
        return None
    if not isinstance(data, Mapping):
        return None
    providers = data.get("providers")
    if not isinstance(providers, Mapping):
        return None
    config = providers.get(provider)
    if not isinstance(config, Mapping):
        return None
    return _usable_value(config.get("api_key")) or _usable_value(config.get("apiKey"))


def _openclaw_provider_key(home: pathlib.Path, provider: str) -> str | None:
    candidates = [
        home / ".openclaw" / "openclaw.json",
        home / "hermes-migrate-staging" / "openclaw.json",
    ]
    candidates.extend(sorted(home.glob("archive/openclaw-retired-*/runtime/.openclaw/openclaw.json"), reverse=True))
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(errors="ignore"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, Mapping):
            continue
        models = data.get("models")
        providers = models.get("providers") if isinstance(models, Mapping) else None
        if not isinstance(providers, Mapping):
            continue
        config = providers.get(provider)
        if not isinstance(config, Mapping):
            continue
        value = _usable_value(config.get("apiKey"))
        if value:
            return value
    return None


def resolve_provider_key(provider: str, home: pathlib.Path) -> str | None:
    return _hermes_provider_key(home, provider) or _openclaw_provider_key(home, provider)


def main() -> int:
    provider = sys.argv[1]
    key_name = sys.argv[2]
    value = resolve_provider_key(provider, pathlib.Path.home())
    if not value:
        raise SystemExit(f"missing apiKey for provider {provider} in Hermes/OpenClaw migration configs")
    print(json.dumps({"values": {key_name: value}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
