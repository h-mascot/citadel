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

No unresolved B02/V01 implementation question remains. B03–B11 and their
production/release evidence are outside this assignment. No production
approval, push, restart, shared-checkout edit, dependency upgrade, reset,
stash, or discarded work occurred. Existing untracked `.lane/` launcher
artifacts were preserved; the launcher uses
`--output-last-message .lane/last-message-resume2.md` for the final status.

## G3 — terminal stream taxonomy (2026-10-27)

This section records the G3 lane; the earlier G2 history above is preserved.

- Worktree: `/Users/enterprise/Code/citadel-worktrees/obs-wave1-g3`.
- Branch: `feat/obs-wave1-stream-taxonomy`; base: merge `17a614d`.
- Implementation: `a0cb9b138a39135d050eb0e77b8f6b1a10c08dff`.
- Host readback: `mac.lan`. The user explicitly authorized the default engine.
- Read the authoritative SPEC sections 10.4, 10.5, 10.7, 10.8, edge cases,
  V02/V09 and relevant V04/V06 requirements before implementation.
- Retrieved hardening recipe:
  `/Users/enterprise/.hermes/skills/citadel-hardening-recipe/SKILL.md`, version
  1.2.1. The user's worktree-only, local-commit, no-restart scope controls this
  assignment; no deployment, fleet sweep, configuration rewrite, or CI repair
  was performed.

### Implemented and covered

- Pure bounded incremental SSE/JSON selected-field observer. Versioned Chat,
  Responses, Messages, Google, and accepted Codex-event contracts; unknown
  protocols explicitly degrade. No raw body/event retention or per-chunk rows.
  UTF-8, CRLF, comments, multiline data, large discarded content, partial tails,
  duplicate/conflicting evidence, state limits, and malformed UTF-8 are tested
  under equivalent chunk partitions.
- Independent upstream/provider/downstream facts. Completion followed by a
  reader error retains provider evidence; proven disconnect, unrelated
  cancellation, reader failure, and sender failure have distinct causality.
  Final body execution and flush precede delivery success. Buffered raw chat
  captures the inherited final flush, including swallowed TimeoutError. Native
  relays already flush each body chunk; generated streams flush their final
  frame. Later empty flushes do not rewrite completed body delivery.
- Observation follows the existing body writes. Parsed Codex events are reused.
  Initial buffered `IncompleteRead.partial` evidence survives the transport
  error without another read. Existing buffering, bytes, body order, status,
  cancellation, and dispatch behavior are preserved. Observer construction,
  feed/event, finish, writer initialization, and admission failures fail open.
- Additive `request_stream_outcomes` schema, instance-keyed immutable summaries,
  enum/reason constraints, targeted conflict handling, and parameterized reads.
  Fixed asynchronous SQLite writer: 4,096 retained envelopes including retry
  ownership, 32 MiB payload accounting, batches of at most 128, retry ownership
  at most 30 seconds, backoff at most 1 second, drain at most 10 seconds.
  Dropped/failed/pending accounting uses sanitized diagnostics outside SQLite.
- Real loopback lifecycle tests cover gated bodies, context lifetime/cleanup,
  actual client RST, exact sender failure seams, and flag-off/on body parity.
  Provider matrix and explicit source-versus-simulated evidence are documented
  in `docs/obs-wave1-stream-protocols.md`.

### Verification and review

- Initial restricted-sandbox combined tests: exit 1 because 127.0.0.1 bind was
  denied; authorized loopback reruns used escalated test execution.
- Iterative focused failures exposed fixture synchronization and internal Codex
  alias setup issues, both fixed. A final focused result is recorded below.
- First broad run started before files were frozen: exit 1, 846 passed,
  2 failed, 2 skipped, 6 deselected, 287 subtests passed in 340.21s. Failures:
  Codex incremental stream timed out; source inspection read an incoherent
  function slice while server.py changed. Targeted frozen recheck of those
  tests: exit 0, 3 passed in 3.11s. The final frozen broad result is below.
- `python -m py_compile lmo/*.py`: exit 0.
- `git diff --check`: exit 0.
- Independent correctness review found and verified fixes for malformed-UTF-8
  chunk dependence and inherited-final-flush TimeoutError. Final review returned
  no findings. Writer review also cleared batch references before returning
  retained-memory capacity, on success and retry expiry.
- `codex-review` skill helper: initial sandbox exit 1 (local app-server client
  initialization denied), escalated runs exit 0. Final command:
  `/Users/enterprise/.codex/skills/codex-review/scripts/codex-review --mode local --output .lane/codex-review-final.txt`.
  Its own focused execution passed all 79 tests. Two advisory findings were
  consciously rejected after source/contract review: precommit reader failures
  must not create request summaries (SPEC 10.7 limits summaries to committed
  2xx downstream streams); a later empty inherited flush cannot invalidate
  body bytes already accepted by the native/generated relay's final send.
  The latter adjudication was independently confirmed. G4 owns attempt rows
  for nonforwarded accepted upstream attempts.
- Local staging/implementation commit: exit 0; explicit paths excluded `.lane/`.

### Integration boundaries and deferred release proof

G4 owns `attempt_usage_ledger`, per-dispatch usage/attribution, and insertion of
the serving attempt with its summary. G3 exposes a transactional
`insert_stream_outcome(summary, attempt_insert=...)` hook; the standalone G3
writer does not claim that the absent G4 ledger is atomically persisted. An
initial upstream failure before downstream commitment is finalized once and
logged, but correctly has no request-summary row. No invented attempt ledger,
usage extraction, or billing completeness claim is made here.

