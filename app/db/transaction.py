"""Transaction boundary for application persistence operations."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout


class DatabaseUnavailableError(RuntimeError):
    """Raised when a connection cannot be acquired or PostgreSQL is unavailable."""


@contextmanager
def transaction_scope(
    pool: ConnectionPool[psycopg.Connection], *, timeout: float | None = None
) -> Iterator[psycopg.Connection]:
    """Yield a pooled connection and commit on success or roll back on any exception.

    PostgreSQL statement and constraint errors retain their Psycopg exception type and SQLSTATE
    so a service layer can map them deliberately. Pool exhaustion and connection failures are
    translated to a stable persistence-level availability error.
    """
    try:
        with pool.connection(timeout=timeout) as connection, connection.transaction():
            yield connection
    except PoolTimeout as exc:
        raise DatabaseUnavailableError("Timed out waiting for a database connection.") from exc
    except psycopg.OperationalError as exc:
        raise DatabaseUnavailableError("The database connection was lost.") from exc
