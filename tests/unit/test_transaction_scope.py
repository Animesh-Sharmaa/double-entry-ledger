"""Unit tests for the persistence transaction boundary."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

import psycopg
import pytest
from app.db.transaction import DatabaseUnavailableError, transaction_scope
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout


class _FakeTransaction:
    def __init__(self) -> None:
        self.exit_exception: BaseException | None = None

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        self.exit_exception = exc_value


class _FakeConnection:
    def __init__(self) -> None:
        self.transaction_context = _FakeTransaction()

    def transaction(self) -> _FakeTransaction:
        return self.transaction_context


class _FakePool:
    def __init__(self) -> None:
        self.connection_value = _FakeConnection()
        self.returned = False
        self.fail_to_acquire = False
        self.fail_with_closed_pool = False
        self.fail_with_operational_error = False

    @contextmanager
    def connection(self, *, timeout: float | None = None) -> Iterator[_FakeConnection]:
        del timeout
        if self.fail_to_acquire:
            raise PoolTimeout("pool exhausted")
        if self.fail_with_closed_pool:
            raise PoolClosed("pool closed")
        if self.fail_with_operational_error:
            raise psycopg.OperationalError("connection lost")
        try:
            yield self.connection_value
        finally:
            self.returned = True


def test_transaction_scope_completes_and_returns_connection() -> None:
    pool = _FakePool()

    with transaction_scope(cast(ConnectionPool[psycopg.Connection], pool)) as connection:
        assert cast(object, connection) is pool.connection_value

    assert pool.connection_value.transaction_context.exit_exception is None
    assert pool.returned


def test_transaction_scope_rolls_back_and_preserves_application_error() -> None:
    pool = _FakePool()
    expected = ValueError("abort transaction")

    with (
        pytest.raises(ValueError, match="abort transaction"),
        transaction_scope(cast(ConnectionPool[psycopg.Connection], pool)),
    ):
        raise expected

    assert pool.connection_value.transaction_context.exit_exception is expected
    assert pool.returned


def test_transaction_scope_maps_pool_exhaustion() -> None:
    pool = _FakePool()
    pool.fail_to_acquire = True

    with (
        pytest.raises(DatabaseUnavailableError, match="Timed out") as error,
        transaction_scope(cast(ConnectionPool[psycopg.Connection], pool)),
    ):
        pytest.fail("No connection should be yielded")

    assert isinstance(error.value.__cause__, PoolTimeout)


def test_transaction_scope_maps_connection_failure() -> None:
    pool = _FakePool()
    pool.fail_with_operational_error = True

    with (
        pytest.raises(DatabaseUnavailableError, match="connection was lost") as error,
        transaction_scope(cast(ConnectionPool[psycopg.Connection], pool)),
    ):
        pytest.fail("No connection should be yielded")

    assert isinstance(error.value.__cause__, psycopg.OperationalError)


def test_transaction_scope_maps_closed_pool() -> None:
    pool = _FakePool()
    pool.fail_with_closed_pool = True

    with (
        pytest.raises(DatabaseUnavailableError) as error,
        transaction_scope(cast(ConnectionPool[psycopg.Connection], pool)),
    ):
        pytest.fail("A closed pool must not yield a connection")

    assert isinstance(error.value.__cause__, PoolClosed)


def test_connection_loss_during_transaction_rolls_back_and_maps_to_unavailable() -> None:
    pool = _FakePool()

    with (
        pytest.raises(DatabaseUnavailableError) as error,
        transaction_scope(cast(ConnectionPool[psycopg.Connection], pool)),
    ):
        raise psycopg.OperationalError("connection dropped")

    assert isinstance(error.value.__cause__, psycopg.OperationalError)
    assert isinstance(
        pool.connection_value.transaction_context.exit_exception, psycopg.OperationalError
    )
    assert pool.returned
