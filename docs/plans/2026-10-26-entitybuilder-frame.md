# EntityBuilder Codex transport repairs — 2026-10-26

Status: local repairs implemented. **Live acceptance and EntityBuilder recovery remain unverified.** The earlier completed acceptance checkboxes overstated the evidence: the old canary's advertised KiB values were byte counts, and the reviewed EntityBuilder SSH attempt failed to resolve `ada-gateway`.

The repair series starts at `d7b3183` and preserves the 4 MiB default from `1960f1c`, the eight-second `METADATA_SLICE_SECONDS`, healthy-first metadata ordering, restricted pre-output quota failover, and owned process-group cleanup. This work does not promote, deploy, restart services, edit runtime configuration, or push.

## Local implementation

- [x] Consume unowned/global notifications; keep only active thread/turn events; retire ownership on terminal completion, iterator close, failure, and process close. Retain limits of 256 pending events and 8 MiB of serialized notification bytes. A real-pipe test completes 600 sequential turns with metadata refresh and obsolete events on reused transports without accumulation.
- [x] Pass the validated runtime `upstream_timeout_seconds` through `CodexProfileResources` into `CodexSubprocessTransport.turn_timeout`. A configured 3,900-second budget now reaches Codex; the supported range is 1–86,400 seconds. Standalone provider configuration without a runtime timeout retains the 300-second default. Startup RPCs and generation share one absolute deadline; `start_turn(timeout_seconds=...)` can shorten it. Cleanup permits a bounded kill/reap grace (at most one second, including 100 ms when the operation deadline has already expired).
- [x] Honor primary and secondary quota windows and explicit `ordinaryUsageAllowed=false`. Recovery uses the latest reset among blocking windows, or remains unknown if a blocking reset is missing. Denial without an exhausted window uses all known windows conservatively. Expiry requires fresh metadata, not automatic eligibility. Missing optional fields retain compatibility. Explicit authentication errors remove accounts from eligibility without expanding automatic replay.
- [x] Bound refresh followers to the per-profile slice as well as the overall 30-second admission deadline. Use deadline-aware nonblocking writes for requests, notifications, and server-request denials. Blocked-pipe regressions verify bounded return and child reaping.
- [x] Fail closed on failed, interrupted, unknown, or malformed official terminal records and unrecognized error information. Preserve legacy status-less injected events for compatibility. Release adapter and account capacity on failure and cancellation.
- [x] Prevent a second HTTP response after headers are committed. An accepted ambiguous failure is non-retryable; a failed stream ends without successful `[DONE]`. Traces distinguish generation completion, completed socket writes, and disconnects. Socket writes do not claim application delivery acknowledgement.
- [x] Accept an exact-limit JSON frame followed later by LF or CRLF. Test below/at/above both 1 MiB and 4 MiB, fragmented delimiters, multiple frames, UTF-8, and escaping. Reject inputs whose conservatively serialized echo plus envelope reserve cannot fit the frame contract before `turn/start`.
- [x] Replace raw frame-prefix/exception-text logging with bounded diagnostics: trace ID, account hash, method, structured code, phase, acceptance/output flags, measured frame bytes, queue count and bytes. Buffered responses expose `X-Citadel-Codex-Frame-Bytes`; traces retain the maximum measured incoming JSON frame, excluding its delimiter.
- [x] Repair the canary as `scripts/frame-canary.py`. `token_hex(blob_bytes // 2)` is checked against measured UTF-8 size. Live success requires an exact `FRAME_CANARY_OK`, `finish_reason=stop`, a UUID trace ID, and measured frame bytes strictly between 1,048,576 and 4,194,304. Quoted blobs, missing measurements, and missing trace IDs fail. `--dry-run` never claims live acceptance.

The original `/Users/enterprise/Code/citadel-frame-tools/frame-canary.py` is outside the authorized worktree and was read but not modified. Use the committed replacement; updating the external copy is a later explicitly scoped action if still needed.

## Git containment

The original worktree's `.git` points into `/Users/enterprise/Services/Citadel`. To avoid modifying that forbidden tree, all new commits are on `fix/entitybuilder-transport-20261026` in independent metadata at `.transport-repair-git` inside this worktree. Inspect it with:

