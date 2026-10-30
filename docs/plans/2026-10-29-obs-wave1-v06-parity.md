# Citadel Observability Wave 1 — V06 parity receipt

Date: 2026-10-29  
Tree: `62be93aa98657a913779e4329eee3c63ce4b00b2`  
Focused command: `PYTHONPATH=. python -m pytest -q -s --basetemp=/tmp/citadel-v06-pytest-receipt tests/test_obs_wave1_v06_parity.py`

## Result

`12 passed in 10.29s`.

The test runs each deterministic provider fixture with `observability_wave1_enabled` false and true, then compares the existing client-facing contract. All six route cases had identical downstream body bytes, status, upstream dispatch/call decisions, and non-correlation headers:

| Case | Existing fixture path | Stream shape | Result |
| --- | --- | --- | --- |
| Hosted chat | Z.ai/OpenAI chat completion | Raw SSE relay | PASS |
| Responses | Azure OpenAI Responses | Raw SSE relay | PASS |
| Messages | Anthropic native `/v1/messages` | Raw SSE relay | PASS |
| Google | Google `generateContent` | Transformed nonstream JSON | PASS |
| Codex relay | Codex app-server adapter | Generated SSE relay | PASS |
| Nonstream JSON | Z.ai/OpenAI chat completion | Buffered JSON | PASS |

The writer-level checks compare the exact ordered transcript of response-start/header/end calls, every `wfile.write` body chunk, and every flush for Responses, Messages, Codex-generated SSE, and nonstream JSON. They also verify that cancellation preserves the partial transcript and does not inject `[DONE]`. A deterministic pooled-credential `429 → 200` fixture verifies that retry count, final status, body, headers, and upstream calls are unchanged.

## Header contract

The comparison freezes the stdlib transport `Date` header. The only application-header difference observed between modes is the specified correlation contract: disabled mode generates its legacy UUID, while enabled mode preserves the supplied `X-Citadel-Trace-Id: provider-fixture` (or `v05` in the retry fixture). No other header differs.

## Coverage and limitations

- The route matrix uses the checked-in V09 deterministic provider fixtures and exercises representative hosted chat, Responses, Messages, Google, Codex, and nonstream paths. It does not claim that every configured provider alias was independently rerun; the existing V05/V09 provider coverage remains the supporting matrix.
- This repository uses the stdlib HTTP boundary rather than an ASGI server. The writer transcript is therefore the direct equivalent of the ASGI response-start/body-message ordering and chunk check at the actual `wfile.write` boundary.
- Cancellation is exercised at the generated-stream iterator boundary. Existing V09 tests cover live socket reset behavior; this V06 receipt does not rerun those tests.
- No runtime files, dependencies, production checkout, baseline focused/broad suites, V07 benchmark, or V08 migration work were changed or run.
