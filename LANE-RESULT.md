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
