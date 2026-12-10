"""Synchronous Psycopg 3 connection pool and connectivity helpers."""

import logging

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from app.config import Settings

logger = logging.getLogger(__name__)


def create_pool(settings: Settings) -> ConnectionPool[psycopg.Connection]:
    """Create an unopened synchronous Psycopg 3 connection pool."""
    return ConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        timeout=settings.db_pool_timeout_seconds,
        open=False,
    )


def close_pool(pool: ConnectionPool[psycopg.Connection]) -> None:
    """Close the pool and wait for its worker threads to finish."""
    pool.close(timeout=5.0)


def check_db_connection(pool: ConnectionPool[psycopg.Connection]) -> bool:
    """Verify PostgreSQL connectivity by executing a lightweight SELECT 1."""
    try:
        with pool.connection(timeout=2.0) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            row = cur.fetchone()
            return row is not None and row[0] == 1
    except (psycopg.Error, PoolTimeout, OSError) as exc:
        logger.warning("Database health check failed: %s", exc)
        return False
