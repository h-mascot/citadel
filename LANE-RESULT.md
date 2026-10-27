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
