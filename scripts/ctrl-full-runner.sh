#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "[ctrl] full gate start (citadel/python)"
python3 -m py_compile lmo/*.py
python3 -m pytest tests/ -q
bash scripts/gate.sh
echo "[ctrl] full gate passed ✅"
