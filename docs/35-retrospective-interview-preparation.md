# Step 35 — Retrospective and Interview Preparation

This review describes the repository at commit `2e5bc0f` plus the verification performed for Step 35 on 2026-12-11. It is a learning and demonstration ledger service, not a certified banking platform. The statements below distinguish verified implementation from known limitations.

## Final review

### Architecture and guarantees

- `app/domain` contains framework- and persistence-independent money, account, entry, and transaction rules.
- `app/services` coordinates account, movement, transfer, reversal, idempotency, and reconciliation use cases.
- `app/db` owns the Psycopg 3 pool, handwritten parameterized SQL, transaction scope, repositories, migrations, and reconciliation queries.
- `app/api` provides FastAPI routes, validation, authentication, request limits, error mapping, lifecycle, health, and metrics.
- PostgreSQL transactions group financial transaction headers, append-only entries, balance snapshots, and successful idempotency responses. Deferred database constraints and triggers enforce important ledger invariants at commit. Services enforce eligibility and overdraft rules.
- Multi-account writers lock balance rows in ascending account UUID order. Reversals additionally serialize on the original transaction and are guarded by a partial unique index.
- These protections apply to the supported application path and restricted runtime role. A privileged database owner can bypass application-role protections.

### Findings

| Area | Finding | Disposition |
| --- | --- | --- |
| Financial correctness | Integer minor units, balanced postings, one transaction scope for each write, deferred integrity checks, and concurrency tests align with the stated accounting model. | No verified service-path defect found in this review. |
| Historical database state | The configured development database has 340 stored-balance discrepancies, all attributed by the read-only Step 34 investigation to historical test setup: 296 direct snapshot writes plus 44 rows from a committed schema test fixture. | Genuine data-integrity discrepancy in that database. Reconciliation reports it correctly. It is not ignored or repaired here. See [Step 34 investigation](34-database-integrity-investigation.md). |
| Test isolation | The ordinary API/concurrency integration fixtures use the configured database and can leave ledger-valid test records. Step 30 advanced tests and Step 31 performance runner create isolated databases. | A known test-environment limitation. Step 35's full run used a fresh temporary PostgreSQL cluster so it did not add rows to the configured development database. |
| OpenAPI | Middleware authentication and some centralized error behavior are not fully represented as OpenAPI security/error declarations. | Disclosed in README/API docs; generated spec otherwise reflects the endpoint schemas. |
| Observability | Metrics and the request limiter are process-local and reset on restart. | Documented trade-off; shared storage is required for multi-process/global behavior. |
| Performance | The checked-in measurements are one short local run per workload/pool setting on a shared development host. | Useful for comparison only; not an SLO or production capacity estimate. See [performance report](31-performance-report.md). |
| Deployment | Compose packages a single-host stack and runs a one-shot migration service before the API. | Verified below. It does not provide HA, automated backups, PITR, TLS termination, secret rotation, or production certification. |

The repository search found no unfinished TODO/FIXME markers or stubbed application implementations. The `NotImplemented` returns in `Money` implement Python's operator protocol for unsupported operand types; the `pass` in a security test is an expected exception assertion. No broad code change was justified by this review.

### Setup and deployment verification

The documented Compose path was exercised with a unique temporary project, generated test-only credentials, and a disposable database volume. It used the already-built image and did not attach to or change the pre-existing PostgreSQL container or its volume.

- `docker compose config --quiet`: passed.
- `docker build --pull --tag double-entry-ledger:step35-review .`: passed; inspected image user was `10001:10001`.
- Compose started PostgreSQL, completed the one-shot Alembic job, and started the API.
- `GET /health` returned `ok`; `GET /ready` returned `ready`.
- Created two accounts, posted a deposit, and posted a balanced transfer through authenticated, idempotent API requests.
- The temporary deployment reached Alembic revision `0004_runtime_role`; the dedicated Compose project, its containers, network, and newly created volume were removed afterward.
- Local setup commands in README use the checked-in `.env.example`, Python package install, `make migrate`, `make test`, Ruff, and Mypy targets. `.env` is ignored by Git and was not read into this report or staged.

## Retrospective

### Decisions that worked well

1. **Integer minor units and a currency-aware `Money` value object.** This avoids binary floating-point rounding in postings and gives the domain explicit currency checks and signed-64-bit bounds.
2. **Append-only entries and corrections by reversal.** The system records a correcting event rather than rewriting the original transaction. It preserves audit history and makes the correction visible in the same ledger.
3. **One PostgreSQL transaction for a financial operation.** Entry writes, balance snapshot changes, idempotency response, and commit-time constraints share one atomic boundary. This makes rollback behavior straightforward to reason about and test.
4. **Ordered row locking.** Sorting account UUIDs before `FOR UPDATE` gives opposite-direction transfers a common lock order. Hot accounts still serialize, which is the intended correctness trade-off.
5. **Database constraints in addition to service validation.** The service gives useful business errors; PostgreSQL remains a final integrity boundary if an application path forgets a check.
6. **Retry safety through idempotency.** The response is persisted in the same transaction as the operation. After a network failure with an uncertain commit result, retrying the same client/key/request can retrieve the committed response without posting again.
7. **Reconciliation reports rather than repairs.** The integrity command can reveal snapshot/history divergence without silently changing financial state.
8. **Evidence-led performance tuning.** The pool comparison did not support raising the pool maximum. No extra index or weaker locking was introduced without a measured need.

