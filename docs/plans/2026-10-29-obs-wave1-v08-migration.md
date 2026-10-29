# Observability Wave 1 V08 migration and rollback receipt

Status: PASS

Run: 2026-10-29T00:19:04Z

Worktree: `/Users/enterprise/Code/citadel-worktrees/obs-wave1-g5`

Current verification tree: `62be93aa98657a913779e4329eee3c63ce4b00b2`

Previous executable: `17a614dcf72d615e62f66676484aea0821e11d67`

## Method

The current implementation exposes the additive migration through the
`lmo.state.StateStore` schema bootstrap rather than a separate migration
command. The receipt script seeded a file database by running the exact
previous `lmo.state.StateStore` from a `git archive` of `17a614d` extracted
under `/tmp`. It inserted one legacy trace, event, and route-health row, then
opened that database with the current `StateStore` twice.

The old checkout was `/tmp/citadel-v08-old-g8w7nrkz/checkout`. The database,
disabled-mode config, archive, and all migration evidence were inside the
worktree at `.lane/v08-migration-z9h_glmk/`.

Full commands and captured stdout/stderr are in
`.lane/v08-migration.log`.

## Acceptance results

| Check | Result | Evidence |
|---|---|---|
| Additive migration on actual pre-wave1 schema | PASS | Current bootstrap created only `attempt_usage_ledger` and `request_stream_outcomes`; the seven legacy tables and their rows were identical before/after. |
| Idempotence | PASS | A second current `StateStore` bootstrap produced an identical logical schema/data snapshot. |
| Existing traces and other tables | PASS | The seeded `traces`, `events`, and `route_health` rows remained unchanged. |
| Previous executable operation | PASS | The archived old CLI returned `ok: true` for `status` and `who`; `who` read the seeded trace (`recent_count: 1`, `trace_id: legacy-trace-001`). |
| Disabled current mode | PASS | Current CLI `status` returned `ok: true` with `observability_wave1_enabled: false`; additive rows were unchanged. |
| Rollback compatibility | PASS | The old executable remained operational against the additive schema. A marker row in `request_stream_outcomes` and every legacy schema/row remained unchanged; no table deletion or rewrite occurred. |

Rollback here means returning to the previous executable while retaining the
additive schema. No down migration, table drop, or data rewrite was performed.

## Reproduction

```text
python3 scripts/verify_obs_wave1_migration.py
```

The script is deterministic in schema, seed data, assertions, and executable
SHAs. Timestamps and host memory values in CLI output are expected runtime
receipt fields.
