# V07 streamed TTFB benchmark

Verdict: **INCONCLUSIVE**

- Measured revision: `46e0891ea3a327261ab14dfe468c796a57b8ddf7`
- Branch: `integration/obs-wave1-g5`
- Started: `2026-10-29T07:35:14.888375+00:00`
- Finished: `2026-10-29T07:46:22.949775+00:00`
- Network: `loopback only; no external network calls`
- Storage: file-backed SQLite per mode/block; logging settings `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`

## Method

TTFB is measured from the return of `HTTPConnection.endheaders(body)` to the first nonempty bytes returned by `HTTPResponse.read`; response headers do not count. The upstream and client are real loopback HTTP endpoints. Small and large scenarios use identical SSE bytes and different upstream write chunk sizes.

Warmup: `100` per mode/scenario/block. Measured: `1000` per mode/scenario, split across `5` off/on alternations (`10` mode blocks; five per mode in the required run).

Spec-scale complete: `True`. Below-spec runs are always reported as `INCONCLUSIVE`.
Fixture body: `32914` bytes, SHA-256 `152ce17643f5c00128063c28ebedd6c0c82857cf2d3bc2defeeef483dfd088d4`. Actual upstream write-size counts: `{'small': {'64': 3076804, '18': 5986}, 'large': {'8192': 24728, '146': 6182}}`.

## SQLite and logging settings

The raw JSON records settings before and after every block. A representative block is shown here:

- Logging: `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`
- SQLite before block: `{'state_store': {'journal_mode': 'wal', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 5000, 'wal_autocheckpoint': 1000}, 'stream_outcome_writer_connection': {'journal_mode': 'wal', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 50, 'wal_autocheckpoint': 1000}}`
- SQLite after block: `{'state_store': {'journal_mode': 'wal', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 5000, 'wal_autocheckpoint': 1000}, 'stream_outcome_writer_connection': {'journal_mode': 'wal', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 50, 'wal_autocheckpoint': 1000}}`

## Fleet discovery

`/Users/enterprise/Code/citadel-worktrees/obs-wave1-g5/config/enterprise.example.json` discovered maximum configured concurrency `10`. No additional scenario: required c16 exceeds the discovered fleet maximum.

## Scenario results

| Scenario | Disabled p50/p95/p99 ms | Enabled p50/p95/p99 ms | Added p50 ms | Valid off/on | Block variation off/on ms | Verdict |
|---|---:|---:|---:|---:|---:|---|
| small-c1 | 10.778312/114.988262/223.746324 | 59.519021/217.574723/294.770734 | 48.740709 | 1000/1000 | 2.350749/35.597499 | inconclusive |
  Health gate: `failed`; reasons: `['enabled_writer_contended_or_failed', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c1 | 7.251208/66.153748/165.422601 | 68.846292/260.734058/380.063196 | 61.595084 | 1000/1000 | 5.083896/57.430833 | inconclusive |
  Health gate: `failed`; reasons: `['enabled_writer_contended_or_failed', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| small-c16 | 188.0185/941.279717/1898.155859 | 1079.584563/2883.476491/4237.952511 | 891.566063 | 999/988 | 273.467667/762.993688 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'enabled_writer_contended_or_failed', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c16 | 81.734771/235.677195/803.053825 | 595.661542/1880.630641/3526.625605 | 513.926771 | 1000/983 | 44.239938/471.597271 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'enabled_writer_contended_or_failed', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.

Per-scenario block p50 variation is reported as disabled/enabled range in milliseconds. A noisy or incomplete scenario is inconclusive, not a pass.

## Writer, queue, and memory

### small-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(40714240, 46153728), (49954816, 49954816), (50282496, 50331648), (50380800, 50380800), (50544640, 50561024)]`.
- enabled: drained=`True`, persistence-health=`contended_or_failed`, peak ledger queue=`2.0` records/`40984.0` charged bytes, write failures=`1`, drops=`0`, RSS before/after bytes=`[(46153728, 49954816), (49954816, 50282496), (50331648, 50380800), (50380800, 50544640), (50561024, 43384832)]`.
### large-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(43450368, 43466752), (43565056, 43565056), (43646976, 43663360), (43696128, 43696128), (44253184, 44253184)]`.
- enabled: drained=`True`, persistence-health=`contended_or_failed`, peak ledger queue=`3.0` records/`61480.0` charged bytes, write failures=`2`, drops=`0`, RSS before/after bytes=`[(43466752, 43565056), (43565056, 43646976), (43663360, 43696128), (43696128, 44253184), (44253184, 44580864)]`.
### small-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(44597248, 45449216), (49004544, 49086464), (50151424, 50167808), (50380800, 50380800), (51085312, 51085312)]`.
- enabled: drained=`True`, persistence-health=`contended_or_failed`, peak ledger queue=`140.0` records/`2872968.0` charged bytes, write failures=`110`, drops=`0`, RSS before/after bytes=`[(45449216, 49004544), (49086464, 50151424), (50167808, 50380800), (50397184, 51085312), (51085312, 51281920)]`.
### large-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(51314688, 51314688), (51544064, 51544064), (51544064, 51544064), (51625984, 51625984), (52019200, 52019200)]`.
- enabled: drained=`True`, persistence-health=`contended_or_failed`, peak ledger queue=`117.0` records/`2397880.0` charged bytes, write failures=`48`, drops=`0`, RSS before/after bytes=`[(51314688, 51544064), (51544064, 51544064), (51544064, 51609600), (51625984, 52019200), (52019200, 52363264)]`.

Process max RSS observed: `54214656` bytes. Queue charged bytes are the retained persistence-memory measurement; the writer limits are 4,096 records and 32 MiB.

## Storage stress

Representative `large-c16` enabled c16 run with a short SQLite `BEGIN IMMEDIATE` contention loop: `92/100` valid responses, p50/p95/p99 `4454.832583/7676.743339/8241.921468` ms, writer drained=`True`, persistence-health=`contended_or_failed`, writer status=`{'pending': 0, 'pending_bytes': 0, 'oldest_pending_age': 0, 'dropped': 0, 'write_failures': 26, 'committed': 200}`.
Lock acquisitions/failures: `{'lock_acquisitions': 164, 'lock_failures': 1}`. Storage stress is diagnostic and is not included in the healthy-writer acceptance verdict.

## Limitations

The benchmark uses a deterministic OpenAI-compatible chat/SSE fixture and the current complete HTTP relay path. It does not claim provider-fleet coverage or production behavior. The exact measured revision and tracked-worktree state are recorded in the raw JSON. If block variation exceeds the configured noise threshold, rerun with increased samples and treat the result as inconclusive until stable.