### Challenges and bugs the project surfaced

- Early test helpers directly seeded balance snapshots without matching ledger entries; a committed schema test fixture also left rows behind. Step 26 changed current fixture setup to use ledger movements and rollback behavior. The committed historical records remain in the existing development database and reconcile as 340 mismatches; this review deliberately left them untouched.
- Concurrent transfers require coordination at the balance row, not just atomic SQL statements. Deterministic lock ordering prevents the common two-account deadlock cycle while preserving overdraft checks against the latest locked snapshot.
- A client can lose its connection after PostgreSQL commits but before receiving the response. The service avoids blind financial retries and instead relies on the same idempotency key to resolve that uncertainty.
- Increasing the connection pool raised contention and reduced throughput in the tested local scenarios. More concurrent sessions do not automatically mean greater throughput when writes converge on a hot account or share a small database.
- Deployment credentials are split between an administrative migration connection and the restricted runtime connection. Compose gates API startup on PostgreSQL health and successful migration, avoiding simultaneous migration runners within this deployment path.

### Known limitations to state plainly

- The current configured development database remains inconsistent: 340 historical account balance snapshots differ from ledger sums. The Step 34 report contains the record-level evidence and no remediation was performed.
- Ordinary API/concurrency integration tests can persist ledger-valid test accounts and transactions into whichever database is configured. Use a disposable PostgreSQL instance for test runs; Step 35 did so.
- The service is single-database and synchronously posts within a request. The limiter and metrics are process-local.
- Cash deposits/withdrawals use a seeded USD system account. There is no foreign exchange or cross-currency transfer support.
- There is no customer identity or role system beyond API keys, no payment-rail integration, no automatic write retry, and no automated idempotency cleanup scheduler.
- The Compose example is single-host packaging. Automated backups, WAL archiving, point-in-time recovery, high availability, secret rotation, TLS termination, and external log/metric retention are not configured.
- Performance results are short local samples and should not be used as production capacity commitments.

## Two-minute project explanation

> I built a double-entry ledger service in Python with FastAPI and PostgreSQL. It records deposits, withdrawals, transfers, and reversals as immutable transactions containing signed integer minor-unit entries. Each transaction balances to zero, and the database plus service layer keep the account balance snapshots synchronized with those entries.
>
> The architecture has four layers. The domain layer defines money and ledger invariants without depending on FastAPI or PostgreSQL. Services coordinate business operations. Persistence uses Psycopg 3 and handwritten parameterized SQL. FastAPI exposes authenticated APIs, validation, request correlation, health checks, and metrics.
>
> For a transfer, the service opens one PostgreSQL transaction, claims or replays the idempotency key, locks both balance rows in ascending account-ID order, checks account state, currency, and overdraft rules, writes the transaction header and entries, updates both snapshots, stores the response, and commits. A failure at any point rolls back the entire operation. Database triggers and constraints provide a second integrity boundary. Reversals create a new transaction with inverse entries instead of editing history.
>
> I tested the service with unit, PostgreSQL integration, concurrency, Hypothesis, failure-injection, and reconciliation tests. The full suite currently has 202 passing tests. I also built and smoke-tested the Compose deployment on a disposable database. One important finding is that an existing development database contains 340 historical test-fixture balance discrepancies. The fixtures have been corrected, but the database was not silently altered; the investigation is documented. The project is a demonstration service, not a production-certified banking system.

## Ten-minute technical walkthrough

Use this order to keep the walkthrough concrete. Open the named modules when demonstrating the corresponding section.