The provider fixtures verify configured protocol routing and deterministic
local behavior, not authenticated live-provider contracts. Full V05/G4 usage
coverage, V07 performance measurements, V08 prior-executable rollback proof,
crash durability, production enablement, and deployment remain outside this
lane. Pending records can be lost on abrupt process exit or sustained storage
failure, as specified. No GPT-6 Pro advisor evidence is claimed for this run.

No shared-checkout or production edits, pushes, service restarts, dependency
changes, resets, stashes, or discarded work occurred. `.lane/` stays untracked.

### Final frozen G3 regression receipt

Implementation `a0cb9b138a39135d050eb0e77b8f6b1a10c08dff`, exact requested
regression command (only the six user-specified baseline exclusions):

```sh
python -m pytest -q \
  --deselect=tests/test_benign_disconnect_logging.py::BenignDisconnectLoggingCase::test_genuine_handler_exception_still_reaches_default_handler \
  --deselect=tests/test_codex_smoke.py::CodexCompatibilitySmokeTests::test_real_openai_compatible_chat_request_through_codex_adapter \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_duplicate_stale_id_terminates_child \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_environment_is_explicit_minimal_and_caller_allowlisted \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_long_host_path_is_normalized_to_bounded_absolute_entries \
  --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_notification_is_demultiplexed_before_matching_response
```

Exit **0**: **852 passed, 2 skipped, 6 deselected, 287 subtests passed in
353.82s**. The 773-pass stated baseline gains 79 G3 tests with zero new
failures. Full output: `.lane/regression-final.log` (intentionally untracked).

`python -m pytest tests/test_obs_wave1_v02*.py tests/test_obs_wave1_v09*.py -q`
at the same implementation: exit **0**, **79 passed in 30.36s**. Full output:
`.lane/focused-final.log`. Final `python -m py_compile lmo/*.py` and
`git diff --check`: both exit **0**. The final receipt is committed separately
with prefix `docs(obs-wave1-g3):`; implementation files remain unchanged.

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

## G5 integration — non-stream delivery attribution (2026-10-27)

The G4 review left a P2 open: successful Codex non-stream attempts sealed
`served` before the JSON body reached the client, and ordinary buffered JSON
responses had no delivery hook at all. The merged tree resolves it at the
actual write boundary:

- `_json_response(..., served=True)` marks the latest unsealed attempt served
  only after `wfile.write`/`flush` succeed. Failed writes set
  `_client_disconnected` and record `not_forwarded`; they never claim served.
- Inference success-JSON sites pass `served=True`: Codex non-stream, native
  Google `generateContent`/interactions/Veo, and the OpenAI-compatible JSON
  branches. Admin, auth and error responses keep the default and mark nothing.
- `_write_buffered_upstream` marks served for delivered 2xx JSON as well as
  SSE; stream-outcome columns stay NULL for non-stream rows, preserving the
  G4 decision that stream taxonomy is inapplicable to ordinary JSON.
- `CodexProviderAdapter` no longer seals a successful non-stream attempt before
  the request owner records delivery; failure paths still seal immediately as
  `not_forwarded`.
- `finish_pending` only backfills stream outcomes for `response_mode='stream'`,
  so non-stream rows never inherit `client_closed`/`incomplete`.
- New `mark_delivery_failed()` keeps failed delivery conservative.

Commit `8157a84`. Verification on that commit:

- focused delivery/Codex/provider matrix: **34 passed in 13.75s**
- full obs-wave1 focused set: **197 passed in 68.35s**
- broad regression (six baseline exclusions): **936 passed, 2 skipped,
  6 deselected, 287 subtests passed in 248.32s** — baseline 933 plus 3 new
  cases, zero new failures
- `python -m py_compile lmo/*.py`, `git diff --check`: exit **0**

The V05 provider matrix now asserts `downstream_applicability='served'` and a
NULL stream outcome for all nine configured lanes (azure responses, anthropic,
zai, xai, openrouter, groq, google native, mlx, vllm); the Codex retry test
asserts attempt 1 `not_forwarded` and attempt 2 `served`.

## G5 — P2 seam repair + manager verification (2026-10-29)

- Fix lane (codex, 2026-10-28) landed four review-P2 fixes: d8879ca HTTP terminal
  evidence into owning attempt; a087904 Codex native terminal evidence for
  summaries; 4f5de73 serving ordinal from actual ledger attempt; 7836c64
  (amended d0f0857) atomic summary+attempt via insert_attempt_usage hook.
- Focused obs-wave1 suite: 201 passed in 185.43s, exit 0 (.lane/p2fix-focused.log).
- Manager-run broad command (six documented deselections only):
  941 passed, 1 skipped, 6 deselected, 287 subtests passed in 647.76s, exit 0
  (.lane/p2fix-broad-manager.log). Includes the previously flaky
  test_mtplx_qwen38_route launcher test (passes standalone in 176.92s; slow,
  not broken — .lane/p2fix-mtplx-single.log).
- Remaining G5 items dispatched to verification lane: V06 parity receipt,
  V07 TTFB benchmark (added_p50_ms < 1.0 all scenarios), V08 migration
  receipts (.lane/g5-v0678-brief.md, codex PID 81037).
