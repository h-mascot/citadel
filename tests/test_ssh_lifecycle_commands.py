from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "enterprise.example.json"
SSH_OPTIONS_WITH_ARGUMENTS = {
    "-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J",
    "-L", "-l", "-m", "-O", "-o", "-P", "-p", "-Q", "-R", "-S",
    "-W", "-w",
}


def _ssh_hostname(argv: list[str]) -> str:
    index = 1
    while index < len(argv):
        token = argv[index]
        if token == "--":
            index += 1
            break
        if token in SSH_OPTIONS_WITH_ARGUMENTS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    assert index < len(argv), f"SSH command has no hostname: {argv!r}"
    return argv[index]


def test_ssh_lifecycle_commands_do_not_parse_options_as_hostnames():
    data = json.loads(CONFIG.read_text())
    checked = []
    for policy_name, policy in data.get("policies", {}).items():
        for command_name in ("load_command", "unload_command"):
            argv = policy.get(command_name) or []
            if not argv or Path(argv[0]).name != "ssh":
                continue
            hostname = _ssh_hostname(argv)
            checked.append((policy_name, command_name, hostname))
            assert "=" not in hostname, (
                f"{policy_name}.{command_name} parses {hostname!r} as the SSH hostname; "
                "option assignments such as ConnectTimeout=10 must be preceded by '-o'"
            )
    assert checked, "expected at least one SSH lifecycle command in enterprise config"
