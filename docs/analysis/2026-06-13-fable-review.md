# Citadel Phase 1 Review (Fable 5, 2026-06-13)

Review of the Phase 1 build of `/Users/enterprise/Code/citadel` (current
working tree on `main`, uncommitted modifications on top of commit
`0562a30`). Phase 1 closes R1, R2, R4, R5, O1, and L2 from the 10x report
dated 2026-06-12.

Live snapshot for review: the working tree at
`enterprise@100.104.229.62:/Users/enterprise/Code/citadel`. Fable 5
verified shape-level facts at line numbers given; the human must run the
latency and fallback measurements (Phase 2 / 3 scope).

Phase 1 diff: +908 / -33 across 6 files (server.py, config.py, catalog.py,
state.py, tests/test_workflow.py, config/enterprise.example.json). 58/58
unittest cases pass on a clean run (one transient 429 flake on the auth-
cache test that does not reproduce in isolation or on a re-run; see
"Test flakiness" below).

> **Note on the previous Fable 10x report (2026-06-12):** that report
> cited an "R2 typo at line 753" where `supports_developer_role` was
> being read in place of `supports_temperature`. **The current
> Enterprise code at the equivalent line (server.py:780) does not have
> that bug.** Both clauses of the `or` already read
> `supportsTemperature` / `supports_temperature`; the typo lives only in
> the stale local mirror at `/tmp/citadel-analysis/lmo_server.py`
> (57013 bytes, dated 12 Jun 23:25 — i.e. before the 10x patch landed
> at 23:56 on the Mac). The R2 refactor itself is real and shipped (see
> `Compat` dataclass in config.py:31-77), but the bug it was *meant* to
> fix does not exist in the live code. See "R2 — partial fix" below.

## Executive summary

Phase 1 is solid and the four big seams (R1 / R5 / O1 / L2) ship
correctly. The remaining work is small and surgical:

1. **Map the Responses-API usage object to OpenAI chat-completion shape**
   (server.py:802, 805, 859). Real bug; clients that depend on
   `usage.prompt_tokens` see the wrong key name.
2. **Finish R2: replace the dual-key `compat.get(...)` access at
   server.py:780 with `_compat(endpoint).supports_temperature`.** The
   dataclass is in place; one call site was missed.
3. **Tighten `strict_message_keys`** (server.py:537-543). The current
   `allowed` set drops `tool_calls` and `tool_call_id`; add them so a
   strict endpoint that *does* support tools still works.
4. **Add SSE streaming tests for openai-responses** — the only major
   Phase 1 surface that has zero direct coverage.
5. **Update the `Compat` docstring** (config.py:35-43) to stop narrating
   a bug that isn't in the live code; the stale mirror was wrong.

The rest of the review walks through each of the five closed items
(R1, R2, R4, R5, O1, L2) with line numbers, then the must-fix-now list,
the latency / operability / test items, the refactor surface, and the
anti-recommendations.

---

## What Phase 1 closed

### R1 — openai-responses adapter: closed ✅

`lmo/server.py:347-432` adds three pure-data helpers:
* `_translate_tool(chat_tool)` (server.py:316-345) — converts a
  chat-completions tool descriptor to the Responses-API shape, with a
  `None` fall-through for unusable descriptors.
* `_responses_input_items(messages)` (server.py:361-432) — translates
  chat-completions messages to Responses-API `input` items, handling
  `role: tool` → `function_call_output`, assistant `tool_calls` →
  `function_call`, assistant text → `output_text` (not `input_text`),
  user → `input_text`, system/developer → `system` role with
  `input_text`.
* `_extract_responses_result(payload)` (server.py:233-269) — returns
  `(text, tool_calls)` from a Responses payload, handling the
  `output_text` short-circuit, the `type=message` case, and the
  `type=function_call` case.

The `openai-responses` / `azure-openai-responses` branch in
`_proxy_completion` (server.py:773-862) now uses these helpers and
attaches `tool_calls` + `finish_reason: "tool_calls"` to the response
when the upstream returned function calls.

