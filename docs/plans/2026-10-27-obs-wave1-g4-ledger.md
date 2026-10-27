# G4 attempt ledger integration and provider coverage

Scope: `feat/obs-wave1-attempt-ledger`, based on `17a614d`. The production flag
remains unchanged. Fixtures exercise local test servers, not live providers.

## Dispatch inventory (V05)

The configured protocol shapes below are present in
`config/enterprise.example.json`; the tests instantiate those shapes with
deterministic loopback upstreams. A provider label does not select a protocol.

| Lane | Actual inference seam | Adapter | Usage fixture | Retry / attribution |
| --- | --- | --- | --- | --- |
| Azure OpenAI | `_proxy_responses` / `_open_upstream` → `_observed_open` | `openai-responses/v1` | `input_tokens`, `output_tokens`, namespaced cached details | Each credential-pool dispatch; selected account ID, otherwise explicit unknown |
| Anthropic | Native Messages and translated chat → `_open_upstream` | `anthropic-messages/v1` | Native input/output, cache-read tokens; message-start input and final delta output | Each pool dispatch; selected account or explicit unknown |
| Z.AI | Chat → `_open_upstream` | `openai/v1` | Prompt/completion counts and cache details | Each pool dispatch; selected account or explicit unknown |
| xAI | Chat or configured Responses → `_open_upstream` | Protocol-specific OpenAI adapter | Prompt/completion or input/output counts | Each pool dispatch; selected account or explicit unknown |
| OpenRouter | Chat → `_open_upstream` | `openai/v1` | Prompt/completion and provider-namespaced details | Each pool dispatch; selected account or explicit unknown |
| Groq | Chat → `_open_upstream` | `openai/v1` | Prompt/completion counts | Each pool dispatch; selected account or explicit unknown |
| Google Generative AI | `generateContent` → `_observed_open` | `google-generative-ai/v1` | `usageMetadata` prompt/candidates/cache fields | Existing single dispatch; explicit unknown account |
| Google Interactions | `/interactions` → `_observed_open` | `google-interactions/v1` | Native total-input/total-output fields | Existing single dispatch; explicit unknown account |
| Google Veo | `predictLongRunning` → `_observed_open` | `google-veo-predict/v1` | Operation receipt, unknown token counts | Existing single dispatch; explicit unknown account |
| Codex OAuth | Provider `start_turn`, after thread setup | `codex-app-server-v2` | Native cumulative token usage and original cache source | Every actual turn start, including hidden pool retries; selected profile ID |
| MLX | Chat and active local failover opener → `_observed_open` | `openai/v1` | Prompt/completion counts, including local `read1` path | Explicit `local_inference` configuration; stable local route/engine identity |
| vLLM | Chat → `_observed_open` | `openai/v1` | Prompt/completion counts | Explicit `local_inference` configuration; stable local route/engine identity |

`tests/test_obs_wave1_v05_providers.py` verifies actual HTTP dispatch paths,
adapter selection, usage and attribution. `tests/test_obs_wave1_v05_codex.py`
verifies native turn dispatch, pool rotation, cancellation and terminal-event
fixtures. `tests/test_obs_wave1_v03_ledger.py` covers usage semantics, historical
readback, immutable insertion, writer ownership and transaction rollback.
`tests/test_obs_wave1_v03_usage_sse.py` exercises incremental usage framing and
bounded selection. These fixtures do not constitute G3's terminal-classifier
or V07's latency acceptance receipt.

## Lifecycle and persistence

An ordinal is allocated immediately before inference dispatch. Selection,
credential resolution, admission rejection and Codex thread setup allocate no
attempt. Attribution is copied into the attempt. No foreign key to mutable
account inventory is used.

The request owner seals pending attempts after the handler lifecycle; serving
stream delivery is marked at the actual response boundary. Discarded attempts
remain independent. A targeted primary-key conflict preserves the first row;
different immutable content produces a consistency diagnostic.

One fixed writer owns queued and retrying envelopes. Admission is nonblocking;
count and conservative memory charges include its in-flight envelope. The
writer uses bounded retries and shutdown, logs sink failures outside SQLite,
and exposes `status()` with pending count, charged bytes, oldest age, commit,
failure and drop counts. This is best-effort persistence, not crash-safe
accounting. No token estimation, billing arithmetic or backfill is performed.

## G3 integration boundary

G3 owns the stream classifier and `request_stream_outcomes` table. HTTP streams
without attached classifier facts explicitly retain an unsupported/incomplete
observation; G4 does not claim successful upstream completion from HTTP 200.
Native Codex terminal evidence is retained independently of delivery.

G3 can attach facts to the owning attempt and pass `request_summary` to
`Attempt.finish` or `LedgerWriter.submit`. `StateStore.insert_attempt_usage`
invokes `_insert_request_stream_outcome_locked(summary)` inside the same
transaction. G3 must supply that validated callback without committing inside
it. A missing or failing callback rolls back the attempt insertion too.

## Protected readback

`StateStore.attempts_by_correlation_id(correlation_id)` performs a parameterized
read, grouped by request instance and ordered by dispatch ordinal. There is no
new public endpoint. Equivalent operator SQL:

```sql
SELECT * FROM attempt_usage_ledger
WHERE correlation_id = ?
ORDER BY request_instance_id, attempt_ordinal;
```

Legacy traces still use their existing public-ID replacement semantics. The
ledger uses the independent request-instance identity and does not inherit
legacy trace collisions.
