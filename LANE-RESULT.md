# obs-wave1 G2 lane result

Worktree: `/Users/enterprise/Code/citadel-worktrees/obs-wave1-g2`.
Branch: `feat/obs-wave1-corr-id`; baseline: `c76ba07`.

## Completed

B01 findings committed verbatim as `5242d67` with message
`docs(obs-wave1): B01 correlation boundary source findings`.
No implementation changes have been made. B02 and V01 remain incomplete.

## Decided values and actual serving order

- `TRACE_ID_MAX_BYTES = 128` is the chosen inbound policy, not an existing
  incoming-header contract. Existing replacement generator is `str(uuid.uuid4())`.
- Actual order: CLI → `create_server` → `LMOHTTPServer(ThreadingHTTPServer)` →
  `LMOHandler(BaseHTTPRequestHandler)` parsing/method dispatch → route auth →
  route/body validation and inference → direct header/body writes.
- Request logging starts in standard-library `send_response`; there is no ASGI
  middleware/error-renderer order or exported ASGI app in this baseline.
- Normative B02 requires an outer exported-ASGI wrapper, and V01 requires async
  cancellation cleanup. A synthetic app would not verify this serving target.
  User clarification requested: approve adaptation to ThreadingHTTPServer or
  supply the intended ASGI baseline. No architecture migration was attempted.

## Commands and results

- `git add docs/plans/2026-10-26-obs-wave1-b01-findings.md && git commit -m "docs(obs-wave1): B01 correlation boundary source findings"`
  — initial sandbox exit 128 (Git worktree metadata is outside the writable root);
  authorized escalated retry exit 0, commit `5242d67`. Only this worktree's Git
  metadata was updated; no shared checkout files were accessed or changed.
- `python -m pytest tests/test_obs_wave1_v01_boundary.py -q`
  — exit 4: file does not exist; no tests ran. V01 is not claimed green.
- `python -m pytest -q --deselect=tests/test_benign_disconnect_logging.py::BenignDisconnectLoggingCase::test_genuine_handler_exception_still_reaches_default_handler`
  — sandbox run exit 1: 199 failed, 561 passed, 2 skipped, 1 deselected,
  246 subtests passed in 76.46s. Inspected failures show loopback socket bind
  `PermissionError: [Errno 1] Operation not permitted`; some are masked by the
  baseline `stop_event` constructor-cleanup defect.
- Same broad command rerun with permission for local loopback fixtures;
  stdout/stderr redirected to `/private/tmp/obs-wave1-g2-pytest.log`.
  Exit 1: 5 failed, 739 passed, 2 skipped, 1 deselected, 287 subtests
  passed in 357.86s. Remaining failures on unchanged implementation:
  - `tests/test_codex_smoke.py::CodexCompatibilitySmokeTests::test_real_openai_compatible_chat_request_through_codex_adapter`
    (`TimeoutError: timed out`).
  - `tests/test_codex_transport.py::CodexTransportSecurityTests::test_duplicate_stale_id_terminates_child`
  - `tests/test_codex_transport.py::CodexTransportSecurityTests::test_environment_is_explicit_minimal_and_caller_allowlisted`
  - `tests/test_codex_transport.py::CodexTransportSecurityTests::test_long_host_path_is_normalized_to_bounded_absolute_entries`
  - `tests/test_codex_transport.py::CodexTransportSecurityTests::test_notification_is_demultiplexed_before_matching_response`
    (all four: `ProtocolError`, app-server response timed out).
  These are observed baseline/environment failures with no B02 changes; their
  underlying causes have not been established. The broader suite is not green.

## Pre-existing failure

User-provided clean-baseline evidence: at clean `c76ba07`,
`tests/test_benign_disconnect_logging.py::BenignDisconnectLoggingCase::test_genuine_handler_exception_still_reaches_default_handler`
fails with `AttributeError: 'LMOHTTPServer' object has no attribute 'stop_event'`
at `lmo/server.py:3874` during server construction. This test was deselected
from broad runs and the defect was not changed.

## Files changed

- `docs/plans/2026-10-26-obs-wave1-b01-findings.md` (existing complete findings,
  added verbatim to Git).
- `LANE-RESULT.md` (this continuation/result record).

Existing untracked `.lane/` preserved. No pushes, service restarts, production
changes, dependency changes, or discard/reset operations performed.

## Unresolved

The serving-contract decision above blocks honest completion of B02/V01.
The required coding route must also be verified before code is delegated:
this session's native model catalog does not expose the requested exact
`gpt-5.6-luna` route. No model substitution was made.


## Run 3 — B02/V01 at the real HTTP boundary (2026-10-27)

This section supersedes the earlier serving-boundary blocker. Authority is the
2026-10-27 goal-manager receipt
`/Users/enterprise/.hermes/workspace/goals/citadel-obs-wave1/receipts/2026-10-27-g2-serving-boundary-adaptation.md`.
B02 and V01 are implemented at `LMOHandler`, without ASGI migration.
Implementation commit: `c36e9e7` (`feat(obs-wave1): harden correlation identity at HTTP boundary`).
Host readback: `mac.lan`; branch `feat/obs-wave1-corr-id`; work stayed in this
worktree. Default engine was explicitly authorized for this run. One scoped
implementation worker and one independent reviewer were used.

### Files and decided behavior

- `lmo/config.py`: strict JSON boolean `observability_wave1_enabled`, default
  false. No runtime-reload or production enablement claim.
