#!/usr/bin/env bash
set -euo pipefail
key_path="${GROQ_API_KEY_FILE:-/Users/enterprise/Claws/Ada/clawd/secrets/groq-whisper.key}"
python3 - "$key_path" <<'PY'
import json
import pathlib
import sys

key_path = pathlib.Path(sys.argv[1]).expanduser()
value = key_path.read_text(errors="ignore").strip()
if not value:
    raise SystemExit(f"missing GROQ_API_KEY in {key_path}")
print(json.dumps({"values": {"GROQ_API_KEY": value}}))
PY
