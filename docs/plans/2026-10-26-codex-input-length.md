# Codex input-length repair — 2026-10-26

Status: local repair verified and reviewed. Parent is
`6cc7815f47e4d789275ae9aaf5ed3f5723878ffa`. Local commit/export identity is
recorded in the external `final-receipt.json`; this task does not deploy.

## Scope and verified starting evidence

The user verified deployment of `6cc7815`, successful live SSE, and a UTF-8
canary with 600,097 characters, a measured 1,200,446-byte incoming frame,
exact `FRAME_CANARY_OK`, successful terminal completion, and matching trace
`d3fae3d9-4801-4371-8d1d-8fe4896ffe13`. This supersedes the earlier plan's
outstanding deployment/frame-canary status; it is supplied evidence, not a
new deployment or live test performed in this task.

The 1,179,648-byte ASCII blob failed before turn acceptance. A pinned 0.159.2
CLI probe returned RPC `-32602`, exactly `Input exceeds the maximum length of
1048576 characters.` Fresh EntityBuilder `turn/start -32602` failures at
23:19 UTC and GLM fallback are supplied observations. Its exact request is
uncaptured; attributing those failures to this limit remains inference.

No delegation, runtime configuration/auth changes, service restart, deploy,
push, external messages, production mutation, or legacy Hermes state access.
All receipts and isolated probe runtime files live outside the checkout in
`/Users/enterprise/Code/citadel-frame-tools/input-limit-20261026` (temporary
runtime files may use `/private/tmp`). Preserve complete content, instruction
order, roles, tool history, the 4 MiB frame guard, and prior transport/pool fixes.

## Work and resume checkpoints

- [x] Read repository README/test guidance, active transport plan, input,
  provider, transport, pool, HTTP error mapping, and relevant tests. No
  applicable AGENTS.md was found. GitNexus tools are unavailable; trace source
  directly. Apply Ponytail's existing-contract/smallest-correct-diff rule.
- [x] Run bounded isolated pinned-CLI protocol probes around the character
  boundary: single versus multiple text items, aggregate size, Unicode, and
  separator behavior if splitting is viable. Save only compact counts,
  outcomes, exact allowlisted rejection, and hashes; no blobs/auth/raw history.
- [x] Implement the smallest semantics-preserving compatible repair, or a
  typed non-retryable input rejection if the CLI limit cannot be bypassed
  correctly. Correct the frame canary's character/UTF-8/serialization units.
- [x] Add boundary/Unicode/structured-history/error-mapping regressions and
  prove existing frame/containment/pool contracts remain intact.
- [x] Run targeted and Codex tests; compare any failures with an unchanged
  archive of parent `6cc7815` under the same environment. Review diff.
- [x] Prepare verified local work for commit with resumable evidence. The
  external final receipt records the completed commit and bundle verification.

The checkout's `.git` is explicitly read-only in this session. Independent Git
metadata is at `local-git` under the receipt root, on branch
`fix/codex-input-length-20261026`, with this checkout as its worktree. The original
`.git` remains at the parent. No service-owned Git metadata is used or modified.

## Evidence and limitations

### Protocol evidence

`protocol-probes.json` records 12 bounded probes of pinned CLI 0.159.2. The
probe uses a temporary isolated CODEX_HOME with a read-only link to existing
Personal auth, an empty working directory, ephemeral threads, and disabled
native tools. Temporary state/stderr are removed; existing auth/config are
not edited. All children were reaped. Accepted turns were immediately
interrupted; no successful terminal completion is claimed.

| Input | Unicode scalar count | UTF-8 bytes | `turn/start` |
| --- | ---: | ---: | --- |
| ASCII, one item | 1,048,575 / 1,048,576 | same | accepted |
| ASCII, one item | 1,048,577 | same | exact length rejection |
| ASCII, two items | 1,048,575 / 1,048,576 | same | accepted |
| ASCII, two items | 1,048,577 | same | exact length rejection |
| ASCII, one or two items | 1,179,648 | same | exact length rejection |
| Two-byte Unicode scalars | 600,000 | 1,200,000 | accepted |
| ASCII plus one astral scalar | 1,048,576 | 1,048,579 | accepted |
| ASCII plus one astral scalar | 1,048,577 | 1,048,580 | exact length rejection |
| ASCII plus decomposed accented letter | 1,048,577 | 1,048,578 | exact length rejection |

