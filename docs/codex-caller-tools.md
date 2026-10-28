# Codex caller-tool bridge

The Codex Chat Completions adapter supports ordinary function tools and text
content arrays, including Hermes tool-call/result history. It requires the
installed app-server dynamic-tool protocol (verified with Codex 0.153.3).

Citadel registers caller tools with `thread/start.dynamicTools`. An exact
declared `item/tool/call` request becomes an OpenAI `tool_calls` response only
after the isolated app-server process stops. Citadel never executes the tool
or sends a fabricated result to Codex. Hermes executes its own tool normally.

The next HTTP request starts a fresh ephemeral thread using the caller's full
validated JSON transcript, including roles, call IDs, arguments, and genuine
tool results. This is stateless transcript reconstruction, not native session
resume; there is no pending account lease or tool operation across HTTP calls.
One tool call is returned per completion. Prior parallel calls in caller history
must all have matching results. Accepted tool turns are not automatically retried.

Both buffered and streamed Chat Completions responses preserve tool calls.
`tool_choice: auto` and `none` are supported. Forced/required choice, strict
function schemas, legacy functions, and image/audio content fail explicitly
with non-retryable HTTP 400 `unsupported_capability`; they are not silently
converted to weaker contracts. Existing account quota selection is unchanged.

When all otherwise-eligible accounts are occupied, requests wait up to 30
seconds for capacity before any turn is started. They then return retryable
429 `accounts_busy` if still saturated. Quota exhaustion keeps its separate
429 classification and reset hint; other account unavailability remains 503.
No active generation is replayed and no depleted account is used to bypass quota.

Environment access is disabled on thread and turn creation, and native shell,
unified execution, multi-agent/code-mode, web, app and plugin tools are disabled.
Native tool events still fail closed. The production profiles' effective MCP
server lists were empty at verification; keep provider auth homes isolated and
do not add MCP servers to these profiles without extending the containment gate.

Verification: `tests/test_codex_chat_tools.py` exercises caller-tool output,
real subprocess framing (including early requests), stream shape, history,
unknown tools, native tool rejection, and unsupported-contract classification.
`PYTHONPATH=. python3 scripts/smoke-astra-tools.py config/enterprise.example.json`
runs a bounded real Astra call/result round trip, supplying only a synthetic
receipt as the caller result. It sends no external messages or tool side effects.

## Input length and frame limits

Codex CLI 0.159.2 accepts at most 1,048,576 Unicode characters across all
text items in one `turn/start`. Splitting a transcript into text items does
not increase that budget. This counts Unicode scalar values, not UTF-8 bytes
or displayed glyphs; serialized roles, JSON syntax, and tool history also
consume the text budget.

The exact pre-acceptance RPC `-32602` input-length rejection becomes HTTP 413
`codex_input_too_long`, with `retryable: false`, `accepted: false`, and no
retry delay. It does not trigger account failover or penalize account health.
Citadel preserves the full transcript and its ordering; it does not truncate,
split turns, move instructions, or fabricate tool results to bypass the cap.
The CLI remains authoritative, so other compatible versions are not subject
to a new local character ceiling.

The separate 4 MiB serialized-frame guard remains unchanged. Its error is
HTTP 413 `codex_input_too_large`. JSON escaping can exceed that budget even
when the character count is below the CLI limit.

`python3 scripts/frame-canary.py --dry-run` defaults to a 1,152 KiB UTF-8
blob with 589,824 characters. It reports blob/message/turn character counts,
UTF-8 bytes, conservative serialized input bytes, and both budget checks.
`--blob-kind ascii` selects the ASCII negative control; at 1,152 KiB it exceeds
the CLI character budget. Dry runs never claim a measured incoming frame.
Live use requires an explicitly authorized `--url` and still requires the
exact answer, successful terminal result, UUID trace, and measured incoming
frame strictly between 1 MiB and 4 MiB. Estimates and subprocess acceptance
alone are not deployed acceptance or caller delivery evidence.

## Account metadata recovery

Account metadata refresh and active turns reserve the same profile exclusively.
Expired metadata is refreshed only when that profile is idle, so a tool handoff
cannot replace the child process underneath a metadata request.

Transient unavailable, rate-limit, and capacity states become eligible for a
fresh metadata check after a five-second backoff. An unavailable profile also
gets a fresh transport handshake window at that recovery boundary. A successful
check must still confirm authentication, model entitlement, and quota before
the account can serve another turn. Disabled and authentication-error profiles
are not automatically re-enabled.

Refresh failures log only an opaque account hash and exception class. A busy
profile whose metadata expires can still return a retryable error; the next
request refreshes it once idle. This does not bypass quota or promise zero
capacity errors. Regression coverage is in `tests/test_codex_account_recovery.py`.
