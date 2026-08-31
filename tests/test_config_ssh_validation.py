from __future__ import annotations

import json
from pathlib import Path

import pytest

from lmo.config import load_config


GOOD = [
    "/usr/bin/ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "daystrom-u1",
    "/opt/start",
]


def _write_config(tmp_path: Path, command: list[str]) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "endpoints": [],
        "policies": {
            "default": {
                "load_command": command,
                "unload_command": command,
            }
        },
    }))
    return path


def test_config_loader_rejects_ssh_option_assignment_parsed_as_hostname(tmp_path: Path):
    malformed = GOOD.copy()
    malformed.pop(3)  # omit the second -o before ConnectTimeout=10
    config = _write_config(tmp_path, malformed)

    with pytest.raises(ValueError, match="ConnectTimeout=10.*-o"):
        load_config(config)


def test_config_loader_accepts_well_formed_ssh_lifecycle_commands(tmp_path: Path):
    cfg = load_config(_write_config(tmp_path, GOOD))
    assert cfg.policies["default"].load_command == GOOD
