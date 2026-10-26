# EntityBuilder Codex frame repair — 2026-10-26

Acceptance: >1 MiB input echo accepted by Codex transport; bounded oversize rejection remains; Codex suite passes; large-context live request succeeds and EntityBuilder runtime is exercised. Preserve live failover/handshake changes. Do not restart EntityBuilder. Never restart Citadel with active requests.

- [x] Inspect exact deployed release and profile runtime.
- [x] Isolate deployed HEAD d3083fd and copy four live failover files unchanged.
- [x] Reproduce oversized user-message echo before changing production.
- [x] Implement smallest bounded fix and verify neighboring suite + repository gate.
- [x] Commit, install new immutable release preserving live behavior, and verify large request.
- [x] Exercise EntityBuilder and record exact limitations.

Files: lmo/codex_provider.py, tests/test_codex_transport.py, docs/plans/.
Resume: read this plan, git status, verify source hashes and proceed at first unchecked item.
