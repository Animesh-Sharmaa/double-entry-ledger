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

## Idempotency

`POST /transfers`, `POST /deposits`, `POST /withdrawals`, and `POST /transactions/{transaction_id}/reverse` require an `Idempotency-Key` header containing 1–255 ASCII letters, digits, dots, underscores, colons, or hyphens. Without authentication or client identities, keys share one service-wide scope. The key, SHA-256 request hash, HTTP status, and JSON response body live in `idempotency_keys`; this dedicated table is authoritative. The older nullable key columns on `transactions` remain for compatibility and are no longer read or written by application code.

The hash uses the validated operation name and Pydantic-normalized business fields serialized as compact JSON with sorted keys and null fields omitted. Equivalent validated payloads therefore hash the same regardless of input JSON key order. A live key with a different hash returns `409`. Key claims, financial writes, and the completed replay response commit in the same transaction. PostgreSQL uniqueness serializes simultaneous requests using a key; no separately committed in-progress marker exists.

Keys are retained for 24 hours from the latest successful claim. After that window, the same key is treated as new and may execute the financial operation again. Schedule `python -m app.maintenance` at least daily to remove expired key/response records in bounded batches; cleanup skips locked rows and never deletes financial transactions or entries. The Alembic retention migration adds a creation-time index, permits the cleanup role to delete only idempotency records, and checks at commit that newly claimed keys have a complete response. It does not remove existing financial data.

## Reversals

`POST /transactions/{transaction_id}/reverse` requires the same `Idempotency-Key` header as other financial write endpoints and accepts an optional `description`. It reverses deposits, withdrawals, and transfers by inserting a new `reversal` transaction linked through `reverses_transaction_id`, with the exact opposite amount for every original entry. The original transaction and entries remain immutable. Reversals cannot themselves be reversed. A missing transaction returns `404`; an already reversed transaction returns `409`.

The original transaction row is locked while reversal eligibility is checked. The service then locks all affected balance rows in ascending account UUID order before inserting reversal entries and updating balances in one database transaction. The existing partial unique index on `transactions.reverses_transaction_id` is the database-level at-most-once guard; no migration is required. Reversal requests use the existing idempotency store, so the same key and request replay the original reversal response.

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

2. (Optional, for local development outside Docker) Create a virtual environment and install dependencies:

   ```bash
   python -m venv .venv
   # Linux/macOS:
   source .venv/bin/activate
   # Windows (PowerShell):
   .\.venv\Scripts\Activate.ps1

   pip install -e ".[dev]"
   ```

3. (Optional) Install pre-commit hooks:

   ```bash
   pre-commit install
   ```

## Starting the Project

Build and start PostgreSQL and the FastAPI service with Docker Compose:

```bash
make up
```

Verify the service and database connectivity:

```bash
curl http://localhost:8000/health
```

Expected response (`200 OK`):

```json
{"status":"ok","database":"ok"}
```

Apply the database schema before using the account endpoints:

```bash
make migrate
```

Stop the services:

```bash
make down
```

## Makefile Commands

| Command | Description |
| :--- | :--- |
| `make up` | Build and start PostgreSQL and API containers in detached mode |
| `make down` | Stop and remove Docker Compose containers |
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
