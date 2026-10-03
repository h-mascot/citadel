#!/usr/bin/env python3
"""Small file based checks used by scripts/gate.sh.

Keeping these checks in a file avoids Homebrew Bash heredoc handling in the
gate while leaving all gate decisions visible and testable in Python.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text())


def isolate_config(source: Path, target: Path, state_path: Path, receipt_dir: Path) -> None:
    config = _load_json(source)
    config["state_path"] = str(state_path)
    config["receipt_dir"] = str(receipt_dir)
    target.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")


def assert_status(status_path: Path, expected_state_path: Path) -> None:
    obj = _load_json(status_path)
    assert obj.get("ok") is True, obj
    actual_state_path = Path(obj.get("state_path", "")).resolve()
    expected_state_path = expected_state_path.resolve()
    assert actual_state_path == expected_state_path, (actual_state_path, expected_state_path)
    print(
        {
            "cli_status_ok": obj.get("ok"),
            "state_path": str(actual_state_path),
            "catalog": len(obj.get("catalog", [])),
            "ram_gate_ok": (obj.get("ram_gate") or {}).get("ok"),
        }
    )


def assert_admin_status(status_path: Path, label: str) -> None:
    obj = _load_json(status_path)
    assert obj.get("ok") is True, obj
    print({f"{label}_status_ok": obj.get("ok"), "catalog_count": obj.get("catalog_count")})


def assert_models(models_path: Path) -> None:
    obj = _load_json(models_path)
    count = len(obj.get("data", []))
    assert count > 0, obj
    print({"citadel_route_models": count})


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    isolate_parser = subparsers.add_parser("isolate-config")
    isolate_parser.add_argument("source", type=Path)
    isolate_parser.add_argument("target", type=Path)
    isolate_parser.add_argument("state_path", type=Path)
    isolate_parser.add_argument("receipt_dir", type=Path)

    status_parser = subparsers.add_parser("assert-status")
    status_parser.add_argument("status", type=Path)
    status_parser.add_argument("expected_state_path", type=Path)

    admin_parser = subparsers.add_parser("assert-admin-status")
    admin_parser.add_argument("status", type=Path)
    admin_parser.add_argument("label")

    models_parser = subparsers.add_parser("assert-models")
    models_parser.add_argument("models", type=Path)

    args = parser.parse_args()
    if args.command == "isolate-config":
        isolate_config(args.source, args.target, args.state_path, args.receipt_dir)
    elif args.command == "assert-status":
        assert_status(args.status, args.expected_state_path)
    elif args.command == "assert-admin-status":
        assert_admin_status(args.status, args.label)
    elif args.command == "assert-models":
        assert_models(args.models)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
