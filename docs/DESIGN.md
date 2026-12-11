# System Design

This document describes the implementation at Alembic revision `0004_runtime_role`. It is based on the checked-in migrations and application code; proposed scaling work is explicitly marked as future work.

## System context

```mermaid
flowchart LR
    Customer[API client] -->|HTTPS / X-API-Key| Service[Ledger HTTP service]
    Operator[Operator] -->|migration / reconciliation commands| Service
    Service -->|Psycopg 3, parameterized SQL| PostgreSQL[(PostgreSQL 16)]
    Monitor[Prometheus-compatible scraper] -->|GET /metrics with API key| Service
    Service -->|JSON logs| LogSink[Container stdout / log collector]
```

The repository provides a single FastAPI process and a PostgreSQL database. Docker Compose is a single-host development/deployment example. No external payment network, message broker, UI, or identity provider is present.

## Layered components and responsibilities

```mermaid
flowchart TB
    subgraph API[app/api - transport and boundary]
      Routes[FastAPI routers and Pydantic schemas]
      Middleware[API-key, rate-limit, request lifecycle, correlation]
      ErrorMap[Safe error mapping]
    end
    subgraph Service[app/services - use cases]
      AccountSvc[Accounts]
      TransferSvc[Transfers]
      LedgerSvc[Deposits, withdrawals, reads]
      ReversalSvc[Reversals]
      ReconcileSvc[Reconciliation]
      IdemSvc[Idempotency]
    end
    Domain[app/domain - Money, entities, validation, domain errors]
    Persistence[app/db - Psycopg pool, transaction scope, handwritten repositories, reconciliation SQL]
    Schema[(PostgreSQL schema and migrations)]
    Routes --> Service
    Middleware --> Routes
    Routes --> ErrorMap
    Service --> Domain
    Service --> Persistence
    Persistence --> Schema
```

`app/domain` uses standard-library types and does not import the database or web framework. API request/response schemas stay in `app/api`; use cases and transaction orchestration stay in `app/services`; SQL and connection lifecycle stay in `app/db`. API routes translate validated HTTP requests and domain/service results. Database failures are mapped at the HTTP boundary into stable, safe error envelopes.

## Domain model and accounting rules

- **Account** identifies a customer or seeded system account, its three-letter currency code, status, and overdraft limit.
- **Transaction** groups one business operation: `deposit`, `withdrawal`, `transfer`, or `reversal`.
- **Entry** is one signed integer amount in minor units, associated with one account and transaction.
- **Balance snapshot** stores a current balance per account for bounded-time balance reads. It is updated in the same database transaction as new entries; the append-only entries are the audit history from which it can be recomputed.
- **Idempotency key** stores a client-scoped key, canonical request hash, and successful response for replay.

Each transaction has at least two non-zero entries. Entry amounts sum to zero per transaction. Deposits and withdrawals use a seeded `cash-in/out` system account; transfers post equal and opposite customer-account entries. The seeded system accounts are USD. The database accepts syntactically valid uppercase three-letter currencies, but services do not provide currency conversion or FX posting.

Amounts are integer minor units backed by signed PostgreSQL `BIGINT`; no floating-point currency arithmetic is used. The account balance check enforces `balance_minor >= -overdraft_limit_minor`. The account and balance rows also store and constrain the same overdraft limit. Service validation applies active-account, same-currency, positive-amount, and overdraft rules before posting.

## Database schema and integrity

The following ERD matches migrations `0001_create_ledger_schema` through `0004_runtime_role`:

```mermaid
erDiagram
    ACCOUNTS ||--|| ACCOUNT_BALANCES : snapshot
    ACCOUNTS ||--o{ ENTRIES : receives
    TRANSACTIONS ||--|{ ENTRIES : contains
    TRANSACTIONS o|--o| TRANSACTIONS : reverses
    IDEMPOTENCY_KEYS {
      bigint id PK
      text client_id
      text key
      text request_hash
      int response_status
      jsonb response_body
      timestamptz created_at
    }
    ACCOUNTS {
      uuid id PK
      text name
      char3 currency
      bigint overdraft_limit_minor
      text status
      boolean is_system
      timestamptz created_at
    }
    ACCOUNT_BALANCES {
      uuid account_id PK, FK
      bigint balance_minor
      bigint overdraft_limit_minor FK
      bigint version
      timestamptz updated_at
    }
    TRANSACTIONS {
      uuid id PK
      text type
      text client_id
      text idempotency_key
      uuid reverses_transaction_id FK
      text description
      jsonb metadata
      timestamptz created_at
    }
    ENTRIES {
      bigint id PK
      uuid transaction_id FK
      uuid account_id FK
      bigint amount_minor
      timestamptz created_at
    }
```

