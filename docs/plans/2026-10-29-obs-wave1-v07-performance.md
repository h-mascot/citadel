# V07 streamed TTFB benchmark

Verdict: **INCONCLUSIVE**

- Measured revision: `0e51e79b735cd1989b498ca368fcb60ff63b57e6`
- Branch: `integration/obs-wave1-g5`
- Started: `2026-10-30T01:56:45.604226+00:00`
- Finished: `2026-10-30T01:59:48.340971+00:00`
- Network: `loopback only; no external network calls`
- Storage: file-backed SQLite per mode/block; logging settings `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`

## Method

TTFB is measured from the return of `HTTPConnection.endheaders(body)` to the first nonempty bytes returned by `HTTPResponse.read`; response headers do not count. The upstream and client are real loopback HTTP endpoints. Small and large scenarios use identical SSE bytes and different upstream write chunk sizes.

Warmup: `100` per mode/scenario/block. Measured: `1000` per mode/scenario, split across `5` off/on alternations (`10` mode blocks; five per mode in the required run).

Spec-scale complete: `True`. Below-spec runs are always reported as `INCONCLUSIVE`.
Fixture body: `32914` bytes, SHA-256 `152ce17643f5c00128063c28ebedd6c0c82857cf2d3bc2defeeef483dfd088d4`. Actual upstream write-size counts: `{'small': {'64': 3070636, '18': 5974}, 'large': {'8192': 24796, '146': 6199}}`.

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
| small-c1 | 8.035792/20.365571/38.472665 | 13.149354/38.536387/57.21052 | 5.113562 | 1000/1000 | 2.706812/5.008417 | inconclusive |
  Health gate: `healthy`; reasons: `['block_variation_exceeds_noise_threshold']`.
| large-c1 | 5.788667/12.774356/21.686379 | 10.384042/30.439042/44.228935 | 4.595375 | 1000/1000 | 1.534792/6.676917 | inconclusive |
  Health gate: `healthy`; reasons: `['block_variation_exceeds_noise_threshold']`.
| small-c16 | 110.563792/405.0257/806.739725 | 239.277458/730.783887/1185.71599 | 128.713666 | 985/995 | 106.289/109.596666 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c16 | 65.720124/166.763613/231.063078 | 113.26975/182.841012/231.253682 | 47.549626 | 1000/999 | 35.719104/37.288249 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.

Per-scenario block p50 variation is reported as disabled/enabled range in milliseconds. A noisy or incomplete scenario is inconclusive, not a pass.

## Writer, queue, and memory

### small-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(40878080, 46120960), (49643520, 49659904), (50266112, 50315264), (50364416, 50380800), (50577408, 50610176)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`1.0` records/`20496.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(46120960, 49643520), (49659904, 50266112), (50315264, 50364416), (50380800, 50577408), (50610176, 50692096)]`.
### large-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(50692096, 50692096), (50806784, 50806784), (50921472, 50921472), (51183616, 51183616), (51314688, 51314688)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`1.0` records/`20496.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(50692096, 50806784), (50806784, 50921472), (50921472, 51183616), (51183616, 51314688), (51314688, 51412992)]`.
### small-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(51412992, 52199424), (56786944, 56786944), (57425920, 57442304), (59113472, 59113472), (59179008, 59179008)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`3.0` records/`61576.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(52199424, 56786944), (56786944, 57425920), (57442304, 59113472), (59113472, 59179008), (59179008, 59375616)]`.
### large-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(59375616, 59375616), (59867136, 59867136), (59883520, 59883520), (60162048, 60162048), (60243968, 60260352)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`3.0` records/`61576.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(59375616, 59867136), (59867136, 59883520), (59883520, 60162048), (60162048, 60243968), (60260352, 60375040)]`.

Process max RSS observed: `62210048` bytes. Queue charged bytes are the retained persistence-memory measurement; the writer limits are 4,096 records and 32 MiB.

## Storage stress

Representative `large-c16` enabled c16 run with a short SQLite `BEGIN IMMEDIATE` contention loop: `100/100` valid responses, p50/p95/p99 `982.891854/2839.002328/3019.01111` ms, writer drained=`True`, persistence-health=`healthy`, writer status=`{'pending': 0, 'pending_bytes': 0, 'oldest_pending_age': 0, 'dropped': 0, 'write_failures': 0, 'committed': 200}`.
Lock acquisitions/failures: `{'lock_acquisitions': 44, 'lock_failures': 1}`. Storage stress is diagnostic and is not included in the healthy-writer acceptance verdict.

## Limitations

The benchmark uses a deterministic OpenAI-compatible chat/SSE fixture and the current complete HTTP relay path. It does not claim provider-fleet coverage or production behavior. The exact measured revision and tracked-worktree state are recorded in the raw JSON. If block variation exceeds the configured noise threshold, rerun with increased samples and treat the result as inconclusive until stable.