- `lmo/server.py`: raw-header capture before parser whitespace normalization;
  exactly-one occurrence, visible ASCII excluding comma/whitespace/control,
  `TRACE_ID_MAX_BYTES = 128`; missing/rejected values use `str(uuid.uuid4())`.
  One conventional delimiter SP is syntax; additional leading or trailing
  whitespace is rejected. No caller value is truncated, split, or sanitized
  into an accepted value. Replacement diagnostics log bounded reasons only.
- Identity context contains the public ID and a separate server-generated
  request-instance UUID before authentication/application logging. It remains
  valid through streaming and resets in `finally`. Application trace contexts
  and all failover attempts reuse the selected identity.
- Handler response emission suppresses every case-insensitive application
  trace header and appends one canonical header before headers/body flush.
  Standard-library error responses use the same boundary. Other headers and
  bodies retain existing behavior. Public upstream attempt-header semantics
  remain unchanged.
- `lmo/state.py`: active-request admission prefers the internal request-instance
  ID; matching cleanup and failover leases use that key. Concurrent requests
  sharing a public ID retain distinct active records and finalizers.
- `tests/test_obs_wave1_v01_boundary.py`: 34 real-loopback cases cover raw
  validation, auth/log ordering, early errors, saturation, proxy errors,
  nonstream/stream responses, conflicting response headers, concurrent active
  records, header-before-body ordering, stream-disconnect context cleanup,
  strict/default flag parsing, and disabled raw-wire parity across five paths.

No stream observer, ledger schema, or ledger admission was added in B02.
Legacy completed traces remain keyed by public `trace_id`, as explicitly
recorded/deferred by B01; this is not a claim that legacy trace history supports
reused public IDs without overwrite. Later ledger work must use instance IDs.

### Commands and exit codes

- `python -m pytest tests/test_obs_wave1_v01_boundary.py -q`:
  initial sandbox exit 1 (29 loopback-bind failures, 1 passed).
  Escalated iterations: exit 1 (29 passed, 1 test synchronization failure);
  exit 1 (31 passed, 2 fixture failures); exit 0 (33 passed);
  final frozen snapshot exit 0 (**34 passed in 30.73s**).
  Fixture corrections wait explicitly for handler finalizers, use the actual
  Responses streaming relay for the before-body proof, and compare paired
  wire requests before model metadata can change between comparisons.
- Broad command, with only the six user-recorded baseline failures deselected:

```sh
python -m pytest -q --deselect=tests/test_benign_disconnect_logging.py::BenignDisconnectLoggingCase::test_genuine_handler_exception_still_reaches_default_handler --deselect=tests/test_codex_smoke.py::CodexCompatibilitySmokeTests::test_real_openai_compatible_chat_request_through_codex_adapter --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_duplicate_stale_id_terminates_child --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_environment_is_explicit_minimal_and_caller_allowlisted --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_long_host_path_is_normalized_to_bounded_absolute_entries --deselect=tests/test_codex_transport.py::CodexTransportSecurityTests::test_notification_is_demultiplexed_before_matching_response > /private/tmp/obs-wave1-g2-pytest3.log 2>&1
```

  First broad run collected an earlier 30-case V01 snapshot before test
  synchronization was fixed: exit 1, **768 passed, 1 failed, 2 skipped,
  6 deselected, 287 subtests passed in 207.00s**. Its sole failure was the
  concurrent V01 assertion racing the handler finalizer, fixed with an Event.
  Existing baseline tests had no new failures.
  The exact same command on frozen `c36e9e7`, with stdout/stderr redirected to
  `/private/tmp/obs-wave1-g2-pytest3-final.log`, has its final result below.
- `python -m py_compile lmo/*.py` — exit 0.
- `git diff --check` — exit 0.
- `/Users/enterprise/.codex/skills/codex-review/scripts/codex-review --mode local --output /private/tmp/obs-wave1-g2-review3.log`
  — sandbox exit 1 (app-server initialization denied); escalated retry exit 0.
  No accepted actionable findings. One advisory about legacy trace overwrite
  was verified and rejected as deferred storage redesign under B01, not hidden
  as a clean legacy-history guarantee. Reviewer also inspected the final tiny
  attempt-header correction and strengthened tests. The helper's extra broad
  `pytest -q -x` encountered the already-recorded stop_event baseline failure;
  it is not the exclusion-adjusted regression receipt.
- `git add lmo/config.py lmo/server.py lmo/state.py tests/test_obs_wave1_v01_boundary.py && git commit -m 'feat(obs-wave1): harden correlation identity at HTTP boundary'`
  — sandbox exit 128 (worktree index outside writable root); escalated retry
  exit 0, commit `c36e9e7`. Only this worktree's Git metadata was updated.

### Final broad result and remaining scope

Frozen implementation `c36e9e7`: broad command exit **0**, **773 passed,
2 skipped, 6 deselected, 287 subtests passed in 203.65s (0:03:23)**.
This is the 739-passed baseline plus 34 V01 cases, with no new failures.
The final broad log is `/private/tmp/obs-wave1-g2-pytest3-final.log`.

`git add LANE-RESULT.md && git commit -m 'docs(obs-wave1): record Run 3 boundary verification'`
— escalated local result-record commit, exit 0. Git escalation is required
only because this worktree's metadata is outside the writable root.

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
