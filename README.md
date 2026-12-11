# Double-Entry Ledger Service

[![CI](https://github.com/Animesh-Sharmaa/double-entry-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/Animesh-Sharmaa/double-entry-ledger/actions/workflows/ci.yml)

A Python HTTP service for recording account movements as balanced, append-only ledger transactions. It uses PostgreSQL constraints and transactional service code to protect ledger integrity under concurrent writes, request retries, and failures. This repository is a learning and demonstration service; its local Docker deployment is not a claim of production certification or a payment-rail integration.

## What it does

- Opens customer accounts and reports their current stored balance.
- Posts transfers, deposits, and withdrawals as at least two signed entries whose amounts sum to zero.
- Updates stored balance snapshots in the same database transaction as the ledger posting.
- Serializes concurrent writers with ordered PostgreSQL row locks and enforces account overdraft limits.
- Supports request idempotency, full immutable reversals, keyset-paginated account history, and read-only reconciliation.
- Requires an API key for application endpoints except process health and database readiness.
- Emits structured JSON logs and Prometheus-format process metrics.

The ledger stores integer minor units (for example, 1250 means 12.50 in a two-decimal currency). The current seeded cash-in/out system account is USD, so deposits and withdrawals are available only for USD unless a system account is provisioned through an intentional schema/seed change. Account records accept three-letter uppercase currency codes, but this does not imply foreign-exchange or multi-currency movement support.

### Guarantees and scope

For writes made through this service and its restricted runtime database role, financial transactions, entries, balance snapshot updates, and successful idempotency responses are committed or rolled back together. PostgreSQL checks and deferred triggers enforce important row and transaction-entry invariants; services enforce operation eligibility and keep snapshots in sync. Reconciliation independently detects discrepancies. These mechanisms are not a substitute for restricting database-owner access: a privileged operator can bypass application-role protections.

There is no UI, customer identity system, external payment rail, multi-service architecture, asynchronous posting, account sharding, entry partitioning, or outbox. See [limitations and scaling](docs/DESIGN.md#limitations-and-future-scaling).

## Technology and architecture

- Python 3.12; FastAPI and Uvicorn.
- PostgreSQL 16; Psycopg 3 synchronous pool and handwritten parameterized SQL.
- Alembic migrations; Pydantic v2 settings and request schemas.
- Pytest, Hypothesis, Ruff, Mypy, and Locust.
- Multi-stage Docker image, Docker Compose, and GitHub Actions CI.

```mermaid
flowchart LR
    Client[HTTP client] -->|X-API-Key| API[FastAPI API and middleware]
    API --> Services[Service use cases]
    Services --> Domain[Domain rules and value objects]
    Services --> Persistence[Psycopg pool and SQL repositories]
    Persistence --> DB[(PostgreSQL)]
    API --> Metrics[JSON logs and Prometheus metrics]
    Persistence --> Metrics
    Ops[Operator] -->|migrations / reconciliation| DB
```

The code is split into `app/api` (HTTP schemas, routes, middleware), `app/services` (use-case orchestration), `app/domain` (framework- and database-independent financial rules), and `app/db` (Psycopg pool, SQL repositories, reconciliation SQL, and migrations). More detail and diagrams are in [DESIGN.md](docs/DESIGN.md).

## Start locally with Docker Compose

Prerequisites: Docker Engine with Compose v2, Python 3.12+ for local tooling, and GNU Make (or `mingw32-make` on Windows). A running API and PostgreSQL are supplied by Compose.

1. Create local configuration and replace every placeholder with unique values. Never commit `.env`.

   ```bash
   cp .env.example .env
   ```

   On PowerShell:

   ```powershell
   Copy-Item .env.example .env
   ```

   `DATABASE_URL` must use `ledger_runtime` and the same password as `LEDGER_RUNTIME_PASSWORD`. `MIGRATION_DATABASE_URL` uses the PostgreSQL admin account and is passed only to the one-shot migration container. URL-encode any non-URL-safe password characters. `API_KEYS` is one or more `client-id=key` pairs separated by semicolons; use a 32–128 character URL-safe random key. `.env.example` documents all settings and defaults.

2. Build and start services:

   ```bash
   docker compose up -d --build
   docker compose ps
   ```

   Compose waits for PostgreSQL health, runs one `alembic upgrade head` migration job, then starts the API after that job succeeds. The API container receives only the restricted runtime database URL. The database data is stored in the named `postgres_data` volume; normal `docker compose down` preserves it. Do not use `docker compose down --volumes` if you need to keep the data.

3. Check liveness/readiness and create an account:

   ```bash
   curl http://localhost:8000/health
   curl http://localhost:8000/ready
   curl -X POST http://localhost:8000/accounts \
     -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
     -d '{"name":"Primary wallet","currency":"USD","overdraft_limit_minor":0}'
   ```

   API endpoints other than `/health` and `/ready` require `X-API-Key`. Shell variable `API_KEY` should contain one configured key value (not the `client-id=` prefix). The application also exposes authenticated FastAPI docs at `/docs` and the generated schema at `/openapi.json`.

4. Stop services while preserving the database volume:

   ```bash
   docker compose down
   ```

Set `POSTGRES_PORT` and `API_PORT` in `.env` to change published host ports. Service-to-service connections continue to use `db:5432`. The runtime image uses a non-root UID, contains runtime dependencies only, and gets secrets at container runtime rather than from image build arguments. This Compose setup is a reproducible single-host deployment example, not a production operations platform.

## Configuration

Copy `.env.example` and configure values for the selected environment. The application reads these settings (`POSTGRES_*` are consumed by the database container/Compose):

| Variable | Purpose / default |
| --- | --- |
| `APP_NAME`, `APP_ENV`, `LOG_LEVEL` | Service title, environment label, and logging threshold (`double-entry-ledger`, `development`, `INFO`) |
| `DATABASE_URL` | Required application connection using `ledger_runtime` |
| `MIGRATION_DATABASE_URL` | Administrative connection used by Alembic; keep out of API runtime |
| `API_KEYS` | Semicolon-separated `client-id=key` values; no default key |
| `API_KEY_MIN_LENGTH`, `API_KEY_MAX_LENGTH` | Accepted key length bounds (32 and 128) |
| `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_SECONDS` | In-memory per-process sliding window (100 / 60) |
| `MAX_REQUEST_BODY_BYTES` | Request body cap (65,536) |
| `MAX_TRANSACTION_AMOUNT_MINOR` | Positive financial request cap (1,000,000,000,000) |
| `MAX_ACCOUNT_NAME_LENGTH`, `MAX_DESCRIPTION_LENGTH` | Text input limits (120 / 500) |
| `MAX_PAGE_SIZE` | Maximum history page size (100) |
| `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT_SECONDS` | Psycopg pool sizing and checkout timeout (2 / 10 / 5 seconds) |
| `DB_LOCK_TIMEOUT_MS`, `DB_STATEMENT_TIMEOUT_MS` | PostgreSQL session lock and statement limits (2,000 / 10,000 ms) |
| `APP_SHUTDOWN_TIMEOUT_SECONDS` | HTTP drain and pool shutdown budget (10 seconds) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | PostgreSQL container bootstrap configuration |
| `LEDGER_RUNTIME_PASSWORD` | Password Alembic provisions for the restricted runtime role |
| `POSTGRES_HOST`, `POSTGRES_PORT` | Host-side local PostgreSQL endpoint in `.env.example` |
| `API_PORT` | Compose-published API host port (default 8000) |

The sample credentials are placeholders only. Generate distinct secrets for administrator, runtime, and API credentials. Do not put credentials in shell history, commits, image layers, or support logs.

## Database migrations

From a configured local Python environment, apply migrations with:

```bash
make migrate
```

This runs `python -m alembic upgrade head` using `MIGRATION_DATABASE_URL`. In Compose, the `migrate` service performs the same migration before API startup; do not run a second migration process concurrently during startup. Latest repository revision is `0004_runtime_role` (the Alembic head). Migrations define tables, constraints, triggers, system accounts, restricted roles, idempotency retention, and the runtime login. See [schema and constraints](docs/DESIGN.md#database-schema-and-integrity).

## API quick reference

| Method and path | Purpose |
| --- | --- |
| `POST /accounts` | Create a customer account |
| `GET /accounts/{account_id}` | Read account details |
| `GET /accounts/{account_id}/balance` | Read stored balance in minor units |
| `POST /transfers` | Atomic transfer between active same-currency accounts |
| `POST /deposits`, `POST /withdrawals` | Post cash movement against the USD system account |
| `GET /transactions/{transaction_id}` | Read transaction and entries |
| `POST /transactions/{transaction_id}/reverse` | Create one full reversal |
| `GET /accounts/{account_id}/entries` | Read filtered, cursor-paginated account history |
| `GET /admin/reconciliation` | Run read-only ledger integrity checks |
| `GET /health`, `GET /ready` | Public process liveness and database readiness |
| `GET /metrics` | Authenticated Prometheus exposition |

Financial amounts are integer minor units, not decimal currency strings. Financial write routes require an `Idempotency-Key`. For example:

```bash
curl -X POST http://localhost:8000/transfers \
  -H "X-API-Key: $API_KEY" -H "Idempotency-Key: transfer-invoice-42" \
  -H "Content-Type: application/json" \
  -d '{"source_account_id":"7e2fe6b4-e7d5-4c38-a3e0-7f2b66a0fd52","destination_account_id":"b35ea1a7-65cc-4c07-adfb-2c736bfb3a51","amount_minor":1250,"description":"Invoice 42"}'
```

The response contains the transaction ID and two signed entries: `-1250` on the source and `+1250` on the destination. Repeating the same key and normalized request replays the saved response; reusing it with different request content returns `409`. See [API reference and examples](docs/API.md) and the [generated OpenAPI JSON](docs/openapi.json). Authentication is implemented by middleware and is described in API.md; it is not currently declared as a security scheme in the generated OpenAPI document.

## Health, logs, and metrics

- `GET /health` is public process liveness and does not query PostgreSQL.
- `GET /ready` is public and checks PostgreSQL; it returns `503` if the pool is unavailable.
- `X-Request-ID` is accepted when safe, otherwise a UUID is generated; the same value is returned in the response header and included in request logs.
- Logs are single-line structured JSON and omit API keys, request bodies, passwords, and database URLs.
- `GET /metrics` is authenticated and returns Prometheus text with HTTP counts and latency, transfer outcomes, pool state, and measured database lock-wait histograms. Metrics are in-memory per process and reset on restart.

Inspect metrics with:

```bash
curl -H "X-API-Key: $API_KEY" http://localhost:8000/metrics
```

## Testing and quality checks

Install development dependencies in an isolated virtual environment:

```bash
python -m venv .venv
python -m pip install -e ".[dev]"
```

Configure the PostgreSQL service and both database URLs, apply migrations, then run:

```bash
make migrate
make test
make lint
make format-check
make typecheck
```

`make test` runs unit, PostgreSQL integration, and concurrency tests. Integration tests require the configured PostgreSQL service and the role/database prerequisites documented in [the advanced testing strategy](docs/30-advanced-testing.md). GitHub Actions provides a separate ephemeral PostgreSQL service and runs migrations, the full tests, Ruff, Mypy, Compose validation, and Docker image build. `make check` combines lint, format check, typecheck, and tests.

## Performance testing

With development dependencies installed and the PostgreSQL host/roles configured, run the isolated Locust workloads:

```powershell
$env:LEDGER_PERF_DURATION_SECONDS = "15"
$env:LEDGER_PERF_USERS = "24"
python -m scripts.run_performance
```

The runner provisions disposable databases, seeds synthetic accounts through ledger operations, and tests uniform transfers, hot-account contention, and mixed reads/writes. It reports RPS, request count, p50/p95/p99 latency, errors, pool samples, a `cProfile` sample, and `EXPLAIN ANALYZE` plans. It does not target the persistent `ledger` database. The measured local comparison found that pool max 20 reduced throughput versus max 10 in all three tested workload scenarios. See the full environment, measurements, and limitations in [docs/31-performance-report.md](docs/31-performance-report.md); the short local runs are not production capacity guarantees.

## Operations and design

The [operations runbook](docs/operations-runbook.md) covers startup, migrations, reconciliation, observability, backups, recovery, and troubleshooting. [DESIGN.md](docs/DESIGN.md) records the domain model, transaction and locking flow, schema, security choices, known trade-offs, and proposed future scaling directions.

For a project retrospective, implementation review, architecture walkthrough, interview Q&A, and evidence-based resume bullets, see [Step 35 preparation](docs/35-retrospective-interview-preparation.md).
