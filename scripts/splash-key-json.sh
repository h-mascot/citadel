#!/usr/bin/env bash
set -euo pipefail
python3 - <<PY
import json, pathlib
v = pathlib.Path("/Users/enterprise/.citadel/secrets/splash-api-key").read_text().strip()
print(json.dumps({"SPLASH_API_KEY": v}))
PY