The astral boundary has 1,048,577 UTF-16 code units but is accepted. Thus the
cap is aggregate Unicode scalar count, neither per item nor UTF-8/UTF-16 size.
At-limit split echoes retained both items exactly, with no separator added to
the echoed text. This does not establish downstream model content assembly;
no repair depends on splitting.

`repair-protocol.json` verifies the repaired adapter against the real pinned
CLI: a 1,179,648-byte ASCII blob becomes 1,179,654 characters with its role
prefix and raises `InputTextTooLong`, RPC `-32602`, HTTP classification 413,
`retryable=false`, `accepted=false`, with the adapter lock released. The new
canary has 589,824 blob characters / 1,179,648 blob bytes / 589,960 turn input
characters. It passed the existing serialized guard, was accepted, and echoed
exactly in a measured 1,180,129-byte incoming frame before interruption.

### Repair decision

Splitting cannot bypass the aggregate limit. Moving instructions/history to
other protocol fields or multiple turns has not been shown to preserve the
existing contract, so this repair returns the authorized typed input error.
Only the exact known `turn/start` code/message pair is classified. Other
invalid-params messages and post-acceptance failures retain their handling.
The HTTP response is `413 codex_input_too_long`, with no retry delay; adapter
dispatch reports non-retryable `invalid_request`. Account failover and health
are unchanged. No new local character ceiling is imposed on other compatible
CLI versions. `messages_input`, role/instruction order, tool containment,
complete transcripts, the 4 MiB serialized guard, and transport/pool repairs
remain unchanged.

The canary defaults to 1,152 KiB of two-byte UTF-8 scalars. It reports separate
blob/message/turn characters, UTF-8 bytes, escaped serialized-input bytes,
conservative echo estimate, and measured incoming frame bytes. ASCII is an
explicit negative control. Dry runs check both budgets and report no measured
frame or live acceptance.

### Tests and review

- `targeted.json`: 144 unittest tests passed.
- `targeted-pytest.json`: 164 tests passed, including pytest-only image tests
  and the generic upstream-error tests.
- `parent-codex.json`: parent unittest baseline, 241 run / 14 errors.
- `parent-pytest-codex.json`: unchanged parent, 246 passed / 13 failed.
- `repair-pytest-codex.json`: repair, 258 passed / 13 failed.
- `parent-comparison.json`: identical failing test IDs, phases, exception
  types, and message hashes; no new failures, 12 added passing tests.
- `parent-socket-failure.json` and `repair-socket-failure.json`: matching
  sampled chain of sandbox `PermissionError` (errno 1) followed by existing
  `LMOHTTPServer.stop_event` cleanup `AttributeError`. The broader subset is
  **not** claimed to pass; socket-dependent coverage remains unavailable here.
- Diff reviewed for unintended serialization, transport, pool, containment,
  logging, and runtime changes. `git diff --check` passes.

### Resume / reproduce

All paths below are outside the checkout. `README.md` in the receipt directory
indexes the evidence, commands, and final commit/export identity. Run from
this checkout with `PYTHONDONTWRITEBYTECODE=1`; the runners redirect only test
app-server stderr to the receipt directory and suppress raw fixture output.

```sh
R=/Users/enterprise/Code/citadel-frame-tools/input-limit-20261026
PYTHONDONTWRITEBYTECODE=1 python3 "$R/run_pytest.py" --root "$PWD" --label repair-pytest-codex
PYTHONDONTWRITEBYTECODE=1 python3 "$R/run_pytest.py" --root "$R/parent" --label parent-pytest-codex
git --git-dir="$R/local-git" status --short --branch
git --git-dir="$R/local-git" log -1 --oneline
```

The local error repair does not make oversized turns acceptable to CLI 0.159.2.
A changed CLI constraint or a separately proven semantic protocol migration
would be needed for that. No deployed acceptance, model completion, or
EntityBuilder recovery/delivery is established by these probes. EntityBuilder
correlation remains inference because its exact request is not captured.
