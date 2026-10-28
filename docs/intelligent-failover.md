# Intelligent failover and Codex app-server

This document describes the safe configuration boundary for Citadel's
request-local failover and Codex-backed routes. The examples are intentionally
disabled or observe-only. They do not enroll an account, start a profile, or
change a running service.

The production configuration also defaults to both fail-closed switches:

```json
{
  "http_failover_active_enabled": false,
  "codex_authorization_groups": []
}
```

`http_failover_active_enabled` is a strict operator attestation for the
buffered HTTP attempt executor. `codex_authorization_groups` is the explicit
set of Codex groups granted to a caller that has already passed Citadel's
configured proxy credential check. Neither value is inferred from an alias,
the `enabled` flag, or a client-supplied identity header.

## Disabled Codex configuration

Codex app-server profiles and account pools are disabled by default. Keep them
disabled until each profile has its own already-enrolled auth home and an
explicit process allowlist. Citadel does not read that auth home or perform
interactive enrollment.

```json
{
  "providers": {
    "openai-codex": {
      "kind": "codex_app_server",
      "enabled": false,
      "profiles": {
        "luna-account-a": {
          "enabled": false,
          "containment_verified": false,
          "authorization_group": "henry-authorized",
          "auth_home": "/Users/enterprise/.codex/accounts/luna-account-a",
          "transport": {
            "kind": "stdio",
            "argv": ["/Users/enterprise/.local/bin/codex", "app-server"],
            "cwd": "/Users/enterprise/.codex/runtime/luna-account-a"
          }
        }
      },
      "account_pools": {
        "henry-codex": {
          "enabled": false,
          "authorization_group": "henry-authorized",
          "profiles": ["luna-account-a"]
        }
      }
    }
  }
}
```

The executable and working/auth paths must be absolute and outside the
Citadel source tree. Never put a token, API key, cookie, or credential in
`argv`, JSON configuration, logs, or a trace. The runtime process boundary
passes only an explicit minimal environment and requires an exact executable
and argument allowlist before spawning.

`containment_verified` is a strict per-profile operator attestation. Leave it
`false` unless the official launcher binding, auth-home isolation, and rollback
behavior for that profile have been proven. A profile may be enabled while
this remains `false`, but its adapter will reject every turn; setting it to
`true` is an explicit activation decision, not an automatic consequence of
`enabled: true`.

## Observe-only failover

Use `mode: "observe"` to record candidate eligibility and skip reasons while
continuing to dispatch only the primary. Every failover target is a canonical
`endpoint/model` target. Each endpoint declares its `failure_domain`; each
candidate entry declares the compatible API surface in its `apis` list.

```json
{
  "endpoints": [
    {
      "name": "azure-luna",
      "kind": "azure-openai-responses",
      "base_url": "https://azure.example.invalid/openai/deployments/luna",
      "failure_domain": "azure-shared",
      "api_key_env": "CITADEL_AZURE_API_KEY",
      "static_models": ["gpt-5.6-luna"]
    },
    {
      "name": "zai-glm",
      "kind": "openai",
      "base_url": "https://zai.example.invalid/v1",
      "failure_domain": "zai",
      "api_key_env": "CITADEL_ZAI_API_KEY",
      "static_models": ["glm-5.3"]
    }
  ],
  "aliases": {
    "citadel/luna": {
      "target": "azure-luna/gpt-5.6-luna",
      "fail_closed": false,
      "failover": {
        "mode": "observe",
        "max_attempts": 2,
        "overall_deadline_ms": 30000,
        "candidates": [
          {"target": "zai-glm/glm-5.3", "apis": ["chat_completions"]}
        ]
      }
    }
  }
}
```

Observe mode is useful for validating failure-domain and API compatibility
without changing traffic. Switch to `mode: "active"` only after the trace
records and candidate health are understood. Active failover remains bounded
by the configured attempt count, deadline, backoff, circuit state, and
streaming commitment guard; an accepted response or partial/tool output is
never replayed.

The production factory is fail-closed by default: `create_server` and
`LMOHTTPServer` use `HttpFailoverBoundary(active_enabled=false)` unless the
strict top-level `http_failover_active_enabled: true` attestation is present.
An alias's `mode: "active"` alone still returns a pre-admission 503. The
attested setting is deliberately equivalent to the explicit isolated test seam
`http_failover=HttpFailoverBoundary(active_enabled=true)`; it does not enroll
accounts, bypass route authorization, or change candidate compatibility rules.
Each server owns one process-local `CircuitRegistry`, shared by every
request-local router, so repeated upstream failures open bounded model or
failure-domain circuits across requests. Circuit state is in-memory and is not
an account or credential store.

### Proxy-authenticated Codex callers

When no custom resolver is injected, the server uses its production resolver.
It grants exactly the configured `codex_authorization_groups` after the
request has passed `proxy_api_key_env` authentication. With no configured
proxy credential, or with an empty group list, Codex routes remain denied. The
resolver reads an internal per-request authentication result; headers such as
`X-Citadel-Caller` are observability-only and cannot spoof a principal or add a
group. A custom resolver remains an explicit integration seam and must return
trusted `PrincipalContext` objects.

