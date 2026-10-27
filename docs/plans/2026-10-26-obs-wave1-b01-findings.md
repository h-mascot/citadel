# B01 — correlation boundary source resolution

Inspected 2026-10-26 on host `mac.lan`, exclusively in this worktree,
branch `feat/obs-wave1-corr-id`, HEAD
`c76ba07cbf1ec1fa30bfe3bbe77dbdf44d6ba238`. Existing untracked `.lane/`
belongs to the lane launcher and is preserved. No production inspection,
service restart, push, or shared-checkout access occurred.

Authority: supplied SPEC sections 8 R01–R04, 10.2–10.3, 12.1 V01,
Q01/Q02; hardening recipe and its Geordi/Codex boundary reference read.
Recipe deployment/restart/remote-sweep instructions are outside this lane's
explicit authorization. Existing CTRL runners are present at
`scripts/ctrl-gate-runner.sh` and `scripts/ctrl-full-runner.sh`.

## Q01 — existing identity and bound

- `lmo/server.py:1477–1489`: `_trace_context` generates
  `str(uuid.uuid4())`; it does not read an incoming correlation ID.
- `lmo/server.py:1861`: body-read failures independently generate the same
  UUID4 string representation. This is the established replacement generator.
- `lmo/failover_observability.py:22`: `MAX_TRACE_ID = 128`.
  `_bounded_text` at lines 92–99 slices Python characters, substitutes control
  and non-ASCII characters, and accepts spaces. `__post_init__` at line 241
  applies it to failover trace identity; line 468 uses it in structured
  observability and line 484 also emits the bounded value in a response header.
  It is therefore more than log formatting, but is **not incoming-header
  validation**, a byte bound, or the SPEC validation policy.
- `lmo/failover_router.py:1150,1168` separately truncates diagnostic trace text
  to 128 characters. No historical accept/preserve incoming-ID contract was
  found in `lmo/`.
- Existing response writes include `_write_classified_error`
  (`lmo/server.py:1131,1156`), failover `setdefault` (2424), direct streaming
  `send_header` (3355), and numerous per-route dictionaries. There is no
  centralized normalization. Canary readback is at line 3927.
- `lmo/state.py:143–179` uses `insert or replace into traces`, keyed by
  `trace_id`; reused IDs overwrite legacy trace records. Later gates must use
  request-instance identity independently; this lane must not redesign storage.

Compatibility decision: establish the literal **`TRACE_ID_MAX_BYTES = 128`**
for the new enabled-mode validator. This is a new inbound policy chosen to
match the existing failover output capacity, not a claim of a historical
header acceptance limit. ASCII validation makes bytes and characters agree;
UUID4 strings (36 ASCII bytes) fit. Valid opaque ASCII values must be retained
exactly. Disabled behavior remains the old server-generated identities.
The source constant is not added before the architectural blocker below is
resolved.

## Q02 — actual serving order and blocking discrepancy

There is **no exported ASGI application, ASGI middleware chain, FastAPI,
Starlette, or uvicorn integration** in this HEAD. Searches of `lmo/`, `tests/`,
and `pyproject.toml` found none. The sole declared project dependency is PyYAML
(`pyproject.toml:7`).

Actual order:

1. `lmo/cli.py:121–124`: `create_server(...)`, then `srv.serve_forever()`.
2. `lmo/server.py:4004–4045`: factory constructs `LMOHTTPServer`.
3. `lmo/server.py:3787–3789`: `ThreadingHTTPServer` binds `LMOHandler`, a
   `BaseHTTPRequestHandler` subclass (1364).
4. Standard-library request parsing and method dispatch invoke `do_GET`
   (1674) or `do_POST` (1809). Unsupported methods use the standard-library
   error path, not an ASGI 405 renderer.
5. Route authentication runs in `_require_admin_auth` (1371) and
   `_require_proxy_auth` (1378); POST authentication at 1811–1814 precedes its
   body-read exception handler. `_auth_error` (135) emits JSON 401 directly.
6. Dispatch performs body validation, routing, admission and upstream work;
   `_trace_context` is called inside inference paths, after authentication.
7. POST catches `BodyReadError` at 1857; there is no framework-wide application
   500 renderer. Uncaught exceptions reach the standard-library server handler.
8. Responses call `send_response`, `send_header`, `end_headers`, and write/
   flush `wfile` (`_json_response`, 139–154); streaming also writes directly.
   `log_message` (1367–1369) delegates to the standard-library logger only
   when verbose. `send_response` initiates request logging before headers are
   finished. Authentication has no independent general logging middleware.

Thus no real request emits `http.response.start`, and no async request task
exists on which to verify ASGI cancellation cleanup. Adding a synthetic ASGI
wrapper/test app would not verify the actual serving target. Migrating the
server would exceed correlation hardening and threaten required disabled-mode
parity. B02 is blocked pending explicit adaptation of the normative ASGI/V01
contract to this HTTP server, or provision of the intended ASGI baseline.

## Configuration seam

`lmo/config.py:1010–1014` reads JSON into `LMOConfig` (290).
The established strict flag example is `http_failover_active_enabled` (324,
1038–1041,1080). Bind `observability_wave1_enabled` as a top-level JSON boolean,
default false, parsed with `_codex_bool`, with a defaulted dataclass field.
CLI startup passes loaded config into the server; do not claim runtime reload.
No flag is installed while B02's serving contract remains unresolved.
