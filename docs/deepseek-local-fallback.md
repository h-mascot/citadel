# DeepSeek local fallback

`citadel/deepseek` uses the Daystrom DeepSeek lane first and Enterprise
`dflash2-qwen38/Qwen3.8-27B-4bit` second. Its active failover policy has
`local_only: true`. Both endpoints require the operator's explicit
`local_inference: true` attestation and literal loopback HTTP addresses.
Loopback alone is not evidence that an upstream runs locally. Redirects and
ambient HTTP proxies are disabled for this path; catalog addresses must
match the configured endpoints. No unlisted route can be selected.

The fallback's Citadel idle reaper is disabled. Deployment must prewarm and test the exact
model before declaring it ready. Cold/unhealthy fallback models are skipped
with an explicit local failure; request handling never starts or interrupts
a long-running lifecycle controller. Measured cold startup exceeds the
120-second HTTP routing budget and belongs to the residency lifecycle.
The fallback must implement oMLX's `/v1/models/status` contract: the exact
model's `loaded` flag must be true and `is_loading` must not be true. A
listing in `/v1/models` alone cannot establish residency. This bounded
status probe also disables proxies and redirects.
This does not pin oMLX weights against memory pressure or an operator unload;
the request-time status check remains required.

Chat streaming is buffered upstream, then emitted as complete OpenAI SSE
chunks after one final routing decision. Content, reasoning fields, tool
calls, finish reasons, and usage are retained. This adds time to first output
and requires client timeouts above the request deadline. No partial output
is replayed. Ambiguous timeouts remain terminal and skip fallback rather than
risk duplicating an accepted request. The text fallback is skipped
for multimodal or stateful requests; `/v1/responses` remains unsupported by
the active HTTP executor.
The candidate accepts only the proven text/tool request fields: model,
messages, tools, tool_choice, token limits, temperature, top_p, streaming,
reasoning_effort, and enable_thinking/reasoning_effort chat-template options.
Tool choice is limited to automatic or disabled tools; required/named tool
choices skip fallback because the installed handler does not enforce them.
Strict function schemas and custom tool types also skip fallback; ordinary
function tools use best-effort generation.
Other request fields skip the fallback, including stop sequences, seed,
log probabilities, logit bias, multiple choices, and structured output. The
installed DFlash engine does not enforce every field accepted by oMLX's
request schema. Local-only policies require
active protected execution; observe/legacy combinations are rejected.

Successful responses and SSE chunks include `citadel.fallback_used`,
`final_model`, `cloud_fallback_used: false`, `trace_id`, and a fallback
notice. Failed local requests include `error.code: local_models_unavailable`,
a readable explanation that no cloud fallback was used, the trace ID, and
bounded routing evidence. Clients must suppress their own cloud retry lists
for this alias; server policy cannot control requests a client makes later.