### Fleet-sync proxy authentication

Fleet propagation can put the same proxy credential into the downstream
Hermes `api_key` and OpenClaw `apiKey` fields without storing a secret in the
Citadel configuration. Configure only the environment-variable name:

```json
{
  "fleet_sync": {
    "proxy_api_key_env": "CITADEL_PROXY_API_KEY"
  }
}
```

On an applying sync, the named environment variable must contain a non-empty
token or the sync fails before writing a target. Receipts and operator output
contain hashes and status only; the token is never included there. Dry-runs do
not require the token and use a non-secret configured marker for prospective
diffs. If `proxy_api_key_env` is omitted, the legacy `citadel-local`
placeholder remains unchanged.

Enabled `openai-codex` model routes are included in the internal routeable
catalog for alias expansion, but their canonical account-pool IDs are not
exported directly. Exposed aliases such as `citadel/luna` and `citadel/sol`
can therefore propagate without starting an app-server or reading OAuth
state during fleet sync.

## Current limitations

The normal CLI can activate Codex profiles from configuration when the
provider, profile, and account pool are explicitly enabled and the profile's
`containment_verified` attestation is `true`; it does not enroll accounts or
read OAuth credentials. Codex runtime construction remains disabled by
default. The CLI's `create_server` path honors `http_failover_active_enabled`
only when it is the strict boolean `true`; otherwise active aliases remain
fail-closed. Keep that attestation false until the rollout gates below are
complete.

## Provider and billing boundaries

ChatGPT OAuth and OpenAI Platform API keys are different provider paths:

- A Codex profile uses the official Codex app-server and its separately
  enrolled auth home. Citadel sees protocol results and sanitized account
  state; it does not extract OAuth tokens or present the profile as a generic
  OpenAI API-key endpoint.
- An OpenAI Platform endpoint uses Citadel's existing endpoint auth boundary,
  such as `api_key_env` or an approved key command, and has its own Platform
  billing, quota, and rate limits. It must be configured as a separately
  identified endpoint.

Endpoint secret lifecycle ownership must remain with the configured secret
manager or operator. Citadel may reference an environment variable or
approved key command, but must not persist, copy, log, rotate, or revoke the
underlying key. Official Codex enrollment and revocation through the official
launcher are separate prerequisites; Citadel does not enroll or revoke
accounts or tokens.

An exhausted Codex account may use a separately configured provider fallback
only when that fallback is explicitly configured and compatible with the
request. If every entitled account is rate-limited, Citadel returns a bounded
429 classification (or the configured fallback result); if accounts are
unavailable, it returns the deterministic 503 classification. An account
profile cannot be selected by a client request.

## Safe rollout

### Codex smoke track

1. Keep the Codex provider, profiles, and pools disabled; validate the config
   and run the focused suites.
2. Complete official enrollment separately, then add one already-enrolled
   profile with an explicit absolute executable and exact argv allowlist. Keep
   nested/app-server tools disabled.
3. Enable that profile and pool only in an isolated test configuration. Inject
   the supervised adapter into a test Citadel server and run the
   OpenAI-compatible `/v1/chat/completions` smoke with a Codex-backed alias.
4. Disable the profile and pool after the smoke; keep the production
   activation attestation false until the blockers below are complete.

### Failover track

1. Keep failover in `mode: "observe"` and inspect `/admin/traces` for stable
   trace IDs, ordered attempts, hashed account/failure-domain fields, and skip
   reasons.
2. Use authenticated candidate canaries and controlled fault injection to
   establish API compatibility and semantic equivalence before considering
   active mode.
3. Enable `mode: "active"` only after the production blockers below are
   explicitly resolved and approved. Do not enroll accounts, mutate auth
   homes, or restart production services as part of configuration review.

## Production activation blockers

These are explicit prerequisites, not claims about the current implementation:

- Bind the caller principal to `authorization_group` with deny-by-default
  enforcement; the default resolver now binds only the authenticated Citadel
  proxy boundary, while the configured group set and proxy secret owner still
  need production approval.
- Prove official-launcher binding and isolation for each `auth_home`, including
  the test and rollback behavior; the launcher contract is still a decision
  required before P12.
- Make `admin_api_key_env` mandatory for production and add 401 coverage,
  owner-only state access, and retention rules; the exact policy and thresholds
  are decisions required before P12.
- Define a per-alias cross-provider data policy that denies by default until
  explicitly approved; the policy owner and enforcement architecture are
  decisions required before P12.
- Run direct authenticated candidate canaries, controlled fault injection, and
  semantic-equivalence checks before active failover; the candidate matrix and
  pass thresholds are decisions required before P12.
- Set measurable activation, rollback, cost, and traffic criteria; values,
  owners, and rollback mechanics are decisions required before P12 and are
  intentionally not invented here.

Aggregate focused proof for the current implementation:

```bash
python3 -m unittest discover -s tests -p 'test_failover_*.py' -v
python3 -m unittest discover -s tests -p 'test_codex_*.py' -v
test -z "$(find . -path './.git' -prune -o -name auth.json -print -quit)"
git diff --check
```