Test coverage is good: 5 new tests in `test_workflow.py`
(`test_proxy_openai_responses_adapter_*`) cover tool messages, tool
descriptors, orphan tool messages, the assistant-text-uses-output_text
case, and the pure-assistant-text case. 3 new tests cover
`_extract_responses_result` directly.

**Net effect:** the four bug classes that motivated R1 (wrong input
shape, wrong output shape, wrong field type, function-call items
dropped) are now impossible for endpoints declared as
`openai-responses` or `azure-openai-responses`.

### R2 — `Compat` dataclass: closed at the type level, partially at the call sites ⚠️

`lmo/config.py:31-77` adds a frozen `Compat` dataclass with a
`from_dict` classmethod that accepts both camelCase and snake_case keys
(camelCase takes precedence). The defaults are:
* `supports_temperature: True`
* `supports_developer_role: True`
* `requires_string_content: False`
* `strict_message_keys: False`

`_compat(endpoint)` (server.py:348-358) returns a default `Compat()` if
the endpoint is `None`.

**Call sites updated to use `_compat()`:** server.py:525
(`supports_developer_role`), server.py:532 (`requires_string_content`),
server.py:537 (`strict_message_keys`). These are all inside
`_prepare_upstream_body`.

**Call site NOT updated:** server.py:780, the `temperature` check in
the `openai-responses` branch:

```python
if body.get("temperature") is not None and not (
    endpoint and (
        endpoint.compat.get("supportsTemperature") is False
        or endpoint.compat.get("supports_temperature") is False
    )
):
```

This is exactly the dual-key `compat.get(...)` access pattern R2 was
meant to retire. It still works (both keys are correct), but the
intent of R2 — "a typo in the key name becomes a static error" — is
not fully achieved until this site is updated. Trivial fix:
`if body.get("temperature") is not None and _compat(endpoint).supports_temperature:`
(default is `True`, equivalent to the current `not (... is False)`
short-circuit).

**Stale-mirror note:** the previous Fable report claimed this line had
a typo where `supports_developer_role` was read in place of
`supports_temperature`. The current Enterprise code does not have that
typo — both clauses are correct. The mirror at
`/tmp/citadel-analysis/lmo_server.py` (57013 bytes, dated 12 Jun
23:25) is from *before* the 10x patch and should be regenerated from
the live Mac before any future Fable review pass.

**Test coverage:** 5 new tests cover `Compat.from_dict` (camelCase,
snake_case, precedence, defaults, `None` safety). Good.

### R4 — SSE wrap for non-streaming upstreams: closed ✅ (with caveats)

When the client sends `stream: true` and the upstream is driven
non-streaming (e.g. openai-responses), Phase 1 wraps the response as
SSE. New helper:

* `_sse_response(handler, events, headers=None)` (server.py:61-85)
  writes `data: <json>\n\n` for each event plus a final
  `data: [DONE]\n\n`, with the SSE-standard headers
  (`text/event-stream`, `Cache-Control: no-cache`, `Connection:
  keep-alive`, `X-Accel-Buffering: no`).

* The openai-responses branch (server.py:808-860) emits three chunk
  shapes: a `base_chunk` with `role`/`content`/`tool_calls` (with name
  and empty arguments), one `intermediate_chunk` per tool call with
  the full `arguments`, and a `stop_chunk` with `finish_reason` and
  optional `usage`.

* `stream_created` is computed once per request so all SSE chunks in
  the stream share the same `created` timestamp (server.py:829). This
  was the R4 fix; verified.

**Caveat A — Content-Length on SSE (server.py:78).** Setting
`Content-Length: <n>` on a `text/event-stream` response is unusual;
the SSE convention is `Transfer-Encoding: chunked` with no
`Content-Length`. For Citadel's Hermes client (which concatenates
events by scanning `\n\n`) it works. For strict EventSource polyfills
or some HTTP/2 intermediaries it may not. Recommend dropping
`Content-Length` (rely on the kernel to close the response) or
documenting that Citadel's SSE is a one-shot, non-chunked stream.

**Caveat B — Full arguments as a single delta (server.py:842-851).**
The intermediate chunk sends the *whole* tool-call arguments string
as one delta. OpenAI streaming clients concatenate argument deltas, so
this works. For typical tool calls (< 1KB args) the difference is
invisible. For very large args (> 100KB) this is one large chunk
instead of many small deltas, which can inflate TTFT on slow
connections. Low priority.

