# DGX live alias discovery
- [x] Trace retired route and verify reachable Ablit lane and health capacity.
- [x] Implement bounded discovery in shared alias resolver and preserve admission leases.
- [x] Test switching, empty/ambiguous discovery, recovery, and capacity.
- [x] Back up canonical runtime config; validate with real loader.
- [ ] Promote canonical service with rollback; verify routed chat/SSE and admission.
Files: lmo/config.py, lmo/server.py, lmo/state.py, tests/test_live_alias.py, docs.
Resume: read this plan; do not rebuild Ablit or touch unrelated source edits.

Verification: 748 passed, 2 skipped, 287 subtests passed. Staged loader resolves Ablit via 18889 at four slots. Backup: /Users/enterprise/Services/Citadel/runtime/enterprise.example.json.bak-dgx-live-20261021T114904Z
Post-promote fix: truncated/empty discovery bodies on one lane (mid-reset) now skip that lane only; global fail-closed remains for malformed-but-intact payloads. 749 passed, 2 skipped, 287 subtests.
