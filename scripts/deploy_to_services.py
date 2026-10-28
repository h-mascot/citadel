#!/usr/bin/env python3
"""Python helpers used by deploy-to-services.sh without inline here-documents."""

from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path


def validate_launch_agents(args: list[str]) -> None:
    service_plist, fleet_plist, app_dir, launcher, config = args
    expected = {
        service_plist: "ai.enterprise.citadel",
        fleet_plist: "ai.enterprise.citadel.fleet-sync",
    }
    for raw_path, label in expected.items():
        path = Path(raw_path)
        if not path.is_file():
            raise SystemExit(f"installed LaunchAgent is missing: {path}")
        with path.open("rb") as handle:
            data = plistlib.load(handle)
        program_arguments = data.get("ProgramArguments") or []
        if data.get("Label") != label:
            raise SystemExit(f"installed LaunchAgent has wrong label: {path}")
        if (
            not program_arguments
            or program_arguments[0] != launcher
            or config not in program_arguments
        ):
            raise SystemExit(
                f"installed LaunchAgent does not target immutable app paths: {path}"
            )
        if data.get("WorkingDirectory") != app_dir:
            raise SystemExit(
                f"installed LaunchAgent has wrong working directory: {path}"
            )
        if "CITADEL_PROXY_API_KEY" in (data.get("EnvironmentVariables") or {}):
            raise SystemExit(
                f"installed LaunchAgent must not embed proxy credentials: {path}"
            )


def proxy_auth_env(config_path: str) -> None:
    with open(config_path, encoding="utf-8") as handle:
        data = json.load(handle)

    def env_name(value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    fleet_sync = data.get("fleet_sync")
    if fleet_sync is None:
        fleet_sync = {}
    if not isinstance(fleet_sync, dict):
        raise SystemExit("fleet_sync must be an object")
    server_env = env_name(data.get("proxy_api_key_env"))
    fleet_env = env_name(fleet_sync.get("proxy_api_key_env"))
    if server_env != fleet_env:
        raise SystemExit(
            "server and fleet proxy_api_key_env must both equal CITADEL_PROXY_API_KEY"
        )
    if server_env and server_env != "CITADEL_PROXY_API_KEY":
        raise SystemExit(
            "server and fleet proxy_api_key_env must both equal CITADEL_PROXY_API_KEY"
        )
    print(server_env)


def discover_runtime_config(plist_path: str, app_dir: str, service_root: str, tree: str) -> None:
    bundled = Path(app_dir) / "config/enterprise.example.json"
    plist = Path(plist_path)
    if plist.is_file():
        with plist.open("rb") as handle:
            args = plistlib.load(handle).get("ProgramArguments") or []
        if args and args[0] == str(Path(app_dir) / "scripts/run-with-proxy-secret.sh"):
            if args.count("--config") != 1:
                raise SystemExit("installed LaunchAgent must specify exactly one --config")
            index = args.index("--config") + 1
            if index >= len(args) or not Path(args[index]).is_absolute():
                raise SystemExit("installed LaunchAgent config path must be absolute")
            config = Path(args[index])
            print(Path(tree) / "config/enterprise.example.json" if config == bundled else config)
            return
    external = Path(service_root) / "runtime/enterprise.example.json"
    print(external if external.is_file() else Path(tree) / "config/enterprise.example.json")


def smoke_model(config_path: str, requested: str = "") -> None:
    with open(config_path, encoding="utf-8") as handle:
        data = json.load(handle)
    aliases = {**data.get("model_aliases", {}), **data.get("aliases", {})}
    candidates = {
        name: value.get("target", "")
        for name, value in aliases.items()
        if isinstance(value, dict) and value.get("expose", True)
        and value.get("enabled", True)
        and str(value.get("target", "")).startswith("openai-codex/")
    }
    if requested.startswith("openai-codex/"):
        matches = sorted(name for name, target in candidates.items() if target == requested)
        if not matches:
            raise SystemExit("Codex smoke requires an exposed alias for " + requested)
        print("citadel/gpt61-sol" if "citadel/gpt61-sol" in matches else matches[0])
    elif requested:
        print(requested)
    elif data.get("providers", {}).get("openai-codex", {}).get("enabled", False):
        if not candidates:
            raise SystemExit("enabled Codex provider has no exposed alias for deployment smoke")
        print("citadel/gpt61-sol" if "citadel/gpt61-sol" in candidates else sorted(candidates)[0])


def smoke_ready(model: str) -> None:
    for row in json.load(sys.stdin).get("data", []):
        if row.get("id") != model:
            continue
        metadata = row.get("metadata") or {}
        if any(source.get(key) is False for source in (row, metadata)
               for key in ("routeable", "target_routeable", "healthy")):
            break
        return
    raise SystemExit(1)


def main() -> None:
    command = sys.argv[1]
    if command == "discover-runtime-config":
        discover_runtime_config(*sys.argv[2:])
    elif command == "smoke-model":
        smoke_model(*sys.argv[2:])
    elif command == "smoke-ready":
        smoke_ready(sys.argv[2])
    elif command == "validate-launch-agents":
        validate_launch_agents(sys.argv[2:])
    elif command == "proxy-auth-env":
        proxy_auth_env(sys.argv[2])
    else:
        raise SystemExit(f"unknown deploy helper command: {command}")


if __name__ == "__main__":
    main()
