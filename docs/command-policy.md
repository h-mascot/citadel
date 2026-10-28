# Model Load/Unload Command Policy

Status: blocked for real service commands until the concrete service manager command is known.

## Current small non-Ollama target

- Provider: `rapid-mlx`
- Model: `qwen35-2b-mlx4`
- Endpoint: `http://127.0.0.1:18083/v1`
- Policy: exposed to OpenClaw and benchmark-eligible, but no real `load_command` or `unload_command` is configured.

## Why blocked

The previous placeholder `/bin/true` command was intentionally removed. It made the policy look successful while not starting or stopping anything. That is worse than a clean block.

To enable real load/unload for `rapid-mlx`, add explicit commands only after confirming:

1. The command targets only the intended local `rapid-mlx` service/model.
2. It does not restart OpenClaw, Ollama, OrbStack, or unrelated local model servers.
3. `load_command` is followed by `/v1/models` health confirmation for `qwen35-2b-mlx4`.
4. `unload_command` is reversible and leaves the endpoint in a known state.
5. The command has been tested manually outside LMO once.

Until then, `lmo model rapid-mlx/qwen35-2b-mlx4 load` fails closed with `no_load_command_configured`, and `unload` fails with `no_command_configured`.