### Keys, checks, triggers, and indexes

| Table | Important database rules | Important indexes |
| --- | --- | --- |
| `accounts` | UUID primary key; non-empty trimmed name; uppercase three-letter currency; non-negative overdraft; status in `active`, `frozen`, `closed`; unique `(id, overdraft_limit_minor)` supports balance composite FK | Partial unique `(name, currency)` for system accounts; `idx_accounts_status` |
| `account_balances` | `account_id` primary key; composite FK to matching account and overdraft limit; non-negative limit/version; balance not below negative limit | Primary key on `account_id` |
| `transactions` | Type check; no self-reversal; reversal FK restricts delete; transactions cannot be updated/deleted by triggers and app role | Partial unique `(client_id, idempotency_key)` for populated legacy columns; partial unique `reverses_transaction_id`; `idx_transactions_created_at` |
| `entries` | BIGSERIAL primary key; transaction/account FKs restrict delete; amount non-zero; app role has insert/select but no update/delete; immutable trigger | `idx_entries_account_created_id (account_id, created_at, id)`; `idx_entries_transaction_id` |
| `idempotency_keys` | Unique `(client_id, key)`; deferred trigger requires stored response status and body before commit; bounded expiry cleanup is allowed to app role | Unique constraint index; `idx_idempotency_keys_created_at` |

Deferred constraint triggers on transactions and entries require at least two entries and zero sum at commit. Service code enforces same-currency entries for each operation; the SQL zero-sum trigger itself sums integer amounts and does not independently compare currencies. The app role cannot mutate or delete ledger headers/entries. A database owner remains privileged and can alter constraints/triggers, so operational database access must be restricted.

`ledger_app` is a non-login grant role. `ledger_runtime` is a restricted login provisioned by migration `0004`; the application pool rejects a `DATABASE_URL` whose username is not `ledger_runtime`. Alembic receives a separate administrative URL. Runtime privileges allow account/balance/idempotency operations plus insert/select ledger rows, but not ledger update/delete or schema creation.

## Transaction lifecycle and atomicity

`transaction_scope` checks out a pooled Psycopg connection and opens a transaction. On normal exit Psycopg commits; on any exception it rolls back and re-raises or maps pool/connection/timeouts to persistence errors. Returning from inside the context still exits through the commit path. Financial use cases make all related writes in one scope.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API and middleware
    participant S as TransferService
    participant P as Repositories / Psycopg
    participant D as PostgreSQL
    C->>A: POST /transfers + API key + idempotency key
    A->>A: Authenticate, validate, set request ID
    A->>S: Normalized transfer command
    S->>P: Begin transaction; claim or load idempotency key
    P->>D: INSERT ... ON CONFLICT key claim
    D-->>P: New claim or prior response
    S->>P: Lock source and destination balances sorted by account UUID
    P->>D: SELECT ... ORDER BY account_id FOR UPDATE
    D-->>P: Locked rows
    S->>S: Validate state, currency, amount, overdraft
    S->>P: Insert transaction and entries; update both balances
    S->>P: Store normalized success response against key
    P->>D: Deferred constraints and COMMIT
    D-->>P: Commit succeeds
    P-->>A: Saved response and transaction ID
    A-->>C: 201 + X-Request-ID
