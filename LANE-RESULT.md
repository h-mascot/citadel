# obs-wave1 G4 — per-attempt usage ledger

Worktree: `/Users/enterprise/Code/citadel-worktrees/obs-wave1-g4`.
Branch: `feat/obs-wave1-attempt-ledger`; base: `17a614d`; host: `mac.lan`.
Implementation commit: `93bd826` (`feat(obs-wave1-g4): record immutable per-dispatch usage`).

## Result

Implemented the G4 ledger, guarded by `observability_wave1_enabled`.
The existing default remains false. No production configuration was changed.

- Additive `attempt_usage_ledger` schema with instance/ordinal primary key,
  enum/range constraints, immutable attribution, nullable usage and provenance.
- Actual dispatch hooks cover hosted pool retries, native Google branches,
  active local failover, MLX/vLLM and Codex turn starts. Selection, setup and
  pre-dispatch rejection create no attempt row.
- Finalization seals one snapshot. Targeted idempotent insertion compares
  immutable content and preserves the original on conflict. Historical reads
  have no account/principal/trace deletion dependency.
- Usage preserves known zero, partial/unknown counts, invalid/conflicting
  values, protocol-specific cumulative authority and provider namespaces.
  No estimation, pricing, generic billing arithmetic or historical backfill.
- Incremental SSE selection retains bounded usage metadata, skips arbitrary
  content, handles multiline and split framing, and returns unchanged bytes.
- One bounded writer retains ownership during retry; nonblocking admission,
  conservative memory charging, bounded SQLite contention and shutdown,
  failure diagnostics and pending/age counters are included.

Provider dispatch/fixture matrix, protected read helper, legacy trace collision
behavior and G3 integration contract are documented in
`docs/plans/2026-10-27-obs-wave1-g4-ledger.md`.

## Verification

Commands ran in this worktree. Loopback suites used authorized sandbox
escalation to bind `127.0.0.1`; no real provider calls were required.

1. `python -m pytest tests/test_obs_wave1_v03*.py tests/test_obs_wave1_v05*.py -q`
   — exit **0**, **81 passed in 23.19s**.
   Log: `/private/tmp/obs-wave1-g4-focused-final.log`.
2. Required broad regression command:

```sh
python -m pytest -q \
  --deselect=tests/test_benign_disconnect_logging.py::BenignDisconnectLoggingCase::test_genuine_handler_exception_still_reaches_default_handler \
  --deselect=tests/test_codex_smoke.py::CodexCompatibilitySmokeTests::test_real_openai_compatible_chat_request_through_codex_adapter \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_duplicate_stale_id_terminates_child \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_environment_is_explicit_minimal_and_caller_allowlisted \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_long_host_path_is_normalized_to_bounded_absolute_entries \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_notification_is_demultiplexed_before_matching_response
```

   — exit **0**, **854 passed, 2 skipped, 6 deselected, 287 subtests passed
   in 232.82s (0:03:52)**. This is the stated 773-test baseline plus 81 new
   cases, with no new failures.
   Log: `/private/tmp/obs-wave1-g4-broad-final.log`.
3. `python -m py_compile lmo/*.py` — exit **0**.
4. `git diff --cached --check` — exit **0**.
5. `/Users/enterprise/.codex/skills/codex-review/scripts/codex-review --mode local --output /private/tmp/obs-wave1-g4-review.log`
   — exit **0**. One advisory proposed marking ordinary JSON responses as
   stream-serving. Rejected: SPEC section 11 makes nonstream stream-taxonomy
   fields inapplicable; an inline invariant documents that distinction.
   Actual buffered SSE forwarding separately records serving/delivery facts.
   Independent correctness review validated the final EOF, malformed usage
   and buffered-SSE fixes and reported no remaining findings.

The first broad run overlapped implementation/test edits: exit 1, 813 passed,
3 failed, 2 skipped, 6 deselected, 287 subtests. Its failures were an older
cancellation fixture, the corrected Anthropic fixture path, and source
inspection with stale loaded line numbers while server.py changed. The final
frozen run above supersedes it. No baseline exclusions were added.

Coverage includes actual provider dispatch and attribution, hidden retries,
concurrent reused public IDs, cancellation/late finalizers, unknown/zero/
partial/invalid/conflicting/cumulative usage, cache namespaces/conflicts,
account removal/reopen, idempotency defects, writer admission/retry ownership,
transaction rollback, observer failure parity, byte partitioning and bounded
content skipping. The broad suite also exercises the existing V01 boundary.

## Remaining integration and limits

- G3 owns the terminal classifier and `request_stream_outcomes` schema.
  G4 exposes versioned stream columns and atomic attempt/summary admission:
  G3 must supply `_insert_request_stream_outcome_locked` and attach classifier
  facts before sealing. HTTP stream completion is not fabricated while that
  classifier is absent; unsupported/incomplete observation is explicit.
- Persistence is best effort, not crash-safe completeness. Process death or
  sustained sink/admission failures can lose uncommitted rows; diagnostics
  expose the uncertainty.
- Live-provider validation, the complete V02/V04/V06/V07/V08/V09 release packet,
  deployment and production enablement remain outside this lane. No separate
  ChatGPT Pro advisor session was used; local review and verification own this
  receipt. No CI changes or unrelated baseline repairs were attempted.

Only named implementation/test/documentation files were staged. Git escalation
was limited to this worktree's metadata for the requested local commits.
`git commit -m 'feat(obs-wave1-g4): record immutable per-dispatch usage'`
exited **0**, producing `93bd826`. The final receipt is committed separately
with prefix `docs(obs-wave1-g4):`.
`.lane/` remains untracked. No push, service restart, shared-checkout or
production edit, dependency change, reset, stash or discard occurred.