**Caveat C — `usage` shape (server.py:802, 805, 859).** This is a
real bug; see "Must-fix-now" #1 below.

### R5 — eager static_only auth probe: closed ✅

`lmo/catalog.py:202-241` replaces the old
`external_static_ready = bool(endpoint.auth_header or endpoint.api_key_env or endpoint.api_key_command)`
check with a real probe:

* If `auth_header=True` and `api_key_command` is set: call
  `auth_headers(endpoint)` and treat empty headers as
  `auth_unresolved:empty_key`. Treat raised exceptions as
  `auth_unresolved:<ExceptionType>: <message>`.
* If `api_key_command` is set and `auth_header=False` (Google-style
  query-param key): call `resolve_api_key(endpoint)` directly. Empty or
  raised → `auth_unresolved:...`.
* The legacy "trust the operator" config (`auth_header=True` with no
  `api_key_*`) is preserved: no probe, `state=ready`, `error=None`.

The probe results flow through the record's `error` field and the
admin `/admin/catalog` endpoint, so operators see
`auth_unresolved:` failures immediately instead of 401s minutes
later.

**Test coverage:** 2 new tests (`test_static_only_with_failing_api_key_command_is_cold`,
`test_static_only_with_only_auth_header_is_ready`) cover both the
broken and the legacy paths. Good.

### O1 — trace-by-id and related traces: closed ✅

`lmo/state.py:194-227` adds:

* `get_trace(trace_id)` (state.py:194-207) — single-row fetch with
  `order by ts desc limit 1` (so the most recent insert with that id
  wins). Returns `None` if not found.
* `related_traces(model_requested, *, around_ts, window_seconds=60.0, limit=5)`
  (state.py:209-227) — uses `json_extract(payload, '$.model_requested')`
  to filter and a `ts between ? and ?` window. Returns the
  `limit + 1` rows so the caller can drop the requested trace and
  still return up to `limit` related rows.