```sh
git --git-dir=.transport-repair-git log --oneline d7b3183..fix/entitybuilder-transport-20261026
git --git-dir=.transport-repair-git status --short --branch
```

A bundle of the repair branch is saved under `output/transport-repair/` for later promotion. The original Git pointer and its service-owned metadata remain unchanged.

## Verification receipts

Tests use `PYTHONDONTWRITEBYTECODE=1`. The receipt runner redirects only the test app-server stderr log from `~/.citadel/logs` into the worktree; it does not modify runtime configuration or credentials. Socket tests are attempted without bypassing sandbox restrictions.

- Original review subset on `d7b3183`: **120 tests passed** (`output/transport-repair/baseline-focused.txt`).
- Final focused account/pool/runtime/provider/transport/repair subset: **166 passed** (`final-focused.json` / `.txt`).
- All Codex unittest modules: **241 run, 14 errors, no assertion failures** (`final-codex.json` / `.txt`). These are localhost bind denials followed by the pre-existing `LMOHTTPServer.stop_event` cleanup error.
- Full unittest suite on `cdfb04b`: **705 run, 206 errors, no assertion failures, one optional OpenAI SDK test skipped** (`final-full.json` / `.txt`). The unchanged parent `d7b3183` ran **677 tests with 207 errors** (`parent-full.json` / `.txt`). Every current error matches a parent test identity and exception: 186 direct sandbox `PermissionError` cases plus 20 existing server cleanup errors following denied binds. The one additional parent error is the SDK integration case skipped in the final run; it is not a claimed repair. `parent-comparison.json` records the exact comparison and verifies all parent source blobs against Git. No new failing identity was introduced. This is **not** a passing full-suite receipt.
- Real-pipe fake app-server receipt: **2,097,436 incoming frame bytes**, a 2,097,152-byte blob, exact answer, successful terminal event, and correlated synthetic trace (`local-pipe-canary.json`). This is local protocol evidence, not a live model or EntityBuilder result.
- Canary dry runs measure 1,638,400 / 2,097,152 / 4,194,304 blob bytes for 1600 / 2048 / 4096 KiB. The 4096 KiB request correctly fails the echo-plus-envelope fit check; the smaller two fit. Receipts are `canary-*-dry-run.json`.

Reproduce the focused subset with the saved receipt runner:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 output/transport-repair/run_tests.py \
  --receipt output/transport-repair/final-focused.json --revision cdfb04b \
  --modules test_codex_accounts test_codex_pool_adapter test_codex_pool_failover \
  test_codex_runtime test_codex_provider test_codex_account_recovery \
  test_codex_transport test_codex_transport_repairs
```

The broader checks use the same runner with `--pattern 'test_codex*.py'`, then its default unittest discovery. The unchanged parent is an archive of `d7b3183` under `output/transport-repair/parent`; its full receipt uses the identical runner and environment.

## Still outstanding — requires separate authorization/access

- [ ] Import/promote the repair branch from its local metadata or bundle into the deployment source. Run socket-dependent tests where localhost binding is permitted. Do not treat the sandbox full-suite result as a clean full-suite pass.
- [ ] Build/deploy the reviewed immutable release and verify its exact SHA/source and loaded runtime. Any required Citadel restart must follow operational authorization and active-request checks. No runtime configuration edits are part of this repair.
- [ ] Run the corrected canary against the deployed endpoint with explicit `--url`; require its exact answer, successful terminal event, measured >1 MiB and <4 MiB app-server frame, and matching server trace. A large HTTP body alone is insufficient.
- [ ] Observe live reused transports beyond 512 turns, including metadata refresh, blocked quota windows, healthy alternatives, safe pre-output failover, client disconnects, and long reasoning beyond the former 300-second boundary.
- [ ] Restore authorized access to EntityBuilder. Inspect its service/profile/logs and correlate a real task/session with its last completed useful operation, final output, and delivery acknowledgement. Process health, activity, HTTP 200, and refreshed timestamps are insufficient. No EntityBuilder restart or remote verification occurred here.
