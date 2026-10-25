#!/usr/bin/env python3
from __future__ import annotations

import json
import pathlib
import sys


def main() -> int:
    key_name = sys.argv[1]
    env_path = pathlib.Path(sys.argv[2]).expanduser()
    value = None
    for line in env_path.read_text(errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw = stripped.split("=", 1)
        if key.strip() == key_name:
            value = raw.strip().strip('"').strip("'")
            break
    if not value:
        raise SystemExit(f"missing {key_name} in {env_path}")
    print(json.dumps({"values": {key_name: value}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
