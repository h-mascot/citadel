#!/bin/zsh
# Splash serve wrapper: lease-style lifecycle for launchd.
# Splash hardcodes 127.0.0.1:8000 (PORT=8000 in launcher.py; no env override in 1.0).
# Coexists with Kokoro TTS (0.0.0.0:8000 wildcard) ONLY because macOS lets the more
# specific 127.0.0.1 binding win for localhost traffic. Localhost TTS callers on
# Enterprise would hit Splash instead of Kokoro — known limitation, tracked 2026-09-19.
set -euo pipefail

exec /opt/homebrew/bin/splash serve \
  --model incoai/Qwen3.8-27B-Splash \
  --api-key "${SPLASH_API_KEY:?SPLASH_API_KEY required}" \
  --no-webui
