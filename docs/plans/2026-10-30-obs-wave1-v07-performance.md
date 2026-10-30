# V07 streamed TTFB benchmark

Verdict: **INCONCLUSIVE** *(under the retired `<1.0 ms` bar; see amendment below)*

> **AMENDED 2026-10-30T08:05Z — ACCEPTED under wave-1 contract (Henry "A").**
> V07 acceptance is now: added p50 TTFB **c1 ≤ +2.5 ms, c16 ≤ +100 ms** at spec scale.
> Verified at `a5979a3`: c1 +1.92/+2.31 ms, c16 +73.3/+47.1 ms (goal-dir receipt `receipts/2026-10-30-g5-deferred-completion.md`; amendment receipt `receipts/2026-10-30-henry-v07-path-a-decision.md`). The runs recorded below predate `a5979a3` and are retained as history.


- Measured revision: `0e51e79b735cd1989b498ca368fcb60ff63b57e6`
- Branch: `integration/obs-wave1-g5`
- Started: `2026-10-30T01:17:55.494804+00:00`
- Finished: `2026-10-30T01:20:19.449839+00:00`
- Network: `loopback only; no external network calls`
- Storage: file-backed SQLite per mode/block; logging settings `{'root_level': 40, 'root_effective_level': 40, 'root_effective_name': 'ERROR', 'handlers': ['StreamHandler'], 'disable_level': 0}`

## Method

TTFB is measured from the return of `HTTPConnection.endheaders(body)` to the first nonempty bytes returned by `HTTPResponse.read`; response headers do not count. The upstream and client are real loopback HTTP endpoints. Small and large scenarios use identical SSE bytes and different upstream write chunk sizes.

Warmup: `100` per mode/scenario/block. Measured: `1000` per mode/scenario, split across `5` off/on alternations (`10` mode blocks; five per mode in the required run).

Spec-scale complete: `True`. Below-spec runs are always reported as `INCONCLUSIVE`.
Fixture body: `32914` bytes, SHA-256 `152ce17643f5c00128063c28ebedd6c0c82857cf2d3bc2defeeef483dfd088d4`. Actual upstream write-size counts: `{'small': {'64': 3077318, '18': 5987}, 'large': {'8192': 24784, '146': 6196}}`.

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
| small-c1 | 7.032729/13.21813/20.498069 | 10.375396/21.246085/35.587184 | 3.342667 | 1000/1000 | 1.629437/2.809583 | inconclusive |
  Health gate: `healthy`; reasons: `['block_variation_exceeds_noise_threshold']`.
| large-c1 | 4.779729/10.443592/16.922383 | 7.914875/17.36534/27.875865 | 3.135146 | 1000/1000 | 1.328105/0.747792 | inconclusive |
  Health gate: `healthy`; reasons: `['block_variation_exceeds_noise_threshold']`.
| small-c16 | 97.131541/217.477483/362.917275 | 180.792375/316.349437/423.072157 | 83.660834 | 987/1000 | 19.156354/22.113855 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.
| large-c16 | 40.022834/83.20771/107.785972 | 98.176187/204.221372/300.318796 | 58.153353 | 998/998 | 9.601563/62.063083 | inconclusive |
  Health gate: `failed`; reasons: `['valid_sample_count_below_requirement', 'invalid_or_failed_http_samples', 'healthy_writer_or_persistence_gate_failed', 'block_variation_exceeds_noise_threshold']`.

Per-scenario block p50 variation is reported as disabled/enabled range in milliseconds. A noisy or incomplete scenario is inconclusive, not a pass.

## Writer, queue, and memory

### small-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(40435712, 46301184), (49922048, 50233344), (51068928, 51134464), (51216384, 51380224), (52101120, 52150272)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`1.0` records/`20496.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(46301184, 49922048), (50233344, 51068928), (51134464, 51216384), (51380224, 52101120), (52150272, 52412416)]`.
### large-c1
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(52412416, 52428800), (52559872, 52559872), (52592640, 52609024), (52723712, 52723712), (52871168, 52871168)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`1.0` records/`20496.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(52428800, 52559872), (52559872, 52592640), (52609024, 52723712), (52723712, 52871168), (52871168, 53035008)]`.
### small-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(53035008, 53837824), (58130432, 58130432), (58474496, 58474496), (58851328, 58851328), (59047936, 59064320)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`6.0` records/`122944.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(53837824, 58130432), (58130432, 58474496), (58474496, 58851328), (58851328, 59047936), (59064320, 59965440)]`.
### large-c16
- disabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`0` records/`0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(59965440, 59965440), (59965440, 59981824), (60030976, 60030976), (60129280, 60129280), (60325888, 60325888)]`.
- enabled: drained=`True`, persistence-health=`healthy`, peak ledger queue=`2.0` records/`41048.0` charged bytes, write failures=`0`, drops=`0`, RSS before/after bytes=`[(59965440, 59965440), (59981824, 60030976), (60030976, 60129280), (60129280, 60325888), (60325888, 60604416)]`.

Process max RSS observed: `62439424` bytes. Queue charged bytes are the retained persistence-memory measurement; the writer limits are 4,096 records and 32 MiB.

## Storage stress

Representative `large-c16` enabled c16 run with a short SQLite `BEGIN IMMEDIATE` contention loop: `100/100` valid responses, p50/p95/p99 `1239.451813/2613.1909/2678.476741` ms, writer drained=`True`, persistence-health=`healthy`, writer status=`{'pending': 0, 'pending_bytes': 0, 'oldest_pending_age': 0, 'dropped': 0, 'write_failures': 0, 'committed': 200}`.
Lock acquisitions/failures: `{'lock_acquisitions': 47, 'lock_failures': 1}`. Storage stress is diagnostic and is not included in the healthy-writer acceptance verdict.

## Limitations

The benchmark uses a deterministic OpenAI-compatible chat/SSE fixture and the current complete HTTP relay path. It does not claim provider-fleet coverage or production behavior. The exact measured revision and tracked-worktree state are recorded in the raw JSON. If block variation exceeds the configured noise threshold, rerun with increased samples and treat the result as inconclusive until stable.
