# Citadel Codex images

Base: deployed 13bcee52b268e716cbdd6244d900c461ea56ba60. Owner: Ada.

- [x] RED tests: native ordered images, mixed tools/history, validation, detail omission.
- [x] Implement native multimodal input; preserve existing text/tool contracts.
- [x] Focused and full pytest gates; review final diff.
- [ ] Commit and promote immutable release with rollback.
- [ ] Live image delivery probe, then five frozen v41_t30 attempts separately.

Acceptance: native image items preserve message/part order; validated data/HTTPS URLs; bounded counts and sizes; no unsupported detail sent; live GPT-6.1 identifies image content. Preserve original 74.4 benchmark. Files: lmo/codex_chat.py, lmo/server.py, tests/test_codex_chat_images.py, existing unsupported-image tests. Resume: reread this plan, inspect worktree/status and receipts before acting.

Verification: RED 5 failed, 13 passed. GREEN focused 104 passed, 10 subtests; full 735 passed, 2 skipped, 283 subtests. Final source hashes unchanged; git diff --check passed.
