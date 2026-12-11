# Double-Entry Ledger Service

[![CI](https://github.com/Animesh-Sharmaa/double-entry-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/Animesh-Sharmaa/double-entry-ledger/actions/workflows/ci.yml)

A double-entry ledger backend service designed so that money is never created or lost, even under concurrent requests, retries, and failures.

> **Current Status:** Step 27 (Error Handling and Resilience) — Consistent safe errors and bounded request draining.

## Technology Stack

- **Language:** Python 3.12+
- **API Framework:** FastAPI + Uvicorn
- **Database:** PostgreSQL 16
- **Database Driver:** Psycopg 3 (`psycopg` + `psycopg-pool`, synchronous)
- **Validation & Config:** Pydantic v2 + `pydantic-settings`
- **Testing:** Pytest
- **Code Quality:** Ruff (lint & format), mypy (strict type checking), pre-commit
- **Containerization:** Docker & Docker Compose

## Project Structure

```text
.
├── app/
│   ├── api/            # FastAPI routers and Pydantic schemas
│   ├── domain/         # Pure domain logic (no DB/framework imports)
│   ├── services/       # Service orchestration layer
│   ├── db/             # Connection pool, repositories, migrations/
│   ├── config.py       # Environment-based settings
│   └── main.py         # FastAPI app factory & lifespan
├── tests/
│   ├── unit/
│   ├── integration/
│   └── concurrency/
├── scripts/            # Utility and operational scripts
├── docs/               # Architecture and design documentation
├── Dockerfile
├── docker-compose.yml
├── Makefile
├── pyproject.toml
├── .env.example
└── .pre-commit-config.yaml
```

## Persistence Layer

Application SQL lives in `app/db/`. Repositories accept an existing Psycopg connection so a service can coordinate multiple reads and writes inside one `transaction_scope`. Successful scopes commit; exceptions roll back and are re-raised. The account-balance repository locks requested rows in account UUID order, so callers using the same rows in opposite directions acquire locks consistently.

The persistence layer covers accounts, balance snapshots, transactions, entries, and idempotency-key records. It does not implement transfer orchestration or idempotency replay policy.

## Accounts API

After applying migrations, the API supports:

- `POST /accounts` — create an active customer account and initialize its stored balance to zero.
- `GET /accounts/{account_id}` — retrieve account details.
- `GET /accounts/{account_id}/balance` — retrieve its stored balance in integer minor units.

Example request:

```json
{
  "name": "Primary wallet",
  "currency": "USD",
  "overdraft_limit_minor": 0
}
```

Account creation returns `201 Created`. Unknown account IDs return `404`; invalid inputs return `422`; conflicting account IDs return `409`.

## Transfers API

`POST /transfers` moves a positive integer amount in minor units between two distinct active accounts of the same currency. The source must remain within its configured overdraft limit. The response includes the transaction ID and both signed ledger entries. A transfer and its balance updates commit together; an error rolls the entire operation back.

Example request:

```json
{
  "source_account_id": "7e2fe6b4-e7d5-4c38-a3e0-7f2b66a0fd52",
  "destination_account_id": "b35ea1a7-65cc-4c07-adfb-2c736bfb3a51",
  "amount_minor": 1250,
  "description": "Invoice 42"
}
```

Successful transfers return `201 Created`. Unknown accounts return `404`; invalid transfers, including insufficient funds, return `422`.

## Deposits, Withdrawals, and Ledger Reads

- `POST /deposits` credits an active account and posts the matching debit to the existing `cash-in/out` system account.
- `POST /withdrawals` debits an active account within its overdraft limit and posts the matching credit to `cash-in/out`.
- `POST /transactions/{transaction_id}/reverse` creates a full reversal with opposite entries and an immutable link to the original transaction.
- `GET /transactions/{transaction_id}` returns the transaction and its ledger entries.
- `GET /accounts/{account_id}/entries` returns account history in descending `(created_at, id)` order with keyset pagination.

Movement requests contain `account_id`, positive `amount_minor`, and an optional `description`. Each successful movement and both balance updates commit in one transaction scope. The seeded `cash-in/out` account currently supports USD; movements in another currency return `422` until a corresponding system account is provisioned through the existing seed/schema policy.

Entry history accepts `limit` from 1 to 100 (default 50), an opaque `cursor`, `from_date` (inclusive), `to_date` (exclusive), and `transaction_type` (`deposit`, `withdrawal`, `transfer`, or `reversal`). Dates must include a timezone and `from_date` must precede `to_date`. Malformed cursors and invalid filters return `422`; an unknown account returns `404`.

## Concurrency and Database Timeouts

Transfers, deposits, and withdrawals lock all affected `account_balances` rows with `SELECT ... FOR UPDATE` in ascending account UUID order. Each operation validates and updates balances while holding those locks, then commits the transaction header, entries, and balance changes together. PostgreSQL enforces configurable `DB_LOCK_TIMEOUT_MS` (default 2000) and `DB_STATEMENT_TIMEOUT_MS` (default 10000). Lock timeouts, statement timeouts, and detected deadlocks preserve their SQLSTATE in persistence errors and return `503` after rollback.

## Error Handling and Resilience

All API failures use the same JSON envelope: `{"error":{"code":"...","message":"...","details":...}}`. Validation failures return `422` with field locations and validation rule codes; submitted values and Pydantic input/context data are omitted. Domain input and eligibility errors return `422`, missing resources `404`, conflicts `409`, transient database availability and concurrency failures `503`, and unexpected or integrity failures `500`. Codes such as `request_validation_error`, `insufficient_funds`, `database_unavailable`, `database_lock_timeout`, `database_statement_timeout`, `database_deadlock`, and `internal_error` are stable client-facing identifiers. Server-side failures are logged with the error code, exception type and traceback; request bodies and query strings are not logged. Responses never contain database exceptions, SQL, connection strings, or stack traces.

Database operations fail fast. The application does not automatically retry financial writes: a timeout or lost connection can make a commit outcome uncertain, so blind retries could duplicate work. Financial write endpoints require `Idempotency-Key`; callers retrying after a `503` must reuse the same key and identical request. Account creation has no idempotency mechanism, so callers should resolve an uncertain result before resubmitting it. Psycopg connection failures and pool exhaustion map to `503`; lock timeout, statement timeout, and deadlock SQLSTATEs remain distinct error codes. Transaction scopes roll back on failures. No partial ledger transaction, entries, balance update, or incomplete idempotency claim is committed.

During graceful shutdown, middleware refuses new HTTP requests with a structured `503` and waits for accepted requests to finish for up to `APP_SHUTDOWN_TIMEOUT_SECONDS` (default 10 seconds). The application then closes the Psycopg pool within the remaining shutdown budget. Psycopg leaves checked-out connections open until returned; a connection is never forcibly closed while its transaction is using it. If a request exceeds the drain deadline, shutdown proceeds and the pool closes that connection only after it is returned. The ASGI server is responsible for stopping new socket accepts and applying its own graceful-shutdown deadline.

## API Security

Every route except `GET /health` and `GET /ready` requires one `X-API-Key` header. Configure keys as semicolon-separated `client-id=key` pairs in `API_KEYS`; client IDs contain 1–64 letters, digits, dots, underscores, or hyphens, and keys contain 32–128 URL-safe characters. Keep keys in `.env` or a secret manager, rotate by temporarily configuring old and new keys together, then remove the old key. A client ID named `legacy` retains access to pre-Step-28 service-wide idempotency records; other clients have separate idempotency scopes. Invalid or missing credentials return `401`. Authentication compares SHA-256 digests in constant time and never logs submitted keys.

The default per-client limit is 100 requests per 60 seconds (`RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_SECONDS`); rejected requests return `429` with `Retry-After`. This is a conservative starting quota for a single-instance API and should be tuned to expected client throughput. The limiter is in memory and applies per API process. Deployments with multiple workers or replicas need a shared gateway or distributed limiter to enforce one global quota. The 65,536-byte body ceiling is sufficient for these compact JSON commands while bounding memory use. The default `MAX_TRANSACTION_AMOUNT_MINOR` of 1,000,000,000,000 (10 billion major currency units at two decimal places) is far below the signed PostgreSQL `BIGINT` limit but accommodates high-value transfers; deployments should lower it to business policy or raise it deliberately. `MAX_ACCOUNT_NAME_LENGTH=120` and `MAX_DESCRIPTION_LENGTH=500` cap stored user text while retaining the existing description size; `MAX_PAGE_SIZE=100` bounds query work. API keys use configurable `API_KEY_MIN_LENGTH=32` and `API_KEY_MAX_LENGTH=128` to require high-entropy tokens while allowing rotation formats.

The application connects only as `ledger_runtime`, a login role created by Alembic from the password in the runtime `DATABASE_URL`. It inherits the restricted `ledger_app` grants and has no superuser, database-creation, or role-creation attributes. Set `MIGRATION_DATABASE_URL` to a separate administrative connection for `make migrate`; that variable is never passed into the API container. The runtime pool rejects any `DATABASE_URL` that does not identify `ledger_runtime`. Keep both URLs and all passwords out of source control.

## Idempotency

`POST /transfers`, `POST /deposits`, `POST /withdrawals`, and `POST /transactions/{transaction_id}/reverse` require an `Idempotency-Key` header containing 1–255 ASCII letters, digits, dots, underscores, colons, or hyphens. Keys are scoped to the authenticated API client, while the explicitly configured `legacy` client maps to the prior service-wide scope. The key, SHA-256 request hash, HTTP status, and JSON response body live in `idempotency_keys`; this dedicated table is authoritative. The older nullable key columns on `transactions` remain for compatibility and are no longer read or written by application code.

The hash uses the validated operation name and Pydantic-normalized business fields serialized as compact JSON with sorted keys and null fields omitted. Equivalent validated payloads therefore hash the same regardless of input JSON key order. A live key with a different hash returns `409`. Key claims, financial writes, and the completed replay response commit in the same transaction. PostgreSQL uniqueness serializes simultaneous requests using a key; no separately committed in-progress marker exists.

Keys are retained for 24 hours from the latest successful claim. After that window, the same key is treated as new and may execute the financial operation again. Schedule `python -m app.maintenance` at least daily to remove expired key/response records in bounded batches; cleanup skips locked rows and never deletes financial transactions or entries. The Alembic retention migration adds a creation-time index, permits the cleanup role to delete only idempotency records, and checks at commit that newly claimed keys have a complete response. It does not remove existing financial data.

## Reversals

`POST /transactions/{transaction_id}/reverse` requires the same `Idempotency-Key` header as other financial write endpoints and accepts an optional `description`. It reverses deposits, withdrawals, and transfers by inserting a new `reversal` transaction linked through `reverses_transaction_id`, with the exact opposite amount for every original entry. The original transaction and entries remain immutable. Reversals cannot themselves be reversed. A missing transaction returns `404`; an already reversed transaction returns `409`.

Reversal eligibility is serialized with a transaction-scoped advisory lock keyed from the original transaction UUID, so the runtime role does not need `UPDATE` privilege on immutable transaction rows. The service then locks all affected balance rows in ascending account UUID order before inserting reversal entries and updating balances in one database transaction. The existing partial unique index on `transactions.reverses_transaction_id` remains the database-level at-most-once guard. Reversal requests use the existing idempotency store, so the same key and request replay the original reversal response.

Reversals follow normal account rules: every affected account must be active, and each debit must remain within that account's configured overdraft limit. If spent counterparty funds would make a reversal exceed the limit, the complete reversal is rejected with `422`; the service does not grant extra overdraft or post partial reversal entries.

## Reconciliation

`GET /admin/reconciliation` and `python -m app.reconcile` run the same read-only reconciliation service. The report checks per-currency global totals, transaction entry counts, sums and single-currency membership, stored versus calculated account balances, missing or orphan references and balance rows, reversal links and at-most-once relationships, and whether reversal entries exactly negate the original entries. The API returns `consistent` or `inconsistent`, per-check pass/fail results, counts, and discrepancy identifiers with relevant stored/calculated values. No reconciliation path changes accounts, balances, transactions, or entries.

The CLI exits `0` when the ledger is consistent, `1` when discrepancies are found, and `2` when the check cannot complete because of a database/connection failure. Each run uses a repeatable-read, read-only PostgreSQL snapshot so all checks examine the same point in time. Queries aggregate in PostgreSQL and use the existing transaction and account entry indexes; global checks necessarily scan ledger data, and discrepancies are returned in full rather than silently truncated. Run large reconciliations during a suitable low-traffic period; a separate replica or incremental strategy may be appropriate as the ledger grows.

## Prerequisites

- Python 3.12+
- Docker & Docker Compose
- GNU Make (or `mingw32-make` on Windows)

## Environment Setup

1. Copy the example environment file:

   ```bash
   cp .env.example .env
   ```

2. Replace every `REPLACE_WITH_...` value with a distinct random secret before starting the services. `DATABASE_URL` must use the `ledger_runtime` username and match `LEDGER_RUNTIME_PASSWORD`; `MIGRATION_DATABASE_URL` must use the PostgreSQL administrative account. URL-encode passwords embedded in either connection URL; a URL-safe random password such as `secrets.token_urlsafe(32)` needs no encoding. The migration provisions `ledger_runtime` from the password in `DATABASE_URL`. Do not pass the administrative URL to the API.

3. (Optional, for local development outside Docker) Create a virtual environment and install dependencies:

   ```bash
   python -m venv .venv
   # Linux/macOS:
   source .venv/bin/activate
   # Windows (PowerShell):
   .\.venv\Scripts\Activate.ps1

   pip install -e ".[dev]"
   ```

4. (Optional) Install pre-commit hooks:

   ```bash
   pre-commit install
   ```

## Starting the Project

Build and start PostgreSQL, run one migration job, and then start the FastAPI service:

```bash
docker compose up -d --build
docker compose ps
```

If the host ports in `.env` are already in use, set `POSTGRES_PORT` and/or `API_PORT` there to
available ports before starting Compose. The API and migration job connect to PostgreSQL over the
Compose network using the `db` service name, so changing the published host port does not change
their database URL.

The API waits for PostgreSQL health and successful completion of the one-shot `migrate` service.
That single service applies Alembic migrations before the API starts; the API does not run a
migration process. The administrative `MIGRATION_DATABASE_URL` is supplied only to the migration
container. The API receives only the restricted `ledger_runtime` URL. Do not run `make migrate`
concurrently with Compose startup.

The multi-stage runtime image contains application dependencies without development tools and
runs as UID 10001 (`ledger`). Secrets and environment-specific values are injected at runtime and
are not Docker build arguments or image contents. The image health check probes `/health` for
process liveness, while Compose checks `/ready` for database readiness. Compose allows 25 seconds
for graceful shutdown, covering the API's in-flight request drain.

Verify the service and database connectivity:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/ready
```

`/health` is a liveness check for the API process and does not depend on PostgreSQL. `/ready` checks the configured runtime database pool and returns `503` while PostgreSQL is unavailable.

Expected responses (`200 OK`):

```json
{"status":"ok"}
{"status":"ready","database":"ok"}
```

Inspect the applied migration revision without exposing credentials:

```bash
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT version_num FROM alembic_version"'
```

To build only the production image:

```bash
docker build --tag double-entry-ledger:local .
```

The Docker build context excludes environment files, database files, Git metadata, tests, caches,
and benchmark tooling. Do not pass credentials through Docker build arguments. Provide them through
the runtime environment, `.env`, or a secret manager. For password values used to construct
PostgreSQL URLs in Compose, use URL-safe random strings (for example, `secrets.token_urlsafe(32)`).

Restart the API without changing the PostgreSQL volume:

```bash
docker compose restart api
curl http://localhost:8000/ready
```

`docker compose down` stops the services and preserves `postgres_data`. Avoid `docker compose down
--volumes` when you need to keep the development database.

## Observability

Application logs are single-line JSON records with a UTC timestamp, level, event, logger, and safe message. HTTP completion and financial-operation records carry `request_id`; financial-operation logs and successful financial responses identify the committed transaction. Send an `X-Request-ID` containing 1–128 ASCII letters, digits, `.`, `_`, `:`, or `-` to correlate a request; invalid or duplicate values are replaced with a generated UUID. The response always includes `X-Request-ID`. Request bodies, API keys, passwords, and database URLs are not logged.

`GET /metrics` returns Prometheus text exposition (protected by the same `X-API-Key` authentication as other application endpoints). It exposes `http_requests_total` split by method, route template, and status; `http_requests_success_total` and `http_requests_failure_total`; `http_request_duration_seconds`; `ledger_transfers_total` split by result; `ledger_db_lock_wait_seconds`; `ledger_db_pool_connections` split by used, idle, and maximum; and `ledger_db_pool_requests_waiting`. Routes use FastAPI templates so account IDs and other path values do not become metric labels. Metrics are process-local and reset when the service restarts.

Inspect the endpoint locally with a configured API key:

```bash
curl -H "X-API-Key: $API_KEY" http://localhost:8000/metrics
```

Use `/health` for process liveness and `/ready` for database readiness in container or orchestrator probes. A `200` from `/health` does not guarantee the database is ready; `/ready` returns `503` when the pool is missing or cannot execute its connectivity check. Both endpoints return safe status only and disclose no connection details.

Stop the services:

```bash
make down
```

## Makefile Commands

| Command | Description |
| :--- | :--- |
| `make up` | Build and start PostgreSQL, the one-shot migration, and API containers |
| `make down` | Stop and remove containers while retaining the PostgreSQL volume |
| `make ps` | Show status of Docker Compose services |
| `make logs` | Tail Docker Compose logs |
| `make test` | Run the Pytest suite |
| `make lint` | Run Ruff linter |
| `make format` | Format code with Ruff |
| `make format-check` | Check code formatting without modifying files |
| `make typecheck` | Run mypy strict type checking |
| `make check` | Run lint, format-check, typecheck, and tests |

## Running Tests and Quality Checks

```bash
make migrate
make lint
make format-check
make typecheck
make test
```

Or run all checks together:

```bash
make check
```

## Advanced Testing (Step 30)

Hypothesis property sequences, transfer failure injection, backend interruption/recovery, and
negative locking/constraint proofs run against disposable PostgreSQL databases. The suite reports
coverage findings and maps each financial invariant to tests in
[`docs/30-advanced-testing.md`](docs/30-advanced-testing.md). Run the full suite with `make test`;
the Step 30-specific PostgreSQL scenarios can be run with
`pytest tests/integration/test_advanced_testing.py` after configuring PostgreSQL and applying the
project migrations. Those scenarios create and drop only databases with a `ledger_step30_` prefix.

## Performance Engineering (Step 31)

The repeatable Locust suite in [`locustfile.py`](locustfile.py) includes uniform transfers,
hot-account transfers, and a mixed workload of transfers, balance reads, account history, and
transaction reads. The runner starts an isolated API process, creates a fresh temporary PostgreSQL
database for each case, funds synthetic accounts through normal ledger deposits, and removes only
those temporary databases afterward. It compares pool maximums of 10 and 20 and captures request
throughput, p50/p95/p99 latency, errors, and sampled pool wait/usage. It also profiles service calls
with Python's built-in `cProfile` and runs `EXPLAIN (ANALYZE, BUFFERS)` on account history,
transaction entries, and ordered balance locks.

Install the development dependencies, ensure the project's PostgreSQL container is reachable on
port 5433 with its configured migration and runtime roles, then run:

```powershell
$env:LEDGER_PERF_DURATION_SECONDS = "15"
$env:LEDGER_PERF_USERS = "24"
python -m scripts.run_performance
```

The command prints JSON measurements and does not use or reset the persistent `ledger` database.
Details of the measured environment, results, query plans, and pool-sizing decision are in
[`docs/31-performance-report.md`](docs/31-performance-report.md).

## CI

GitHub Actions applies migrations to a disposable PostgreSQL 16 service, runs the complete
PostgreSQL-backed test suite, Ruff lint and formatting, and Mypy, validates Compose configuration,
and builds the production runtime image. CI's test credentials are used only by its ephemeral
service and are not included in source images.
