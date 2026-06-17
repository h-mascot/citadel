#!/usr/bin/env bash
set -euo pipefail

echo "[ctrl] Running in production mode (python)"

echo 'Python: no build step' || { echo "[ctrl] build failed"; exit 1; }

if pytest 2>/dev/null; then
  echo "[ctrl] tests passed"
else
  echo "[ctrl] tests failed"
  exit 1
fi

echo "[ctrl] gate passed ✅"