1. **Problem and model (1 minute):** explain why a balance is derived from signed postings, why amounts use integer minor units, and why each transaction must balance by currency.
2. **Layers (1 minute):** show `app/domain`, `app/services`, `app/db`, and `app/api`; emphasize that the domain has no database or web-framework imports.
3. **Persistence boundary (1 minute):** show `app/db/transaction.py` and `app/db/repositories.py`. Psycopg transaction scope owns commit/rollback; repositories issue parameterized SQL; migrations enforce schema rules.
4. **Transfer path (2 minutes):** follow `app/api/transfers.py` to `app/services/transfers.py`. Mention authentication, request validation, normalized request hash, idempotency claim/replay, ordered balance locks, overdraft check, transaction header/entries, snapshot updates, response persistence, and commit.
5. **Concurrency and isolation (1 minute):** PostgreSQL's default READ COMMITTED behavior is used for writes. Explicit `FOR UPDATE` locks serialize account mutations; a stable UUID order reduces deadlocks. Hot accounts remain serialized. Reconciliation uses a repeatable-read, read-only snapshot.
6. **Idempotency and reversals (1 minute):** same client/key/hash replays a saved response; a changed payload conflicts. Reversals are new immutable transactions, limited to one full reversal and subject to current account and overdraft rules.
7. **Integrity and failure handling (1 minute):** deferred database checks reject invalid committed transactions. Service failures leave no partial posting. Connection loss around commit can leave the client uncertain, so the same idempotency key is the recovery mechanism.
8. **Security and operations (1 minute):** API keys are validated and compared by digest, sensitive request material is excluded from logs, the runtime DB role is restricted, image runs as UID 10001, migrations precede API startup, and `/health` differs from DB-backed `/ready`.
9. **Testing, performance, and limits (1 minute):** cite the current 202-pass suite and local-only Step 31 results. State the 340 historical discrepancies, ordinary integration-test database-isolation limitation, process-local metrics/limiter, and absent HA/backup automation. Close with what would need a separate design before scaling.

### Architecture and transfer flow

```text
HTTP client
   │ API key + idempotency key
   ▼
FastAPI middleware/routes ── request ID, validation, safe errors
   │ normalized command
   ▼
Services ── account/overdraft rules, idempotency, operation orchestration
   │ one transaction_scope
   ▼
Psycopg repositories ── parameterized SQL, sorted balance-row locks
   │
   ▼
PostgreSQL ── transaction + entries + snapshots + idempotency response
              deferred constraints/triggers ── COMMIT or ROLLBACK
```

For transfers, the sorted row locks are acquired before reading the mutable balance snapshots used for the overdraft decision. Both entries are signed: source negative, destination positive. The sum is zero. Snapshot updates, entries, transaction header, and idempotency response are in the same database transaction. Logs include a request ID and financial transaction ID where available; metrics avoid high-cardinality raw IDs.

## Interview questions and concise answers

### Accounting and data model

**Why double-entry accounting?**<br>
Every movement has offsetting postings. The zero-sum invariant exposes unbalanced writes and provides an auditable explanation of where value moved. The account balance is the signed sum of entries; the stored balance is a read-optimized snapshot checked by reconciliation.

**Why integer minor units instead of `float` or `Decimal`?**<br>
Binary floats cannot represent many decimal fractions exactly. The API and database store integer minor units, so arithmetic and equality checks are exact within signed BIGINT bounds. A currency-aware value object prevents combining different currencies. Currency exponent and presentation formatting belong at the API/client boundary; this implementation does not perform FX.

**Why keep both entries and balance snapshots?**<br>
Entries are the append-only source history. A snapshot avoids summing an account's entire history on every balance read. Updating snapshot and entries atomically prevents the normal service path from observing half a posting; reconciliation detects drift.

### PostgreSQL transactions and concurrency

**How does a transfer become atomic?**<br>
One `transaction_scope` contains idempotency claim/replay, row locks, validation against locked state, transaction and entry inserts, both snapshot changes, and stored response. PostgreSQL commit succeeds for all of it or rollback removes all of it. Deferred checks run before commit completes.

**Why row-level locks, and why sort account IDs?**<br>
Transfers need to prevent two requests from checking the same old balance and overspending it. `SELECT ... FOR UPDATE` serializes writes to each account balance. Sorting all target UUIDs gives competing transfers the same acquisition order, avoiding the classic A→B versus B→A cycle. It cannot remove hot-account serialization; that is required by the current consistency model.

**What isolation level is used? Why not SERIALIZABLE?**<br>
Writes use PostgreSQL's default READ COMMITTED plus explicit row locks around mutable balance rows. The lock and transaction boundaries cover the invariants the operation needs. The project does not claim serializable isolation. Reconciliation uses REPEATABLE READ READ ONLY so its multi-query report uses a consistent snapshot. Moving to SERIALIZABLE would need a reviewed retry strategy for serialization failures and evidence that current protections are insufficient.

**What happens on a deadlock or lock timeout?**<br>
PostgreSQL aborts the transaction. Persistence maps deadlock/timeout failures to safe availability errors, and the complete write rolls back. The application does not automatically retry financial commands; clients can retry with the same idempotency key.

**What if the database commits but the HTTP response is lost?**<br>
The caller cannot infer whether commit happened. Because the successful response and idempotency record commit with the financial writes, the client retries the same client/key/request and receives the stored response if the original commit succeeded. A different payload under the same key conflicts.

### Idempotency, reversals, and reconciliation