```

If any operation or deferred database constraint fails before commit, the whole write scope rolls back, including the idempotency claim and financial records. PostgreSQL's default isolation is used for write workflows together with explicit row locks. The application does not automatically retry financial writes: after connection loss a commit result can be uncertain, so clients should retry using the same idempotency key.

## Concurrency control and lock ordering

Transfer, deposit, withdrawal, and reversal flows lock every affected `account_balances` row with `SELECT ... WHERE account_id = ANY(...) ORDER BY account_id FOR UPDATE`. All writers request multiple account locks in ascending UUID order to avoid the common opposite-direction lock-order cycle. Business checks and balance updates occur while locks are held. PostgreSQL enforces configured session `lock_timeout` and `statement_timeout`; deadlocks and timeouts roll back and map to `503` responses.

Reversal eligibility is serialized separately with a transaction-scoped advisory lock based on the original transaction UUID; then affected balance rows are locked in account UUID order. A partial unique index on `transactions.reverses_transaction_id` is a second at-most-once guard. Contention on a hot account remains serialized by design.

## Idempotency

Transfers, deposits, withdrawals, and reversals require `Idempotency-Key`. The key is scoped to authenticated client ID. Middleware hashes configured secrets for constant-time comparison and stores only key digests in its in-memory key map. For idempotency, services hash the operation plus validated, normalized business fields as canonical JSON. A stored key with a different request hash returns `409`; an identical request returns the stored response. The claim, posting, and completed response are committed in the same transaction, and a unique key constraint serializes simultaneous same-key requests. No separately committed “in progress” marker exists.

Successful records expire after 24 hours from claim. `python -m app.maintenance` removes expired key and response rows in batches of 500 (skipping rows locked by other transactions). It never removes financial transactions or entries. Legacy nullable key columns remain on `transactions` for compatibility; current application replay behavior uses `idempotency_keys`.

## Reversals and reconciliation

A reversal is a new `reversal` transaction with opposite entries and a link to the original. Original headers and entries stay immutable. Only one full reversal is allowed; reversals of reversals are rejected. The service applies current active-account and overdraft rules, so if funds have been spent and the inverse would exceed the configured limit, the reversal is rejected rather than partially posted or granting temporary credit.

`ReconciliationService` and `GET /admin/reconciliation` run nine checks in one repeatable-read, read-only database transaction: per-currency global totals, per-transaction entry count/sum/currency, stored versus derived balances, entry references, missing balance rows, orphan balances, reversal references, reversal uniqueness, and exact reversal-entry matching. The CLI `python -m app.reconcile` exits 0 for consistent, 1 for findings, and 2 when it cannot complete due to database connectivity. Reconciliation reports but never repairs. A global scan can become expensive as ledger volume grows.

## Security and error handling

- Every HTTP route except `/health` and `/ready` requires one `X-API-Key`; use distinct client IDs and high-entropy keys. The default sliding-window quota is 100 requests per client per 60 seconds, held in process memory.
- API key digests are compared in constant time. Request bodies, API keys, connection strings, and credentials are excluded from logs and safe error responses. Request IDs accept a constrained character set or are replaced with generated UUIDs.
- SQL is handwritten and parameterized in persistence repositories. Runtime SQL does not use an ORM.
- The runtime PostgreSQL role has fewer grants than the migration/admin user. Environment configuration is external to the image.
- Error responses use `{"error":{"code":"...","message":"...","details":...}}`; internal SQL, stack traces, connection data, and submitted validation values are not returned.
- Lock timeout, statement timeout, deadlock, and connection failures become safe `503` responses. The API does not blindly retry financial commands.
- `GET /health` and `/ready` intentionally do not require API authentication so container probes can use them. Metrics, API docs, and OpenAPI are protected by the same API key middleware as business endpoints.

The limiter and metrics are per-process, not distributed. Production identity federation, global quota enforcement, TLS termination, secret rotation, encryption-at-rest policy, database backup/restore automation, and external log/metric retention are deployment responsibilities not implemented by this repository.

## Performance findings and trade-offs

The checked-in [Step 31 report](31-performance-report.md) records short local measurements on Windows 10, Python 3.12.6, 8 logical CPUs, Docker Engine 29.10.1, and PostgreSQL 16.16. Twenty-four Locust users ran one 10-second sample per workload/pool configuration against synthetic accounts on the same host. At pool max 10, measured throughput was 149.12 RPS for uniform transfers, 86.23 RPS for hot-account transfers, and 272.79 RPS for the mixed workload, with zero failures in those runs. Increasing pool max to 20 reduced all three throughput numbers and worsened hot-account p99 from 930 ms to 1,900 ms.

Those numbers are one small local sample, not a service-level objective or capacity guarantee. The report found existing account-history, transaction-entry, and balance-primary-key indexes served the examined plans; no index or financial behavior changes were justified. The synchronous Psycopg pool keeps transaction flow straightforward but consumes a worker thread per synchronous request. More connections can worsen contention. See report for full p50/p95/p99, pool samples, profile, query plans, and limitations.

## Limitations and future scaling

Current limitations include one PostgreSQL database and single service process per container; process-local rate limits and metrics; no distributed auth/session or API-key lifecycle service; USD-only seeded cash movements and no FX; full-table reconciliation work; 24-hour idempotency retention; no automatic retries; and no automated backup/restore controller. Docker Compose packages services but does not establish high availability or production security posture.

Possible future directions (not implemented):

- **Account-based sharding:** route an account and its postings to a shard. Cross-shard transfers would need a carefully specified coordination protocol; ordinary local SQL atomicity would no longer cover both accounts.
- **Partitioning entries:** partition by time or another key after evaluating unique-key, foreign-key, query, and retention implications. It requires a migration and maintenance plan, not just a table DDL change.
- **Asynchronous posting:** introduce explicit pending states and customer-visible consistency semantics. The current API posts synchronously and returns after commit.
- **Transactional outbox:** persist event intent in the same transaction as ledger writes, then publish asynchronously with deduplication. There is no current event publisher or outbox table.
- **Distributed rate limiting / telemetry:** move process-local state to a shared gateway or metrics backend if deploying multiple workers/replicas.

These are roadmap ideas only; the current implementation does not claim these capabilities.
