# Step 31 — Performance Engineering Report

## Summary

The repository now has reproducible Locust scenarios for uniform transfers, hot-account transfer
contention, and a mixed read/write workload. A runner provisions a new migrated PostgreSQL database
for each scenario and pool setting, seeds accounts through the account and ledger services, starts
an isolated FastAPI process, samples pool metrics, and drops only the temporary database it created.
The existing development database and Docker volume were not reset or modified by the benchmark.

The measured comparison did not support increasing the configured pool maximum from 10 to 20.
Pool size 20 reduced throughput across all three workloads and made the hot-account p99
substantially worse. The application's pool default and database schema/indexes therefore remain
unchanged.

## Method

- Load generator: Locust 2.47.0 (pinned in the development dependency set).
- API: the existing FastAPI application served by Uvicorn, on local loopback HTTP.
- Database: PostgreSQL 16.16 in the existing Docker Engine. Tests and benchmarks used only fresh
  temporary databases named with the existing `ledger_step30_` test-fixture prefix; they migrated
  to revision 0003 and applied the already documented database-local grants. The persistent
  `ledger` database was not used by the runner.
- Synthetic data: 16 customer accounts, each opened with a 1,000,000,000 minor-unit deposit using
  `LedgerMovementService`. Transfers were one minor unit and used unique idempotency keys. Thus
  all test account starting states and subsequent writes were represented by valid ledger entries.
- Scenarios: 24 Locust users per run, 10 seconds per run, one run per scenario and pool setting.
  The uniform and hot-account scenarios issued transfers only. The mixed workload weighted one
  transfer task against five read tasks: balance (3), account history (1), transaction detail (1).
  Account selection is randomized within each specified workload shape; account count, workload
  weights, duration, user count, and pool settings are fixed by the runner.
- Comparison: pool maximum 10 (current default) versus 20. Other API and database settings were
  held constant; the local benchmark API used a high test-only rate limit to avoid the production
  per-client quota limiting the generator.
- Metrics: Locust aggregate requests/second, total request count, failed requests, error rate,
  p50/p95/p99 latency, and the maximum sampled `ledger_db_pool_connections{state="used"}` and
  `ledger_db_pool_requests_waiting` values. Pool gauges were sampled at 250 ms intervals. Runs
  reported no failed requests.
- Host: Windows 10 (build 19045), Python 3.12.6, 8 logical CPUs; Docker Engine 29.10.1;
  PostgreSQL container image `postgres:16-alpine`, PostgreSQL 16.16, `shared_buffers=128MB`,
  `max_connections=100`, with no explicit container memory limit. The API, Locust, and PostgreSQL
  all ran on the same development machine. Results are local development measurements, not a
  production capacity forecast.

## Before-and-after measurements

The “after” column is the tested candidate pool maximum 20; the baseline is the current pool
maximum 10. Values are from a single 10-second run for each cell, rounded by Locust to whole
milliseconds for percentiles.

| Workload | Pool max | Requests | RPS | p50 | p95 | p99 | Failed | Error rate | Peak used | Peak waiting |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Uniform transfers | 10 baseline | 1,347 | 149.12 | 120 ms | 220 ms | 280 ms | 0 | 0% | 10 | 14 |
| Uniform transfers | 20 candidate | 1,214 | 134.47 | 100 ms | 370 ms | 540 ms | 0 | 0% | 20 | 17 |
| Hot-account transfers | 10 baseline | 779 | 86.23 | 190 ms | 630 ms | 930 ms | 0 | 0% | 10 | 14 |
| Hot-account transfers | 20 candidate | 772 | 85.36 | 67 ms | 920 ms | 1,900 ms | 0 | 0% | 20 | 18 |
| Mixed read/write | 10 baseline | 2,461 | 272.79 | 51 ms | 100 ms | 130 ms | 0 | 0% | 10 | 10 |
| Mixed read/write | 20 candidate | 2,244 | 248.84 | 59 ms | 110 ms | 150 ms | 0 | 0% | 11 | 11 |

On this shared local host, more concurrent database connections did not translate into higher
transfer throughput. The hot-account test is serialized by the intentionally retained balance-row
lock, and pool 20 allowed more requests to reach the same contended row; its p99 rose from 0.93 s to
1.9 s. The uniform case also lost throughput and worsened p95/p99. Mixed-workload throughput
dropped about 9%. Keep `DB_POOL_MAX_SIZE=10` as configured and
re-measure against deployment hardware and expected traffic before changing it.

## Profiling and query analysis

The runner profiles 100 sequential transfer, transaction-detail read, and balance-read cycles
using `cProfile` on a fresh database. The recorded profile took 1.59 seconds in total; Psycopg
connection wait/select accounted for 1.42 seconds cumulative, while `TransferService` accounted for
1.04 seconds. The profile counts 1,400 cursor executions across the 100 transfers,
which reflects the existing multi-statement transaction protocol and local database round trips.
Most observed time in this local run was waiting on PostgreSQL/network I/O rather than Python CPU.
Because this profile is serial and runs through the service layer, it does not characterize API
serialization CPU or production network latency.

`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` was run on the same synthetic database after profiling.
Observed execution times were:

| Query | Planning | Execution | Observed access path |
| --- | ---: | ---: | --- |
| Account history, newest 20 | 0.302 ms | 0.279 ms | `idx_entries_account_created_id` bitmap index scan; small result was top-N sorted |
| Entries for one transaction | 0.104 ms | 0.105 ms | `idx_entries_transaction_id` bitmap index scan |
| Ordered two-balance lock | 0.065 ms | 0.088 ms | `account_balances_pkey` bitmap scan, UUID sort, then `LockRows` |

The account-history plan used the existing composite index to select an account's entries and
performed a small in-memory top-N sort over 101 rows. Transaction detail used the transaction ID
index. The two-balance lock query used the balance table primary key, sorted the two rows by account
UUID, then locked them in that order using `ORDER BY account_id FOR UPDATE`. These small synthetic
table sizes do not justify additional indexes; further indexes would add write and storage cost
without an observed query bottleneck. The ordered lock query was also exercised concurrently by the
existing concurrency suite.

## Optimization decision and limitations

- No schema, index, lock, transaction-isolation, or financial-service behavior was changed.
- No increase to the connection-pool default was retained. The pool comparison is the before/after
  experiment; evidence showed no overall improvement.
- The benchmark is repeatable but each reported cell is one short run. Percentiles are subject to
  Windows scheduling, Docker Desktop resource contention, startup warm-up, and local network
  overhead. Repeat with longer durations and multiple repetitions for capacity planning.
- PostgreSQL was tested on one local container with default image configuration. These measurements
  do not determine safe production pool size; that depends on the PostgreSQL connection budget,
  replicas/workers, CPU and memory limits, and workload mix.
- The built-in profile is a synchronous service-layer profile. Use a production-like staging load
  and an external sampling profiler if CPU-level API profiling becomes necessary.

## Reproduction

After installing `.[dev]` and verifying the configured project PostgreSQL host and roles:

```powershell
$env:LEDGER_PERF_DURATION_SECONDS = "15"
$env:LEDGER_PERF_USERS = "24"
python -m scripts.run_performance
```

The default run performs all six workload/pool combinations, profiles the service workload, and
prints a compact JSON report containing measurements and query-plan summaries. Temporary Locust
CSV files live under a system temp directory and are removed after each run. The runner reuses the
Step 30 disposable-database fixture, which creates and drops only its uniquely named temporary
database; it never drops or resets the configured `ledger` database or its volume.