**How is idempotency scoped?**<br>
The key is scoped by authenticated client ID. The application stores a digest and a hash of the operation plus normalized validated fields. A matching request replays the stored status/body; a different request hash returns conflict. Claim, posting, and response share one transaction, so there is no separately committed in-progress claim to get stuck.

**How do you correct an incorrect posted transaction?**<br>
Create a full reversal transaction with exact opposite entries and a reference to the original. Do not mutate the original. The original is serialized with an advisory transaction lock, a unique database guard prevents multiple reversals, and current account/overdraft rules still apply. If the full reversal would breach an overdraft limit, it is rejected rather than partially applied.

**What does reconciliation check, and can it repair?**<br>
It reports nine integrity categories, including currency totals, transaction balance/entry counts, stored versus derived account balances, references, missing/orphan balances, and reversal shape/uniqueness. It runs against a repeatable-read, read-only snapshot. It never repairs data. In this environment it reports 340 historical test-data snapshot mismatches; those remain unresolved by design pending an explicit remediation decision.

### Failure handling and security

**What failures are tested?**<br>
Tests cover service/database rollback behavior, constraint rejection, connection availability, idempotency, concurrent writers, and crash/failure boundaries that can be isolated in test processes/databases. A unit/integration suite cannot reproduce every operating-system, storage-device, network partition, or real power-loss mode.

**How are secrets and errors handled?**<br>
Configuration comes from environment values, not image layers. API keys are length/format checked, hashed for constant-time comparison, and excluded from logs. The application uses a restricted PostgreSQL runtime role; only migration execution uses the admin URL. Error responses do not expose SQL or credentials. Deployment still needs operator-controlled TLS, secret rotation, and log retention.

**What does readiness mean?**<br>
`/health` indicates the process responds. `/ready` checks database connectivity and returns `503` when the app should not receive traffic. Neither returns connection details. Business endpoints and metrics require an API key.

### Scaling and trade-offs

**How would you scale this to 100× traffic?**<br>
First profile production-like workloads, set a connection budget across workers/replicas, and test longer repeated load runs. Add API replicas only after accounting for database connection capacity and moving the process-local limiter/metrics to shared infrastructure. Tune queries and indexes from real plans. Partitioning or account-based sharding would require migrations and careful key/transaction design; cross-shard transfers lose the current single-database atomic boundary. Async posting/outbox would change API consistency semantics and needs explicit event delivery guarantees. No one change guarantees 100×.

**Why not use a queue or an outbox now?**<br>
The service is synchronous and has no downstream event publisher. Adding a queue/outbox without a consumer requirement would add state and failure modes. If external events become necessary, an outbox can commit event intent with the ledger transaction, then publish asynchronously with idempotent consumers; it is not implemented today.

## Resume bullets

Use only claims that fit the target role and be ready to explain the evidence:

- Built a Python/FastAPI double-entry ledger backed by PostgreSQL and Psycopg 3, recording transfers, deposits, withdrawals, and immutable reversals as balanced integer-minor-unit postings.
- Implemented atomic financial write workflows with PostgreSQL transactions, deferred integrity constraints, account-balance snapshots, ordered row-level locking, overdraft validation, and client-scoped idempotency.
- Added read-only reconciliation for nine ledger-integrity categories, structured JSON request/transaction correlation, Prometheus metrics, API-key authentication, readiness checks, and safe error handling.
- Created unit, PostgreSQL integration, concurrency, property-based, and failure-injection coverage; verified a 202-test suite against a fresh disposable PostgreSQL cluster.
- Packaged the application in a multi-stage non-root Docker image and verified Compose migrations, health/readiness, account creation, deposit, and balanced transfer against disposable PostgreSQL.
- Added Locust workload scenarios and PostgreSQL query-plan analysis; documented that pool maximum 20 reduced throughput versus 10 in the measured local runs, retaining the evidence-supported default.

If space is tight, omit the last two bullets before overstating the local benchmark or treating this demonstration project as production-certified.

## Step 35 verification record

Executed on 2026-12-11:

- Full suite: **202 passed, 0 skipped**, one dependency deprecation warning (`starlette.testclient` references deprecated `anyio.abc.BlockingPortal`). The warning did not fail tests.
- Ruff lint: **passed** (`ruff check .`).
- Ruff format: **passed**, 78 files already formatted.
- Mypy: **passed**, no issues in 43 source files.
- Docker Compose configuration: **passed**.
- Docker image build: **passed**; runtime image user is `10001:10001`.
- Disposable Compose smoke test: migrations reached `0004_runtime_role`; health/readiness, two-account creation, deposit, and balanced transfer passed. Disposable resources were removed after the test.
- `git diff --check`: passed after the documentation change.

The PostgreSQL tests and deployment smoke test used disposable databases. The existing development database and its pre-existing volume were not used for writes or changed by Step 35.