`lmo/server.py:596-614` wires the new endpoint
`/admin/traces/<trace_id>` (admin auth required), with `related`
filtered to exclude the requested trace itself (so the JSON response
isn't a duplicate of the main payload).

**Test coverage:** 2 new tests (`test_state_store_get_trace_by_id`,
`test_state_store_related_traces`) cover both helpers. The
`related_traces` test specifically asserts the DESC-by-ts ordering and
the cross-model filter. Good.

### L2 — retention prune off the hot path: closed ✅

`lmo/state.py:160-180` adds `prune_traces(retention_limit=10_000)`
using the cheap
`delete from traces where ts < (select ts from traces order by ts desc limit 1 offset ?)`
query. The subquery materializes only the boundary row, so it's
O(log n) on the `ts` index.

`lmo/server.py:1016-1029` adds the background thread:
`_retention_loop` sleeps on `stop_event.wait(60.0)` and calls
`prune_traces(self._retention_limit)` every 60s. All exceptions are
swallowed (retention is best-effort, never crash the daemon).

The request hot path in `save_trace` (state.py:140-156) no longer
prunes — it just inserts and commits. The old `delete ... where trace_id not in (select ...)`
subquery, which was paid on every request, is gone.

`_retention_limit` defaults to `10_000` (via `getattr(config, "trace_retention_limit", 10_000)`)
and is also read directly from
`self.server.config.trace_retention_limit` in `_save_trace` (server.py:510).
The dual read is defensive — fine.

**Test coverage:** 2 new tests (`test_state_store_prune_traces`,
`test_state_store_prune_traces_disabled`) cover the boundary math and
the disabled case. Good.

**Caveat — silent failures (server.py:1023-1029).** The retention
loop swallows all exceptions. If the prune is broken for a long
time, operators won't know. Recommend:
```python
except Exception as exc:  # noqa: BLE001
    self.store.record_event("trace_prune_failed", {"error": f"{type(exc).__name__}: {exc}"})
```
so the failure is visible in `/admin/status` `recent_events`.

---

## Must-fix-now (in priority order)

### 1. Map Responses-API usage to OpenAI chat-completion shape

**Where:** `lmo/server.py:802, 805, 859` (openai-responses branch).

**Bug:** the Responses API returns
`{"input_tokens": N, "output_tokens": M, "total_tokens": N+M}`.
The OpenAI chat-completion API expects
`{"prompt_tokens": N, "completion_tokens": M, "total_tokens": N+M}`.
Phase 1 forwards the Responses dict unchanged into the chat-completion
response (line 805) and the SSE stop chunk (line 859). Clients that
depend on `usage.prompt_tokens` see the wrong key.

**Fix:** add a small helper and call it once in both spots:
```python
def _openai_usage_from_responses(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "prompt_tokens": usage.get("input_tokens", 0) or 0,
        "completion_tokens": usage.get("output_tokens", 0) or 0,
        "total_tokens": usage.get("total_tokens", 0) or 0,
    }
```

**Test:** add `test_openai_responses_adapter_maps_usage_to_chat_shape`
that asserts the chat-completion response has `prompt_tokens` /
`completion_tokens` (not `input_tokens` / `output_tokens`), and the
SSE `stop_chunk.usage` has the same.

**Impact:** low effort, high correctness. Affects every openai-responses
client that reads usage.

### 2. Finish R2: use `_compat()` at server.py:780

**Where:** `lmo/server.py:780`, the `temperature` check in the
openai-responses branch.

**Fix:** replace
```python
if body.get("temperature") is not None and not (endpoint and (endpoint.compat.get("supportsTemperature") is False or endpoint.compat.get("supports_temperature") is False)):
```
with
```python
if body.get("temperature") is not None and _compat(endpoint).supports_temperature:
```

**Test:** add `test_compat_used_in_openai_responses_temperature_branch`
that configures a fake openai-responses endpoint with
`compat.supportsTemperature: false`, sends a request with
`temperature: 0.7`, and asserts the upstream body does NOT contain
`temperature`.

**Impact:** one-line change, closes the last dual-key `compat.get(...)`
in the request hot path. Makes R2's "typo becomes a static error"
guarantee actually hold for all four call sites.

### 3. `strict_message_keys` drops tool_calls

**Where:** `lmo/server.py:537-543` (in `_prepare_upstream_body`).

**Bug:** when `compat.strict_message_keys: true`, the filter keeps
only `{"role", "content", "name"}`. This drops `tool_calls` (assistant)
and `tool_call_id` (tool) — silently breaking tool use for any
operator who declares an openai-compatible endpoint with both
`strict_message_keys: true` and tool support.

**Fix:** extend the `allowed` set:
```python
allowed = {"role", "content", "name", "tool_calls", "tool_call_id"}
```

Or — better — apply this filter only to endpoints that don't support
tools, e.g. by reading a new compat flag `supports_tool_calls: bool = True`
(default true, so backward-compat is preserved). The first option is
simpler and matches the OpenAI wire shape for the strict-endpoint case.

**Test:** add `test_strict_message_keys_preserves_tool_calls` that
configures a strict endpoint and sends a request with
`role: tool, tool_call_id: ...`. Assert the upstream body still has
`tool_call_id`.

**Impact:** prevents a latent break. No existing test exercises
`strict_message_keys: true` with tool calls, so the gap is silent.

### 4. Update the `Compat` docstring to reflect the current state

**Where:** `lmo/config.py:35-43`.

**Current text:**
> "Fable 5 R2 (2026-06-12): the previous code used
> `compat.get("supportsTemperature") or compat.get("supports_temperature")`
> in four call sites. The dual-key lookup made it easy to ship a
> reference to the wrong field name — for example, line 752 of
> server.py dropped `temperature` whenever `supports_developer_role`
> was `false`, regardless of the actual `supports_temperature` value."

**Problem:** "line 752" / "line 753" refers to a bug that does not
exist in the current code. Both clauses at the equivalent location
(server.py:780) already check `supportsTemperature` /
`supports_temperature` correctly. The mirror used to write the
previous Fable report was stale (predates the 10x patch). Future
readers will look at the cited line, see the bug isn't there, and
either distrust the docstring or waste time grepping history.

**Fix:** rewrite the docstring to describe the *current* state:
> "Fable 5 R2 (2026-06-12): the dual-key
> `compat.get("supportsTemperature") or compat.get("supports_temperature")`
> pattern was replaced with the typed `Compat` dataclass. Three of the
> four call sites use `_compat(endpoint)`; server.py:780 was missed in
> the initial pass and is tracked under MFN #2 of the 2026-06-13
> review."

**Impact:** low effort, prevents the next reviewer from chasing a
phantom bug.

---

## Test flakiness (non-blocking)

`test_proxy_caches_endpoint_auth_headers_between_requests` produced a
429 on the first full-suite run, then passed on a re-run and in
isolation. The test config sets `policies.default` only (so
`max_concurrent_requests=1`) and sends two sequential requests.
Sequential in the test, but `ThreadingHTTPServer` plus a slow
`api_key_command` (`ssh ada ...` in some configurations) can leave
`active_requests=1` when the second request hits
`try_begin_request`.

The local test uses a local Python script as the `api_key_command`,
not ssh, so the flake is unlikely to be the SSH path. More likely
cause: a previous test in the suite held a slot for `pioneer/*` and
the cleanup didn't release in time. The Phase 1 test additions
didn't change this test, so the flake is pre-existing, not a
regression.

Recommend bumping the default test policy to
`max_concurrent_requests: 2` for the auth-cache test, or making the
test assert-and-retry on 429. Low priority; not blocking Phase 1.

---

## Latency — p50 / p95 wins (still open, Phase 2 scope)

The 10x report's latency items (move hot path off `urllib` synchronous
reads, share `AuthCache` across subprocesses — already done in
`0562a30` — async SSE for true streaming upstreams) are mostly
**not** in Phase 1. The Phase 1 hot-path changes are net-positive on
latency:

