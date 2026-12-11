"""PostgreSQL integration tests for Step 19 persistence operations."""

import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest
from app.config import Settings
from app.db.pool import check_db_connection, close_pool, create_pool
from app.db.repositories import (
    AccountBalanceRepository,
    AccountRepository,
    EntryRepository,
    IdempotencyKeyRepository,
    TransactionRepository,
)
from app.db.transaction import transaction_scope
from app.domain.entities import Account, Entry, Transaction, TransactionType
from app.domain.money import Money
from psycopg_pool import ConnectionPool


@pytest.fixture(scope="module")
def db_pool() -> Iterator[ConnectionPool[psycopg.Connection]]:
    """Yield a connected pool when the configured, migrated PostgreSQL is available."""
    settings = Settings()
    try:
        with (
            psycopg.connect(settings.database_url, connect_timeout=2) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT to_regclass('public.account_balances')")
            row = cursor.fetchone()
            if row is None or row[0] is None:
                pytest.skip("PostgreSQL is available but ledger migrations are not applied.")
    except psycopg.Error as exc:
        pytest.skip(f"PostgreSQL integration database is unavailable ({type(exc).__name__}).")

    pool = create_pool(settings)
    try:
        pool.open(wait=True, timeout=5.0)
        yield pool
    finally:
        close_pool(pool)


def _account(*, name: str = "Step 19 integration account", overdraft: int = 0) -> Account:
    return Account(
        id=uuid.uuid4(),
        name=name,
        currency="USD",
        overdraft_limit_minor=overdraft,
    )


def _delete_accounts(ids: tuple[uuid.UUID, ...]) -> None:
    if not ids:
        return
    with (
        psycopg.connect(Settings().migration_database_url) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute("DELETE FROM account_balances WHERE account_id = ANY(%s)", (list(ids),))
        cursor.execute("DELETE FROM accounts WHERE id = ANY(%s)", (list(ids),))


def test_pool_connection_and_transaction_commit_rollback(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    """Pool checkout works and transaction_scope commits or rolls back the full unit of work."""
    assert check_db_connection(db_pool)
    committed = _account(name="Step 19 commit test")
    rolled_back = _account(name="Step 19 rollback test")

    try:
        with transaction_scope(db_pool) as connection:
            created = AccountRepository.create(connection, committed)
            balance = AccountBalanceRepository.create_for_account(connection, committed.id)
            assert created.id == committed.id
            assert balance is not None and balance.balance_minor == 0

        with transaction_scope(db_pool) as connection:
            committed_account = AccountRepository.get_by_id(connection, committed.id)
            assert committed_account is not None and committed_account.id == committed.id
            assert AccountBalanceRepository.get_by_account_id(connection, committed.id) is not None

        with (
            pytest.raises(ValueError, match="force rollback"),
            transaction_scope(db_pool) as connection,
        ):
            AccountRepository.create(connection, rolled_back)
            raise ValueError("force rollback")

        with transaction_scope(db_pool) as connection:
            assert AccountRepository.get_by_id(connection, rolled_back.id) is None
    finally:
        _delete_accounts((committed.id,))


def test_runtime_pool_uses_restricted_database_role(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    with db_pool.connection() as connection:
        row = connection.execute(
            """
            SELECT current_user,
                   has_table_privilege(current_user, 'accounts', 'SELECT'),
                   has_table_privilege(current_user, 'accounts', 'DELETE'),
                   has_table_privilege(current_user, 'transactions', 'UPDATE'),
                   (SELECT rolsuper OR rolcreatedb OR rolcreaterole
                      FROM pg_roles WHERE rolname = current_user)
            """
        ).fetchone()
    assert row == ("ledger_runtime", True, False, False, False)


def test_pool_shutdown_keeps_checked_out_connection_until_it_is_returned() -> None:
    """Closing the pool does not interrupt a connection currently used by a transaction."""
    pool = create_pool(Settings())
    pool.open(wait=True, timeout=5.0)
    connection_context = pool.connection()
    connection = connection_context.__enter__()
    try:
        connection.execute("SELECT 1")
        close_pool(pool, timeout=0.0)
        assert connection.execute("SELECT 1").fetchone() == (1,)
    finally:
        connection_context.__exit__(None, None, None)
    assert pool.closed


class _RollbackRepositoryFixture(Exception):
    """Signal the integration test to roll back temporary repository fixtures."""


def test_repositories_cover_ledger_tables(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    """Exercise account, balance, transaction, entry, and idempotency-key repositories."""
    source = _account(name="Step 19 source")
    destination = _account(name="Step 19 destination")
    transaction_id = uuid.uuid4()

    with pytest.raises(_RollbackRepositoryFixture), transaction_scope(db_pool) as connection:
        AccountRepository.create(connection, source)
        AccountRepository.create(connection, destination)
        loaded_source = AccountRepository.get_by_id(connection, source.id)
        assert loaded_source is not None
        assert loaded_source.id == source.id and loaded_source.name == source.name
        source_balance = AccountBalanceRepository.create_for_account(
            connection, source.id, balance_minor=1000
        )
        destination_balance = AccountBalanceRepository.create_for_account(
            connection, destination.id
        )
        assert source_balance is not None and source_balance.balance_minor == 1000
        assert destination_balance is not None and destination_balance.balance_minor == 0
        updated_balance = AccountBalanceRepository.update_balance(connection, source.id, 900)
        assert updated_balance is not None
        assert updated_balance.balance_minor == 900 and updated_balance.version == 1

        transaction = Transaction(
            id=transaction_id,
            type=TransactionType.TRANSFER,
            entries=(
                Entry(transaction_id, source.id, Money(-100, "USD")),
                Entry(transaction_id, destination.id, Money(100, "USD")),
            ),
            description="repository integration test",
            metadata={"test": True},
        )
        assert TransactionRepository.create(connection, transaction) == transaction_id
        inserted_entries = EntryRepository.create_many(connection, transaction.entries)
        assert len(inserted_entries) == 2
        assert all(entry.id is not None for entry in inserted_entries)

        stored_transaction = TransactionRepository.get_by_id(connection, transaction_id)
        assert stored_transaction is not None
        assert stored_transaction.entries == inserted_entries
        assert stored_transaction.metadata == {"test": True}

        initial_key = IdempotencyKeyRepository.create(
            connection,
            client_id="integration-client",
            key=f"step19-{uuid.uuid4()}",
            request_hash="sha256:test-payload",
        )
        saved_key = IdempotencyKeyRepository.save_response(
            connection,
            client_id=initial_key.client_id,
            key=initial_key.key,
            response_status=201,
            response_body={"transaction_id": str(transaction_id)},
        )
        assert saved_key is not None and saved_key.response_status == 201
        assert (
            IdempotencyKeyRepository.get(
                connection, client_id=initial_key.client_id, key=initial_key.key
            )
            == saved_key
        )

        raise _RollbackRepositoryFixture


def test_balance_rows_lock_in_stable_order_for_opposite_requests(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    """Opposite input orders acquire rows in the same order and complete concurrently."""
    accounts = (_account(name="Step 19 lock A"), _account(name="Step 19 lock B"))
    ids = (accounts[0].id, accounts[1].id)
    try:
        with transaction_scope(db_pool) as connection:
            for account in accounts:
                AccountRepository.create(connection, account)
                AccountBalanceRepository.create_for_account(connection, account.id)

        barrier = Barrier(2)

        def lock_ids(requested_ids: tuple[uuid.UUID, uuid.UUID]) -> tuple[uuid.UUID, ...]:
            barrier.wait(timeout=5.0)
            with transaction_scope(db_pool) as connection:
                rows = AccountBalanceRepository.lock_by_account_ids(connection, requested_ids)
                return tuple(row.account_id for row in rows)

        with ThreadPoolExecutor(max_workers=2) as executor:
            forward = executor.submit(lock_ids, ids)
            reverse = executor.submit(lock_ids, ids[::-1])
            forward_ids = forward.result(timeout=10.0)
            reverse_ids = reverse.result(timeout=10.0)

        expected = tuple(sorted(ids, key=lambda account_id: account_id.int))
        assert forward_ids == expected
        assert reverse_ids == expected
    finally:
        _delete_accounts(ids)
