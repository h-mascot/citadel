# V07 streamed TTFB benchmark

Verdict: **INCONCLUSIVE**

- Measured revision: `0c017b3eec5f4a3cdf1b04d9387c94a4a74b34de`
- Branch: `integration/obs-wave1-g5`
- Started: `2026-10-29T22:35:05.193840+00:00`
- Finished: `2026-10-29T22:37:11.861789+00:00`
- Network: `loopback only; no external network calls`
- Storage: file-backed SQLite per mode/block; logging settings `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`

## Method

TTFB is measured from the return of `HTTPConnection.endheaders(body)` to the first nonempty bytes returned by `HTTPResponse.read`; response headers do not count. The upstream and client are real loopback HTTP endpoints. Small and large scenarios use identical SSE bytes and different upstream write chunk sizes.

Warmup: `100` per mode/scenario/block. Measured: `1000` per mode/scenario, split across `5` off/on alternations (`10` mode blocks; five per mode in the required run).

Spec-scale complete: `True`. Below-spec runs are always reported as `INCONCLUSIVE`.
Fixture body: `32914` bytes, SHA-256 `152ce17643f5c00128063c28ebedd6c0c82857cf2d3bc2defeeef483dfd088d4`. Actual upstream write-size counts: `{'small': {'64': 3083486, '18': 5999}, 'large': {'8192': 24792, '146': 6198}}`.

## SQLite and logging settings

The raw JSON records settings before and after every block. A representative block is shown here:

- Logging: `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`
- SQLite before block: `{'state_store': {'journal_mode': 'delete', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 5000, 'wal_autocheckpoint': 1000}, 'stream_outcome_writer_connection': {'journal_mode': 'wal', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 50, 'wal_autocheckpoint': 1000}}`
- SQLite after block: `{'state_store': {'journal_mode': 'delete', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 5000, 'wal_autocheckpoint': 1000}, 'stream_outcome_writer_connection': {'journal_mode': 'wal', 'synchronous': 2, 'synchronous_name': 'FULL', 'busy_timeout': 50, 'wal_autocheckpoint': 1000}}`

## Fleet discovery

`/Users/enterprise/Code/citadel-worktrees/obs-wave1-g5/config/enterprise.example.json` discovered maximum configured concurrency `10`. No additional scenario: required c16 exceeds the discovered fleet maximum.

## Scenario results

| Scenario | Disabled p50/p95/p99 ms | Enabled p50/p95/p99 ms | Added p50 ms | Valid off/on | Block variation off/on ms | Verdict |
|---|---:|---:|---:|---:|---:|---|
| small-c1 | 6.731604/9.135684/13.621185 | 9.001729/17.831685/25.220875 | 2.270125 | 1000/1000 | 0.618438/2.179333 | inconclusive |
  Health gate: `failed`; reasons: `['healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c1 | 3.697437/5.078548/6.521404 | 6.383104/11.468131/17.243814 | 2.685667 | 1000/1000 | 0.950521/2.006999 | inconclusive |
  Health gate: `failed`; reasons: `['healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| small-c16 | 98.088562/214.856675/282.774605 | 198.803876/399.401246/539.949556 | 100.715314 | 1000/1000 | 45.334354/68.654188 | inconclusive |
  Health gate: `failed`; reasons: `['healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c16 | 47.600291/110.366804/155.360764 | 104.9865/197.84568/267.703606 | 57.386209 | 1000/999 | 31.342855/40.352332 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.

Per-scenario block p50 variation is reported as disabled/enabled range in milliseconds. A noisy or incomplete scenario is inconclusive, not a pass.

## Writer, queue, and memory

### small-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(40812544, 46366720), (49954816, 49954816), (50446336, 50479104), (50593792, 50593792), (50741248, 50790400)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`1.0` records/`20496.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(46366720, 49954816), (49954816, 50446336), (50479104, 50593792), (50593792, 50741248), (50790400, 50872320)]`.
### large-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(50872320, 50872320), (50954240, 50970624), (51052544, 51052544), (51167232, 51167232), (51314688, 51314688)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`1.0` records/`20496.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(50872320, 50954240), (50970624, 51052544), (51052544, 51167232), (51167232, 51314688), (51314688, 51412992)]`.
### small-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(51429376, 52363264), (55705600, 55705600), (56016896, 56016896), (56786944, 56819712), (56950784, 56950784)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`11.0` records/`225784.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(52363264, 55705600), (55705600, 56016896), (56016896, 56786944), (56819712, 56950784), (56950784, 57032704)]`.
### large-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(57065472, 57081856), (57147392, 57147392), (57196544, 57196544), (57376768, 57376768), (57376768, 57376768)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`2.0` records/`41048.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(57081856, 57147392), (57147392, 57196544), (57196544, 57376768), (57376768, 57376768), (57376768, 57589760)]`.

Process max RSS observed: `59359232` bytes. Queue charged bytes are the retained persistence-memory measurement; the writer limits are 4,096 records and 32 MiB.

## Storage stress

Representative `large-c16` enabled c16 run with a short SQLite `BEGIN IMMEDIATE` contention loop: `100/100` valid responses, p50/p95/p99 `851.789688/3222.459974/3291.555071` ms, writer drained=`True`, persistence-health=`healthy`, writer status=`{'pending': 0, 'pending_bytes': 0, 'oldest_pending_age': 0, 'dropped': 0, 'write_failures': 0, 'committed': 193}`.
Lock acquisitions/failures: `{'lock_acquisitions': 49, 'lock_failures': 0}`. Storage stress is diagnostic and is not included in the healthy-writer acceptance verdict.

## Limitations

The benchmark uses a deterministic OpenAI-compatible chat/SSE fixture and the current complete HTTP relay path. It does not claim provider-fleet coverage or production behavior. The exact measured revision and tracked-worktree state are recorded in the raw JSON. If block variation exceeds the configured noise threshold, rerun with increased samples and treat the result as inconclusive until stable.