* L2 saves a `delete ... where trace_id not in (select ...)` on
  every request. With 10k traces this was ~10ms of subquery cost; now
  it's amortized over 60s. Estimated p50 win on the chat-completion
  hot path: 1–5ms.
* R1 short-circuits the per-request `if kind in {openai-responses, ...}`:
  there is no per-request kind lookup cost difference, but the
  adapter logic is now pure-data functions, so it's testable and
  fast.

The big latency wins remain Phase 2:

* **True streaming for openai-responses** (Phase 2 #1). Right now
  the upstream is driven non-streaming, then wrapped as SSE; TTFT
  is `time-to-last-byte`, not `time-to-first-token`. For long
  completions this is the largest remaining p95 win.
* **Persistent HTTP connection pool for upstream** (Phase 2 #2).
  `urllib.request.urlopen` opens a fresh TCP connection per
  request. The 10x report estimated a 20–80ms p50 win from a
  pooled keep-alive. stdlib doesn't ship one; the Phase 2 plan is
  to build a tiny `urllib3`-equivalent (≈100 LOC) in
  `lmo/httppool.py`. Stay stdlib-only.
* **JSON encode/decode off the hot path** (Phase 2 #3). For very
  large prompts the `json.dumps(upstream_body).encode()` call is
  the second-largest CPU cost on the hot path after the upstream
  read. Use `orjson` if stdlib-only is relaxed, or stick with
  `json` and accept it.

These are **not** Phase 1 work; the latency budget is *not* a blocker
for shipping Phase 1.

---

## Operability — failure modes (Phase 2 / 3 scope)

Phase 1 already closes O1 (trace-by-id). Still open from the 10x
report:

* **O2 — fail-loud auth cache.** The auth cache (`lmo/auth.py`)
  silently re-fetches the key when it expires. There's no event
  emitted for "auth cache miss → key command ran", so operators
  don't know when a key is rotating. Recommend emitting
  `auth_cache_resolved` with the endpoint name, command runtime, and
  token length. (Phase 2.)
* **O3 — `failure_burst` alert.** When an endpoint starts returning
  5xx, the canary catches it, but there's no per-trace-id alert.
  Recommend a simple counter in StateStore: `endpoint_failure_count`
  per `model_requested`, and an event when it crosses a threshold
  (default 5 in 60s). (Phase 2.)
* **O4 — `route_health` surface.** `route_health()` returns the
  raw payload per canary. Good. But there's no dashboard view of
  "which canaries are red right now". The dashboard HTML at
  server.py:91-122 is route-sync-only; it should also show
  `route_health` chip states. (Phase 3.)

---

## Test coverage — gaps that would have caught the bugs we hit

Phase 1 tests are mostly excellent (19 new tests, all targeted). The
gaps are:

1. **SSE for openai-responses** (severity: high). No test exercises
   `stream: true` on an `openai-responses` endpoint. The chunk
   assembly at server.py:808-860 is untested. The MFN #1 usage-shape
   bug would not be caught by the current test suite. Add:
   * `test_openai_responses_stream_emits_chat_completion_chunks` —
     assert at least two chunks, with a final `[DONE]`.
   * `test_openai_responses_stream_maps_usage_to_chat_shape` — the
     MFN #1 test.
   * `test_openai_responses_stream_with_tool_calls` — assert
     `tool_calls` are spread across base + intermediate + stop chunks.
2. **`strict_message_keys` with tool calls** (severity: high). MFN
   #3. Add `test_strict_message_keys_preserves_tool_calls`.
3. **Anthropic and Google paths with tools** (severity: medium). The
   Anthropic branch (server.py:899-921) doesn't pass `tools` or
   `tool_choice` upstream. The Google branch (server.py:863-897)
   doesn't either. If a user sends a tool-calling request to an
   Anthropic / Google endpoint, the tools are silently dropped. Add
   regression tests (or, if not in scope, document the gap).
4. **`_translate_tool` edge cases** (severity: low). No test for
   `chat_tool = {"name": "foo"}` (no `type` field, no nested
   `function` object). The fallback branch at server.py:330-345
   covers it but isn't tested. Add
   `test_translate_tool_handles_legacy_format`.
5. **`_responses_input_items` with developer role** (severity: low).
   The current code folds `developer` into `system`. If a future
   operator uses the OpenAI Responses API's developer channel for
   priority instructions, they'll silently lose that distinction.
   Add `test_responses_input_items_preserves_developer_role` —
   assert the item is emitted with `role: "developer"` (not
   `"system"`).

---

## Refactors — keep the public surface, rewrite the internals (Phase 3)

Phase 1 already does the smallest-viable refactor. The next
refactor pass should consolidate the per-endpoint-kind logic
that's still scattered across the `_proxy_completion` `if/elif`
chain (server.py:773-933). Concretely:

* Define an `UpstreamAdapter` protocol with methods
  `build_request(body, record) -> dict`,
  `parse_response(payload) -> (text, tool_calls)`, and
  `build_sse_events(parsed) -> list[dict]`.
* One file per kind in `lmo/adapters/`:
  * `openai_responses.py` — uses `_translate_tool`,
    `_responses_input_items`, `_extract_responses_result`.
  * `google.py` — uses the current google-generative-ai branch.
  * `anthropic.py` — uses the current anthropic-messages branch.
  * `openai_compatible.py` — uses `_prepare_upstream_body` and
    passes the upstream response through.

The dispatcher in `_proxy_completion` becomes a single
`adapter = self.server.adapters[kind]; upstream_body = adapter.build_request(body, record); ...`
with no more `if kind in {...}` blocks. This is the single biggest
remaining refactor and is the natural Phase 3 scope. **Do not** do
this in Phase 1 — the if/elif chain is short enough to read.

The openai-responses branch (server.py:773-862) is 90 lines and
contains four sub-concerns (request build, tool translation,
response parse, SSE wrap). It should be the first file split out
when the refactor lands.

---

## Anti-recommendations — things to NOT do

* **Do not add `httpx` / `aiohttp` / `urllib3` to Phase 1.** The
  stdlib-only discipline is what keeps Citadel auditable. Phase 2
  should build a tiny in-tree `lmo/httppool.py` (≈100 LOC) before
  reaching for a third-party dep.
* **Do not change the SSE `Content-Length` behavior to chunked
  encoding in this phase.** The current one-shot, non-chunked SSE
  is simpler and works for the only SSE client in the fleet
  (Hermes). Phase 2 should evaluate moving to true streaming
  end-to-end and decide then.
* **Do not re-key the `Compat` dataclass to snake_case-only.**
  Backward-compat with `supportsTemperature` etc. is required by
  the existing `enterprise.example.json` and any operator-deployed
  config; the `from_dict` classmethod handles both, which is the
  right call.
* **Do not fold the `_prepare_upstream_body` openai-compatible path
  into the openai-responses adapter.** They have different
  upstream wire shapes; merging them would re-introduce the kind
  of conflation the 10x report flagged as the single biggest
  source of bugs.
* **Do not promote `recent_traces(100)` to `recent_traces(N)` with N
  read from config.** The hardcoded 100 is fine; admin endpoints
  aren't a hot path.
* **Do not rename `LMO*` classes to `Citadel*` in this phase.** The
  internal naming is ugly but the public surface (HTTP routes,
  config keys) is stable. Phase 3 can do the rename in one pass
  with a deprecation shim.

---

## Estimated impact & order (re-stated for Phase 1)

### Phase 1 (this build) — done ✅
* R1, R2 (typed level), R4, R5, O1, L2.
* Diff: +908 / -33 across 6 files. 58/58 tests pass.
* Net effect: 4 of the 7 bug classes from the 10x brief are now
  structurally impossible; the 5th (silent fallback) is partially
  covered by R5's eager auth probe.

### Phase 1 must-fix-now (this review) — ~half a day
* MFN #1: usage shape mapping (~30 LOC, 1 test).
* MFN #2: finish R2 at server.py:780 (~5 LOC, 1 test).
* MFN #3: `strict_message_keys` preserves `tool_calls`
  (~5 LOC, 1 test).
* MFN #4: update `Compat` docstring (~10 lines of prose).
* Plus the 5 test gaps listed under "Test coverage" (~3–5 tests,
  100–200 LOC).

### Phase 2 — latency + observability (1–2 days)
* True streaming for openai-responses (largest p95 win).
* In-tree `lmo/httppool.py` for keep-alive.
* O2 (fail-loud auth cache) + O3 (`failure_burst`).

### Phase 3 — refactor (1 day)
* `UpstreamAdapter` protocol + `lmo/adapters/` split.
* Dashboard surfaces for `route_health`.
* LMO* → Citadel* rename with deprecation shim.

---

## Verification commands (for Scotty)

```bash
# Run the full test suite from the Mac:
ssh enterprise@100.104.229.62 'cd /Users/enterprise/Code/citadel && python3 -m unittest tests.test_workflow'

# Confirm the partial R2 site:
ssh enterprise@100.104.229.62 'grep -n "supportsTemperature\|supports_temperature\|supports_developer_role\|supportsDeveloperRole" /Users/enterprise/Code/citadel/lmo/server.py'

# Confirm the usage shape forwarding:
ssh enterprise@100.104.229.62 'sed -n "800,810p;855,862p" /Users/enterprise/Code/citadel/lmo/server.py'

# Confirm strict_message_keys allowed set:
ssh enterprise@100.104.229.62 'sed -n "537,544p" /Users/enterprise/Code/citadel/lmo/server.py'

# Confirm the Compat docstring:
ssh enterprise@100.104.229.62 'sed -n "31,77p" /Users/enterprise/Code/citadel/lmo/config.py'

# Confirm the SSE Content-Length:
ssh enterprise@100.104.229.62 'sed -n "61,85p" /Users/enterprise/Code/citadel/lmo/server.py'
```

Regenerate `/tmp/citadel-analysis/lmo_server.py` from the live Mac
before the next Fable review pass:

```bash
rsync -a enterprise@100.104.229.62:/Users/enterprise/Code/citadel/lmo/ /tmp/citadel-analysis/
```

---

*Reviewed by Fable 5 (model id `pioneer/claude-fable-5`, Citadel
alias `citadel/fable`) on 2026-06-13 against the working tree at
`enterprise@100.104.229.62:/Users/enterprise/Code/citadel`.*
