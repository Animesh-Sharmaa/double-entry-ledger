"""Transaction boundary for application persistence operations."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout


class DatabaseUnavailableError(RuntimeError):
    """Raised when a connection cannot be acquired or PostgreSQL is unavailable."""


class DatabaseConcurrencyError(RuntimeError):
    """Base error for a PostgreSQL lock or statement timeout/deadlock."""

    def __init__(self, message: str, *, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class DatabaseLockTimeoutError(DatabaseConcurrencyError):
    """Raised when a PostgreSQL row or table lock cannot be acquired in time."""


class DatabaseStatementTimeoutError(DatabaseConcurrencyError):
    """Raised when PostgreSQL cancels a statement after its configured timeout."""


class DatabaseDeadlockError(DatabaseConcurrencyError):
    """Raised when PostgreSQL detects a deadlock and aborts the transaction."""


@contextmanager
def transaction_scope(
    pool: ConnectionPool[psycopg.Connection], *, timeout: float | None = None
) -> Iterator[psycopg.Connection]:
    """Yield a pooled connection and commit on success or roll back on any exception.

    Lock timeouts, statement timeouts, and deadlocks become persistence-level errors that retain
    their PostgreSQL SQLSTATE. Other statement and constraint failures keep their Psycopg type;
    pool exhaustion and connection failures become stable availability errors.
    """
    try:
        with pool.connection(timeout=timeout) as connection, connection.transaction():
            yield connection
    except PoolTimeout as exc:
        raise DatabaseUnavailableError("Timed out waiting for a database connection.") from exc
    except PoolClosed as exc:
        raise DatabaseUnavailableError("The database connection pool is closed.") from exc
    except psycopg.Error as exc:
        sqlstate = exc.sqlstate
        if sqlstate == "55P03":
            raise DatabaseLockTimeoutError(
                "Timed out waiting for a PostgreSQL lock.", sqlstate=sqlstate
            ) from exc
        if sqlstate == "57014":
            raise DatabaseStatementTimeoutError(
                "PostgreSQL canceled a statement after its timeout.", sqlstate=sqlstate
            ) from exc
        if sqlstate == "40P01":
            raise DatabaseDeadlockError(
                "PostgreSQL detected a deadlock and rolled back the transaction.",
                sqlstate=sqlstate,
            ) from exc
        if isinstance(exc, psycopg.OperationalError):
            raise DatabaseUnavailableError("The database connection was lost.") from exc
        raise
