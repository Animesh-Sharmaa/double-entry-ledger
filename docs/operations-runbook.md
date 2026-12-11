# Operations Runbook

This runbook covers the repository's Docker Compose deployment and the included PostgreSQL maintenance commands. Compose is a single-host setup; it does not configure high availability, scheduled jobs, remote backups, or a production monitoring platform.

## Start, stop, and inspect

1. Copy `.env.example` to `.env` and replace all placeholder values with distinct credentials. Keep `.env` outside Git.
2. Start the stack:

   ```bash
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail=100 db migrate api
   ```

   Compose waits for PostgreSQL health, runs the one-shot migration service, and starts the API only after migration exits successfully. The API uses `ledger_runtime`; the migration container alone receives `MIGRATION_DATABASE_URL`.

3. Probe the service:

   ```bash
   curl -i http://localhost:8000/health
   curl -i http://localhost:8000/ready
   ```

   `/health` is process liveness and does not require PostgreSQL. `/ready` performs a database connectivity query and returns `503` when the pool is absent or PostgreSQL is unreachable. Both are public and return no credentials/details.

4. Inspect protected application endpoints with a configured key:

   ```bash
   curl -H "X-API-Key: $API_KEY" http://localhost:8000/metrics
   curl -H "X-API-Key: $API_KEY" http://localhost:8000/admin/reconciliation
   ```

5. Stop containers without removing the data volume:

   ```bash
   docker compose down
   ```

   Ordinary `down` preserves named volume `postgres_data`. Do not use `docker compose down --volumes` where this data must remain. `docker compose restart api` does not run migrations again; Compose startup dependency gating is applied when creating/recreating services.

## Migrations

Compose applies migrations in the one-shot `migrate` service before API startup. Check its result and current revision:

```bash
docker compose ps -a migrate
docker compose logs migrate
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT version_num FROM alembic_version"'
```

Expected current revision in this checkout: `0004_runtime_role`. Do not run a second migration process at the same time as Compose startup. For a local Python environment, with `.env` loaded and the migration URL configured, `make migrate` runs `python -m alembic upgrade head`. Migration credentials are administrative; never give them to the API process.

If migration fails, preserve the database, capture the migration logs and revision, check environment URLs/role privileges, and resolve the underlying issue before restarting deployment. Do not downgrade or edit migration history as a quick recovery step.

## Reconciliation and financial mismatch response

Run the read-only CLI against the configured runtime database:

```bash
python -m app.reconcile
```

The command prints the overall status, each check, and discrepancy details. Exit codes: `0` consistent, `1` completed with discrepancies, `2` database/connection failure. The protected API equivalent is `GET /admin/reconciliation`. Reconciliation uses a repeatable-read, read-only snapshot and never repairs data.

If a mismatch is reported:

1. Preserve the full output, timestamp, software revision, and current Alembic revision.
2. Do not manually change balances, entries, or transactions and do not repeatedly rerun a repair-like write.
3. Check all nine check names and identify affected records using a read-only database session. Confirm whether a test fixture or privileged maintenance path wrote state outside normal ledger services.
4. Preserve a database backup before any remediation investigation. Escalate unresolved production-like data differences to the database/accounting owner; no automatic repair workflow is implemented.
5. If a valid correcting business operation is appropriate, use the supported reversal endpoint only when its current eligibility and overdraft rules allow it. A reversal is a new immutable transaction, not an in-place repair.

Global totals and derived balance checks scan ledger history, so run large audits during an appropriate traffic window or on a separately managed replica after validating snapshot/replication needs. This repository does not implement incremental reconciliation.

## Logs and metrics

The application writes single-line JSON records to stdout. Important fields include timestamp, level, event name, request ID, route/method/status/duration, and transaction ID on relevant financial-operation requests. API keys, passwords, database URLs, request bodies, and query strings are not logged. Configure container log retention externally; no remote log aggregation or retention policy is bundled.

`GET /metrics` requires an API key and emits Prometheus text. Current families include HTTP request totals by method/route/status, success/failure totals, request latency histogram, transfer outcomes, pool used/idle/max gauges, waiting pool requests, and database lock-wait histograms. Metrics and rate-limit state are process-local and reset when the service restarts. Route-template labels avoid using raw IDs as metric labels. Scrape only over a trusted network and protect the API key.

## Idempotency maintenance

Successful idempotency responses are retained for 24 hours. Run one cleanup pass daily or more often if key volume requires it:

```bash
python -m app.maintenance
```

The command removes expired idempotency rows in independently committed batches of up to 500 and prints a deleted-record count. It does not delete financial transactions or entries. This repository does not schedule the command; deployment operators must configure and monitor the schedule.

## Backup and recovery considerations

The named Compose volume provides persistence across ordinary container stops, but it is not a backup. No automatic backup, WAL archive, point-in-time recovery, or restore test is configured here.

For an operator-managed logical backup, use a protected destination and a PostgreSQL client matching the server version. Example from a trusted shell:

```bash
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > ledger-backup.dump
```

The dump contains financial and potentially identifying data; encrypt and access-control it according to the operator's policy. Validate backups by restoring to a separate disposable database and checking Alembic revision, reconciliation, and API reads. Do not test restore by overwriting the active database. A production recovery plan additionally needs off-host copies, encryption/key management, retention, monitoring, RPO/RTO decisions, and a rehearsed restore process; none are configured by this project.

## Troubleshooting

| Symptom | Checks |
| --- | --- |
| API container does not start | `docker compose ps -a`; inspect `migrate` and `api` logs; verify `.env` placeholders are replaced and required values exist |
| PostgreSQL health is failing | Check `POSTGRES_USER`, `POSTGRES_DB`, host port conflicts, container logs, and volume availability. Do not delete the volume to clear an unexplained error |
| Migration job fails | Inspect migration log and Alembic revision; ensure admin migration URL points to the same database and runtime password is at least 32 characters and not a placeholder |
| `/health` is 200 but `/ready` is 503 | Process responds but the application DB pool cannot connect; inspect runtime `DATABASE_URL`, runtime role grants/password, PostgreSQL health, and pool logs |
| Protected endpoint returns 401 | Send exactly one `X-API-Key` matching a configured client key; the header uses the raw key, not `client-id=key` |
| Protected endpoint returns 429 | Honor `Retry-After`; default quota is per client ID per API process, not global across replicas |
| Financial write returns 503 | Treat completion as potentially uncertain if the connection dropped; retry with the same idempotency key and unchanged request |
| Reconciliation reports inconsistent | Preserve the report and data; inspect affected check/read-only rows; do not edit append-only ledger data or bypass constraints |
| Pool wait or lock latency rises | Check metrics and database activity; hot-account writes are intentionally serialized. Review workload and pool budget before tuning lock/pool limits |
| Container stops during an operation | Allow graceful shutdown to drain accepted requests; use readiness and same-key retries for uncertain financial writes. No automatic write retry is performed |

## Shutdown

`docker compose down` asks the API to stop and preserves the PostgreSQL volume. The app rejects newly arriving HTTP requests once draining begins, waits up to `APP_SHUTDOWN_TIMEOUT_SECONDS` for accepted requests, and closes its pool within the remaining budget. Uvicorn also has a 15-second graceful timeout; Compose allows 25 seconds before force termination. Do not interpret a client disconnect as proof that a commit did not happen; use idempotent retry semantics.
