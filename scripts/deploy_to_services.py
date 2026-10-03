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


def main() -> None:
    command = sys.argv[1]
    if command == "validate-launch-agents":
        validate_launch_agents(sys.argv[2:])
    elif command == "proxy-auth-env":
        proxy_auth_env(sys.argv[2])
    else:
        raise SystemExit(f"unknown deploy helper command: {command}")


if __name__ == "__main__":
    main()
