# Credential pools (multi-account rotation for HTTP endpoints)

A credential pool lets one Citadel endpoint be backed by several independent
accounts — subscription logins, API keys, or a mix — and rotates between them
automatically when an account runs out of quota, gets rate limited, or its
credential is rejected. Clients call one alias (for example `citadel/grok`)
and never see the rotation.

This is the generic, config-driven replacement for per-provider glue scripts.
It works for every HTTP endpoint kind that authenticates with a header
(`openai`, `openai-responses`, `anthropic-messages`, passthrough
`/v1/responses` and `/v1/messages`). The Codex app-server pool
(`lmo/codex_accounts.py`) is unrelated: it drives a stdio protocol and keeps
its own account model.

## How rotation works

1. The request reaches the upstream dispatch for a pooled endpoint.
2. `LMOHandler._open_upstream` leases the best eligible account
   (`priority` order, or `round_robin`), resolves its bearer token, and sends
   the request.
3. If the upstream answers with an **account-scoped** failure before any
   byte reached the client, the account is cooled down and the same request
   is retried on the next eligible account, up to `max_attempts`:

   | Upstream response | Outcome | Default cooldown |
   |---|---|---|
   | `402`, or `429` whose body mentions quota/balance/insufficient | `quota_exhausted` | `quota_cooldown_seconds` (3600) |
   | plain `429` | `rate_limited` | `rate_limit_cooldown_seconds` (300), or `Retry-After` |
   | `401` / `403` | `auth_error` (cached token is invalidated) | `auth_error_cooldown_seconds` (900) |
   | anything else (`4xx` request errors, `5xx`) | not account-scoped — no rotation, account stays healthy | — |

4. When every account is cooling down the proxy returns
   `429 credential_pool_exhausted` with `retry_after_ms` set to the earliest
   recovery, without hitting the upstream.

Rotation is pre-output only: once a stream has started nothing is replayed
(the same guarantee as HTTP failover). Quota and auth failures always arrive
before output, so in practice this covers them.

Every request trace records `credential_pool`, `credential_account`,
`credential_pool_attempts`, and `credential_pool_rotations`
(e.g. `["him:quota_exhausted", "sa:rate_limited"]`). Pool health is exposed
at `GET /admin/credential-pools` and inside `/admin/status`, and via
`python -m lmo pool status`. Snapshots never contain tokens.

## Configuration

```json
"credential_pools": {
  "grok-subscriptions": {
    "selection": "priority",
    "rate_limit_cooldown_seconds": 300,
    "quota_cooldown_seconds": 3600,
    "auth_error_cooldown_seconds": 900,
    "accounts": {
      "him": {
        "priority": 100,
        "source": {
          "kind": "oauth2_refresh_token",
          "store": "/Users/enterprise/.citadel/secrets/pools/grok-subscriptions/him.json",
          "token_endpoint": "https://auth.x.ai/oauth2/token",
          "device_authorization_endpoint": "https://auth.x.ai/oauth2/device/code",
          "client_id": "b1a00492-073a-47ea-816f-4c329264a828",
          "scope": "openid profile email offline_access grok-cli:access api:access"
        }
      },
      "spare-key": {"priority": 900, "source": {"kind": "env", "env": "XAI_SPARE_KEY"}}
    }
  }
},
"endpoints": [
  {
    "name": "grok-cli",
    "kind": "openai-responses",
    "base_url": "https://cli-chat-proxy.grok.com/v1",
    "auth_header": true,
    "credential_pool": "grok-subscriptions",
    "headers": {"x-grok-model-override": "{model}", "x-xai-token-auth": "xai-grok-cli"},
    "compat": {"system_as_instructions": true},
    "static_only": true,
    "static_models": ["grok-4.6"]
  }
],
"aliases": {"citadel/grok": {"target": "grok-cli/grok-4.6"}}
```

Endpoint rules:

- `credential_pool` requires `auth_header: true` and is mutually exclusive
  with `api_key_env` / `api_key_command`. The pool supplies
  `<auth_header_name>: <auth_header_prefix><token>` per attempt.
- Static `headers` support one placeholder, `{model}`, expanded to the
  upstream route id (needed by xAI's proxy, harmless elsewhere).
- `compat.system_as_instructions` (Responses-kind endpoints only) lifts
  `system`/`developer` chat messages into top-level `instructions`, for
  upstreams that reject system items in `input`.

Pool keys (`credential_pools.<id>`): `accounts` (required), `enabled`,
`selection` (`priority` | `round_robin`), `rate_limit_cooldown_seconds`,
`quota_cooldown_seconds`, `auth_error_cooldown_seconds`, `max_attempts`
(defaults to the number of enabled accounts). Account keys: `source`
(required), `priority` (0–1000, lower wins), `enabled`.

### Credential sources

| `source.kind` | Fields | Use for |
|---|---|---|
| `env` | `env` | a token in an environment variable |
| `command` | `command`, optional `json_key` | an operator-approved command that prints the token, raw or as JSON (`{"values": {"KEY": "..."}}` is understood). Cached 5 min. |
| `oauth2_refresh_token` | `store`, `token_endpoint`, `client_id`, optional `device_authorization_endpoint`, `scope`, `refresh_skew_seconds` | subscription logins. Citadel owns the token store, refreshes the access token before expiry, and writes rotated refresh tokens back atomically (`0600`). |

Adding a pool for another provider is configuration only: point a new pool at
the provider's token endpoint (or at env/command sources for plain API keys)
and set `credential_pool` on the endpoint.

## Enrolling accounts

```sh
# Device-code login (RFC 8628) into Citadel's own token store — preferred.
python -m lmo --config config/enterprise.example.json pool login grok-subscriptions him
# → prints a URL + code; sign in with that X account in a browser.

# Or import an existing token set. --pi-label reads a pi-grok-cli accounts.json.
python -m lmo pool import grok-subscriptions him --source ~/.pi/grok-cli/accounts.json --pi-label HiM

# Verify every account resolves (refreshes expired OAuth tokens):
python -m lmo pool check grok-subscriptions
python -m lmo pool status grok-subscriptions
```

Run these on the machine that serves Citadel (the store paths in the example
config live under `/Users/enterprise/.citadel/secrets/`). Restart the service
after enrolling: resolvers cache the store in memory.

Prefer `pool login` over `pool import`: if a provider rotates refresh tokens,
a refresh token shared between Citadel and another client (pi, the official
CLI) stops working for one of them. A dedicated Citadel login avoids that.

## Limits

- The active HTTP failover executor (`_proxy_active_chat_failover`) resolves
  the pool's preferred account but does not rotate inside an attempt; pool
  rotation applies to the primary-only proxy paths.
- Google API-key-in-URL kinds (`google-*`) do not support pools yet.
- Selection is priority/round-robin, not remaining-quota aware; exhaustion is
  discovered reactively (one failed upstream call per rotation).
