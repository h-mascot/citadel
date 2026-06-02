# Citadel Build Plan

- [x] Read-only catalog and endpoint probes.
- [x] SQLite state store for catalog snapshots, events, receipts, and benchmark leases.
- [x] OpenAI-compatible `/v1/models` and `/v1/chat/completions` proxy.
- [x] `/v1/completions` proxy.
- [x] Request active count, request count, and `last_used_at` tracking.
- [x] Per-policy concurrency guard with `429 model_busy`.
- [x] Ollama-native residency adapter using `/api/generate` `keep_alive` and `/api/ps` verification.
- [x] Idle TTL reaper that unloads idle models when policy allows and no active requests exist.
- [x] RAM gate in status, cold-load path, and benchmark lease path.
- [x] Benchmark lease acquire/release gate.
- [x] Admin model `load`, `warm`, `probe`, and `unload` actions.
- [x] OpenClaw sync dry-run/apply with backup, hashes, gateway smokes, and rollback receipt.
- [x] macOS LaunchAgent packaging.
- [x] Enterprise Caddy route at `http://citadel.e` with `http://localmodels.e` kept as compatibility alias.
- [x] GitHub Actions CI.

Remaining explicit operator-policy items before broad production use:

- Configure exact non-Ollama `load_command` / `unload_command` policies per runtime after command receipts are known.
- Add Hermes config writer only after a concrete Hermes target config path is approved.
- Expand live controlled residency tests beyond Ollama to one low-risk non-Ollama service once safe commands are documented.
