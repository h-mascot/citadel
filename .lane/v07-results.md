# V07 streamed TTFB benchmark

Verdict: **INCONCLUSIVE**

- Measured revision: `b7b810d4e2527b134372b5a8edba2b03e4dbeb54`
- Branch: `integration/obs-wave1-g5`
- Started: `2026-10-29T13:17:02.452929+00:00`
- Finished: `2026-10-29T13:42:29.209769+00:00`
- Network: `loopback only; no external network calls`
- Storage: file-backed SQLite per mode/block; logging settings `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`

## Method

TTFB is measured from the return of `HTTPConnection.endheaders(body)` to the first nonempty bytes returned by `HTTPResponse.read`; response headers do not count. The upstream and client are real loopback HTTP endpoints. Small and large scenarios use identical SSE bytes and different upstream write chunk sizes.

Warmup: `100` per mode/scenario/block. Measured: `1000` per mode/scenario, split across `5` off/on alternations (`10` mode blocks; five per mode in the required run).

Spec-scale complete: `True`. Below-spec runs are always reported as `INCONCLUSIVE`.
Fixture body: `32914` bytes, SHA-256 `152ce17643f5c00128063c28ebedd6c0c82857cf2d3bc2defeeef483dfd088d4`. Actual upstream write-size counts: `{'small': {'64': 2946762, '18': 5733}, 'large': {'8192': 23816, '146': 5954}}`.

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
| small-c1 | 9.716458/135.309107/223.142338 | 42.23525/209.392818/376.361147 | 32.518792 | 1000/1000 | 22.749146/70.515291 | inconclusive |
  Health gate: `failed`; reasons: `['healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c1 | 12.106/85.631095/297.248324 | 61.503084/498.605396/1290.651645 | 49.397084 | 1000/1000 | 21.823041/118.468416 | inconclusive |
  Health gate: `failed`; reasons: `['healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| small-c16 | 171.177458/963.891864/1860.088886 | 708.583709/2509.182625/3754.219867 | 537.406251 | 926/861 | 169.834896/203.518146 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c16 | 85.490687/399.473688/688.903354 | 567.197667/2101.504263/3208.158729 | 481.70698 | 956/867 | 117.938374/218.456729 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.

Per-scenario block p50 variation is reported as disabled/enabled range in milliseconds. A noisy or incomplete scenario is inconclusive, not a pass.

## Writer, queue, and memory

### small-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(40222720, 45875200), (51232768, 51232768), (51806208, 44056576), (46317568, 46317568), (46432256, 46432256)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`22.0` records/`450784.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(45875200, 51232768), (51232768, 51806208), (44056576, 46317568), (46317568, 46465024), (46432256, 46481408)]`.
### large-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(46546944, 45629440), (47235072, 47251456), (45268992, 40239104), (42926080, 42319872), (6733824, 35192832)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`17.0` records/`348344.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(45629440, 47235072), (47251456, 45219840), (40239104, 42926080), (42319872, 12500992), (35241984, 41435136)]`.
### small-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(41533440, 42221568), (45170688, 45170688), (45563904, 45563904), (45924352, 45940736), (46186496, 46186496)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`4.0` records/`82104.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(42221568, 45170688), (45170688, 45563904), (45563904, 45924352), (45940736, 46186496), (46186496, 46252032)]`.
### large-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(46268416, 46268416), (46432256, 46432256), (46465024, 46465024), (46661632, 46678016), (46891008, 46891008)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`2.0` records/`41024.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(46268416, 46432256), (46432256, 46465024), (46465024, 46661632), (46678016, 46891008), (46891008, 46891008)]`.

Process max RSS observed: `52002816` bytes. Queue charged bytes are the retained persistence-memory measurement; the writer limits are 4,096 records and 32 MiB.

## Storage stress

Representative `large-c16` enabled c16 run with a short SQLite `BEGIN IMMEDIATE` contention loop: `77/100` valid responses, p50/p95/p99 `5731.706708/9313.815725/9996.185905` ms, writer drained=`True`, persistence-health=`healthy`, writer status=`{'pending': 0, 'pending_bytes': 0, 'oldest_pending_age': 0, 'dropped': 0, 'write_failures': 0, 'committed': 172}`.
Lock acquisitions/failures: `{'lock_acquisitions': 224, 'lock_failures': 0}`. Storage stress is diagnostic and is not included in the healthy-writer acceptance verdict.

## Limitations

The benchmark uses a deterministic OpenAI-compatible chat/SSE fixture and the current complete HTTP relay path. It does not claim provider-fleet coverage or production behavior. The exact measured revision and tracked-worktree state are recorded in the raw JSON. If block variation exceeds the configured noise threshold, rerun with increased samples and treat the result as inconclusive until stable.
