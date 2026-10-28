#!/usr/bin/env python3
"""Provision private working directories for enabled Codex app-server profiles."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def _ensure_directory(path: Path, *, profile_id: str) -> None:
    # Match config/runtime validation: collapse lexical `..` segments and
    # canonicalize symlinked parents before creating anything.
    path = Path(os.path.realpath(os.path.abspath(os.fspath(path))))

    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            raise SystemExit(f"cannot create Codex transport cwd: {path}")
        cursor = parent

    if cursor.is_symlink() or not cursor.is_dir():
        raise SystemExit(f"Codex transport cwd parent is not a directory: {cursor}")

    for directory in reversed(missing):
        directory.mkdir()
        directory.chmod(0o700)

    if not path.is_dir() or path.is_symlink():
        raise SystemExit(
            f"Codex profile {profile_id!r} transport cwd is not a directory: {path}"
        )
    print(f"Codex runtime cwd ready: {path}")


def ensure_codex_runtime_dirs(config_path: Path) -> None:
    with config_path.open(encoding="utf-8") as handle:
        data = json.load(handle)

    provider = (data.get("providers") or {}).get("openai-codex") or {}
    if not provider.get("enabled"):
        print("Codex provider disabled; runtime cwd preparation skipped")
        return

    profiles = provider.get("profiles") or {}
    for profile_id, profile in profiles.items():
        if not isinstance(profile, dict) or not profile.get("enabled"):
            continue
        transport = profile.get("transport") or {}
        cwd_value = transport.get("cwd")
        if not isinstance(cwd_value, str) or not cwd_value.startswith("/"):
            raise SystemExit(
                f"Codex profile {profile_id!r} has no absolute transport cwd"
            )
        _ensure_directory(Path(cwd_value), profile_id=profile_id)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} CONFIG", file=sys.stderr)
        return 2
    ensure_codex_runtime_dirs(Path(argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
