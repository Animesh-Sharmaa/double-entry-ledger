# Double-Entry Ledger Service

[![CI](https://github.com/Animesh-Sharmaa/double-entry-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/Animesh-Sharmaa/double-entry-ledger/actions/workflows/ci.yml)

A double-entry ledger backend service designed so that money is never created or lost, even under concurrent requests, retries, and failures.

> **Current Status:** Step 19 (Persistence Layer) — Psycopg connection pooling, transaction scopes, parameterized repositories, and ordered balance-row locking are implemented. PostgreSQL integration tests require a reachable database with migrations applied.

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
