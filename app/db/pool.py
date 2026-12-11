"""Synchronous Psycopg 3 connection pool and connectivity helpers."""

import logging

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool, PoolTimeout

from app.config import Settings

logger = logging.getLogger(__name__)


def create_pool(settings: Settings) -> ConnectionPool[psycopg.Connection]:
    """Create an unopened pool with bounded PostgreSQL lock and statement waits."""
    if not settings.database_url:
        raise ValueError("DATABASE_URL must configure the ledger_runtime database role.")
    if conninfo_to_dict(settings.database_url).get("user") != "ledger_runtime":
        raise ValueError("DATABASE_URL must use the restricted ledger_runtime role.")
    options = (
        f"-c lock_timeout={settings.db_lock_timeout_ms}ms "
        f"-c statement_timeout={settings.db_statement_timeout_ms}ms"
    )
    return ConnectionPool(
        conninfo=make_conninfo(settings.database_url, options=options),
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        timeout=settings.db_pool_timeout_seconds,
        open=False,
    )


def close_pool(pool: ConnectionPool[psycopg.Connection], *, timeout: float = 5.0) -> None:
    """Close the pool and wait for its worker threads to finish."""
    pool.close(timeout=timeout)


def check_db_connection(pool: ConnectionPool[psycopg.Connection]) -> bool:
    """Verify PostgreSQL connectivity by executing a lightweight SELECT 1."""
    try:
        with pool.connection(timeout=2.0) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            row = cur.fetchone()
            return row is not None and row[0] == 1
    except (psycopg.Error, PoolTimeout, OSError) as exc:
        logger.warning(
            "Database health check failed (error_type=%s, sqlstate=%s).",
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
        )
        return False
