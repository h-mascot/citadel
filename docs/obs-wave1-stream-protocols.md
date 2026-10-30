# Wave 1 stream protocol contracts

This inventory is source evidence from `config/enterprise.example.json` and
`lmo/server.py`, with simulated fixtures in
`tests/test_obs_wave1_v09_provider_routes.py`. It is not live provider wire
verification. Fixture usage fields establish representative wire locations;
G4 usage extraction, accounting completeness, and provider billing semantics
remain outside this G3 implementation.

| Configured provider/lane | Route and execution shape | Terminal adapter/evidence |
| --- | --- | --- |
| Azure `azure-openai-responses` | `/v1/responses` → `/responses`, native SSE | Responses v1: `response.completed`, `response.failed`, `response.incomplete` |
| Anthropic `anthropic` (also `minimax` kind) | `/v1/messages` → `/v1/messages`, native SSE | Messages v1: `message_stop` completes; error event fails |
| Anthropic translated chat | `/v1/chat/completions` → nonstream `/v1/messages` JSON → generated chat SSE | Successful nonstream reader completion; generated terminal bytes do not prove upstream streamed completion |
| Google `google-generative-ai` | chat → native nonstream `models/{model}:generateContent` → generated chat SSE | Successful nonstream reader completion |
| Z.AI, xAI, OpenRouter, Groq | chat → OpenAI-compatible `/chat/completions` SSE | Chat v1: `[DONE]` completes; error evidence fails; finish reason alone is insufficient |
| Local MLX (`omlx`, `vmlx`, and other `openai` endpoints) | chat → OpenAI-compatible `/chat/completions` SSE | Chat v1, same contract; fixtures simulate local servers |
| Local vLLM (`daystrom-dspark`) | `openai` endpoint kind → OpenAI-compatible chat SSE | Chat v1; no separate vLLM protocol is assumed |
| Codex OAuth pool | authorized injected adapter → accepted event iterator → generated chat SSE | Codex generated-chat v1: accepted iterator lifecycle; synthetic downstream `[DONE]` is not upstream evidence |

`grok-cli` uses `openai-responses`, and `minimax` uses `anthropic-messages`,
sharing the corresponding protocol contracts. Google interactions and video
prediction execute nonstream upstream calls and use the existing generated
response path when applicable. TTS and Ollama are not native SSE protocols;
coverage claims must follow their actual route behavior rather than their names.

The default OpenAI-compatible branch historically reads the upstream response
with `r.read()` before sending it. G3 observes that existing read without adding
buffering or changing dispatch behavior. Native Responses and Messages relays
retain their incremental reads. Translation branches already buffer native JSON;
G3 does not reinterpret generated SSE as native upstream terminal evidence.

## Framing and resolution

The byte observer scans incremental UTF-8/SSE framing, bounded JSON nesting and
selected terminal scalar fields. It discards content text and retains no raw
whole event or body. Retained state is capped at 64 KiB. Malformed tails,
unsupported protocols, and exceeded bounds degrade observation; they do not
change forwarded bytes. EOF alone does not complete native SSE protocols that
require terminal evidence. Provider evidence remains recorded if a later read
fails. A downstream completion is recorded only after successful final flush.
Repeated equivalent evidence is idempotent; conflicting terminal evidence marks
the result incomplete with `conflicting_terminal_events`. Taxonomy and partition fixtures are in V02; lifecycle,
writer, and route parity fixtures are in V09.

## Usage fields and attribution boundaries

OpenAI chat fixtures use `usage.prompt_tokens` and `usage.completion_tokens`;
Responses uses `response.usage.input_tokens` and `output_tokens`. Anthropic JSON
uses `usage.input_tokens`/`output_tokens`, with native SSE output usage on
`message_delta`. Google uses `usageMetadata.promptTokenCount` and
`candidatesTokenCount`. These are provider-reported totals, not increments to
sum on repeated frames. Namespaced cache fields cannot be converted using a
universal formula. Missing usage remains unknown rather than zero. OpenRouter
usage and cache accounting remain provider-specific; no billing arithmetic is
implemented here. The G3 parser deliberately does not extract usage.

HTTP dispatch through `_open_upstream` delegates credential selection/failover
to the existing HTTP failover layer. The serving attempt ordinal is propagated
to the request summary; one summary is not a complete attempt ledger. Codex
routes require explicit authorization group metadata and a trusted principal
before the adapter is called. Account selection and hidden adapter retries stay
owned by the existing runtime; the fixture accepted iterator verifies the stream
boundary, not real OAuth selection or SDK retry accounting. G4 must verify those
actual dispatch boundaries before claiming per-attempt usage completeness.
