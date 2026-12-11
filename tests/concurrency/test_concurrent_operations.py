"""Real PostgreSQL race, timeout, and load tests for financial operations."""

import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast

import psycopg
import pytest
from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.db.repositories import AccountBalanceRepository, AccountRepository
from app.db.transaction import (
    DatabaseDeadlockError,
    DatabaseLockTimeoutError,
    DatabaseStatementTimeoutError,
    transaction_scope,
)
from app.domain.entities import Account
from app.domain.exceptions import InsufficientFundsError
from app.main import create_app
from app.services.ledger import LedgerMovementService
from app.services.transfers import TransferService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg_pool import ConnectionPool

from tests.security_helpers import AUTH_HEADERS


@pytest.fixture(scope="module")
def db_pool() -> Iterator[ConnectionPool[psycopg.Connection]]:
    """Use an independent, bounded Psycopg pool against the migrated test database."""
    pool = create_pool(Settings())
    try:
        pool.open(wait=True, timeout=5.0)
        with pool.connection(timeout=5.0) as connection:
            assert connection.execute("SELECT 1").fetchone() == (1,)
        yield pool
    finally:
        close_pool(pool)


def _create_account(
    pool: ConnectionPool[psycopg.Connection], *, balance: int, overdraft: int = 0
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        name=f"step23-{uuid.uuid4()}",
        currency="USD",
        overdraft_limit_minor=overdraft,
    )
    with transaction_scope(pool) as connection:
        AccountRepository.create(connection, account)
        created_balance = AccountBalanceRepository.create_for_account(connection, account.id)
        assert created_balance is not None
    if balance > 0:
        LedgerMovementService(pool).deposit(
            account_id=account.id,
            amount_minor=balance,
            description="test fixture opening funds",
        )
    elif balance < 0:
        LedgerMovementService(pool).withdraw(
            account_id=account.id,
            amount_minor=-balance,
            description="test fixture opening overdraft",
        )
    return account


def _balance_rows(
    pool: ConnectionPool[psycopg.Connection], account_ids: tuple[uuid.UUID, ...]
) -> dict[uuid.UUID, tuple[int, int, int]]:
    with transaction_scope(pool) as connection:
        rows = connection.execute(
            """
            SELECT b.account_id, b.balance_minor, b.overdraft_limit_minor,
                   COALESCE(SUM(e.amount_minor), 0) AS entry_total
            FROM account_balances AS b
            LEFT JOIN entries AS e ON e.account_id = b.account_id
            WHERE b.account_id = ANY(%s)
            GROUP BY b.account_id, b.balance_minor, b.overdraft_limit_minor
            """,
            (list(account_ids),),
        ).fetchall()
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


def _assert_ledger_consistency(
    pool: ConnectionPool[psycopg.Connection], account_ids: tuple[uuid.UUID, ...]
) -> None:
    states = _balance_rows(pool, account_ids)
    assert set(states) == set(account_ids)
    for account_id in account_ids:
        balance, overdraft_limit, entry_total = states[account_id]
        assert balance == entry_total
        assert balance >= -overdraft_limit

    with transaction_scope(pool) as connection:
        rows = connection.execute(
            """
            SELECT e.transaction_id, COUNT(*), SUM(e.amount_minor)
            FROM entries AS e
            WHERE e.transaction_id IN (
                SELECT DISTINCT transaction_id
                FROM entries
                WHERE account_id = ANY(%s)
            )
            GROUP BY e.transaction_id
            """,
            (list(account_ids),),
        ).fetchall()
    assert rows
    assert all(count == 2 and total == 0 for _, count, total in rows)


def test_concurrent_withdrawals_never_exceed_funds_or_leave_partial_rows(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    account = _create_account(db_pool, balance=1_000)
    service = LedgerMovementService(db_pool)
    requests = 20
    barrier = Barrier(requests)

    def withdraw() -> bool:
        barrier.wait(timeout=10.0)
        try:
            service.withdraw(account_id=account.id, amount_minor=100)
            return True
        except InsufficientFundsError:
            return False

    with ThreadPoolExecutor(max_workers=requests) as executor:
        outcomes = list(executor.map(lambda _: withdraw(), range(requests)))

    successes = sum(outcomes)
    assert successes == 10
    assert _balance_rows(db_pool, (account.id,))[account.id][0] == 0
    _assert_ledger_consistency(db_pool, (account.id,))

    with transaction_scope(db_pool) as connection:
        count = connection.execute(
            """
            SELECT COUNT(*) FROM entries AS e
            JOIN transactions AS t ON t.id = e.transaction_id
            WHERE e.account_id = %s AND t.type = 'withdrawal'
            """,
            (account.id,),
        ).fetchone()
    assert count == (successes,)


def test_opposing_transfers_complete_with_deterministic_lock_order(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    account_a = _create_account(db_pool, balance=5_000)
    account_b = _create_account(db_pool, balance=5_000)
    service = TransferService(db_pool)
    barrier = Barrier(2)

    def transfer(source: uuid.UUID, destination: uuid.UUID) -> uuid.UUID:
        barrier.wait(timeout=5.0)
        return service.transfer(
            source_account_id=source,
            destination_account_id=destination,
            amount_minor=500,
        ).transaction.id

    with ThreadPoolExecutor(max_workers=2) as executor:
        forward = executor.submit(transfer, account_a.id, account_b.id)
        reverse = executor.submit(transfer, account_b.id, account_a.id)
        transaction_ids = (forward.result(timeout=10.0), reverse.result(timeout=10.0))

    assert len(set(transaction_ids)) == 2
    _assert_ledger_consistency(db_pool, (account_a.id, account_b.id))
    states = _balance_rows(db_pool, (account_a.id, account_b.id))
    assert states[account_a.id][0] == 5_000
    assert states[account_b.id][0] == 5_000


def test_hot_account_contention_observes_real_postgresql_lock_waits(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    account = _create_account(db_pool, balance=0)
    service = LedgerMovementService(db_pool)
    operation_count = 8
    barrier = Barrier(operation_count)

    def deposit() -> None:
        barrier.wait(timeout=5.0)
        service.deposit(account_id=account.id, amount_minor=1)

    started_at = time.perf_counter()
    with (
        ThreadPoolExecutor(max_workers=operation_count) as executor,
        psycopg.connect(Settings().database_url) as blocker,
    ):
        with blocker.transaction():
            blocker.execute(
                "SELECT account_id FROM account_balances WHERE account_id = %s FOR UPDATE",
                (account.id,),
            )
            futures = [executor.submit(deposit) for _ in range(operation_count)]
            peak_waiters = 0
            deadline = time.monotonic() + 3.0
            with psycopg.connect(Settings().database_url) as observer:
                while time.monotonic() < deadline:
                    row = observer.execute(
                        """
                            SELECT COUNT(*)
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND pid <> pg_backend_pid()
                              AND state = 'active'
                              AND wait_event_type = 'Lock'
                              AND query ILIKE '%account_balances%'
                            """
                    ).fetchone()
                    assert row is not None
                    peak_waiters = max(peak_waiters, int(row[0]))
                    if peak_waiters:
                        break
                    time.sleep(0.02)
        for future in futures:
            future.result(timeout=10.0)
    elapsed = time.perf_counter() - started_at

    assert peak_waiters >= 1
    assert _balance_rows(db_pool, (account.id,))[account.id][0] == operation_count
    _assert_ledger_consistency(db_pool, (account.id,))
    print(
        "hot-account contention: "
        f"operations={operation_count}, successes={operation_count}, "
        f"peak_postgres_lock_waiters={peak_waiters}, elapsed_seconds={elapsed:.3f}"
    )


def test_one_hundred_parallel_overlapping_transfers_conserve_money(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    source = _create_account(db_pool, balance=1_000)
    destination_a = _create_account(db_pool, balance=0)
    destination_b = _create_account(db_pool, balance=0)
    accounts = (source, destination_a, destination_b)
    service = TransferService(db_pool)
    operation_count = 100
    worker_count = 32
    starting_barrier = Barrier(worker_count)
    started_at = time.perf_counter()

    def transfer(index: int) -> uuid.UUID:
        if index < worker_count:
            starting_barrier.wait(timeout=10.0)
        destination = destination_a if index % 2 == 0 else destination_b
        return service.transfer(
            source_account_id=source.id,
            destination_account_id=destination.id,
            amount_minor=1,
        ).transaction.id

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        transaction_ids = list(executor.map(transfer, range(operation_count)))
    elapsed = time.perf_counter() - started_at

    assert len(set(transaction_ids)) == operation_count
    openings = {account.id: (1_000 if account.id == source.id else 0) for account in accounts}
    _assert_ledger_consistency(db_pool, tuple(openings))
    states = _balance_rows(db_pool, tuple(openings))
    assert sum(state[0] for state in states.values()) == sum(openings.values())
    assert states[source.id][0] == 900
    assert states[destination_a.id][0] == 50
    assert states[destination_b.id][0] == 50
    print(
        "parallel transfers: "
        f"operations={operation_count}, successes={len(transaction_ids)}, "
        "failures=0, total_conserved=1000, overdraft_violations=0, "
        f"elapsed_seconds={elapsed:.3f}"
    )


def test_lock_timeout_rolls_back_and_maps_to_service_unavailable() -> None:
    base_settings = Settings()
    settings = base_settings.model_copy(
        update={"db_lock_timeout_ms": 100, "db_statement_timeout_ms": 2_000}
    )
    account_pool = create_pool(settings)
    account_pool.open(wait=True, timeout=5.0)
    try:
        account = _create_account(account_pool, balance=10)
        before = _balance_rows(account_pool, (account.id,))[account.id][0]
    finally:
        close_pool(account_pool)
    with psycopg.connect(settings.database_url) as connection:
        before_transactions = connection.execute("SELECT COUNT(*) FROM transactions").fetchone()
    assert before_transactions is not None

    with (
        TestClient(
            create_app(settings), raise_server_exceptions=False, headers=AUTH_HEADERS
        ) as client,
        psycopg.connect(settings.database_url) as blocker,
    ):
        pool = cast(ConnectionPool[psycopg.Connection], cast(FastAPI, client.app).state.db_pool)
        with blocker.transaction():
            blocker.execute(
                "SELECT account_id FROM account_balances WHERE account_id = %s FOR UPDATE",
                (account.id,),
            )
            with pytest.raises(DatabaseLockTimeoutError) as captured:
                LedgerMovementService(pool).deposit(account_id=account.id, amount_minor=5)
            assert captured.value.sqlstate == "55P03"
            response = client.post(
                "/deposits",
                json={"account_id": str(account.id), "amount_minor": 5},
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "database_lock_timeout"
            assert response.headers["retry-after"] == "1"

    verify_pool = create_pool(settings)
    verify_pool.open(wait=True, timeout=5.0)
    try:
        assert _balance_rows(verify_pool, (account.id,))[account.id][0] == before
        with transaction_scope(verify_pool) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM entries WHERE account_id = %s", (account.id,)
            ).fetchone()
            transaction_count = connection.execute("SELECT COUNT(*) FROM transactions").fetchone()
        assert row == (1,)
        assert transaction_count == before_transactions
    finally:
        close_pool(verify_pool)


def test_statement_timeout_preserves_sqlstate_and_rolls_back_write() -> None:
    settings = Settings().model_copy(
        update={"db_lock_timeout_ms": 1_000, "db_statement_timeout_ms": 100}
    )
    pool = create_pool(settings)
    pool.open(wait=True, timeout=5.0)
    account = _create_account(pool, balance=25)
    before = _balance_rows(pool, (account.id,))[account.id][0]
    with transaction_scope(pool) as connection:
        initial_version = connection.execute(
            "SELECT version FROM account_balances WHERE account_id = %s", (account.id,)
        ).fetchone()
    assert initial_version is not None
    try:
        with (
            pytest.raises(DatabaseStatementTimeoutError) as captured,
            transaction_scope(pool) as connection,
        ):
            connection.execute(
                "UPDATE account_balances SET version = version + 1 WHERE account_id = %s",
                (account.id,),
            )
            connection.execute("SELECT pg_sleep(0.5)")
        assert captured.value.sqlstate == "57014"
        state = _balance_rows(pool, (account.id,))[account.id]
        assert state[0] == before
        with transaction_scope(pool) as connection:
            row = connection.execute(
                "SELECT version FROM account_balances WHERE account_id = %s", (account.id,)
            ).fetchone()
        assert row == initial_version
    finally:
        close_pool(pool)


def test_postgresql_deadlock_detection_preserves_sqlstate_and_aborts_one_transaction(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    account_a = _create_account(db_pool, balance=0)
    account_b = _create_account(db_pool, balance=0)
    barrier = Barrier(2)

    def lock_in_opposite_order(first: uuid.UUID, second: uuid.UUID) -> str:
        try:
            with transaction_scope(db_pool) as connection:
                connection.execute(
                    "SELECT account_id FROM account_balances WHERE account_id = %s FOR UPDATE",
                    (first,),
                )
                barrier.wait(timeout=5.0)
                connection.execute(
                    "SELECT account_id FROM account_balances WHERE account_id = %s FOR UPDATE",
                    (second,),
                )
            return "committed"
        except DatabaseDeadlockError as exc:
            return exc.sqlstate

    with ThreadPoolExecutor(max_workers=2) as executor:
        forward = executor.submit(lock_in_opposite_order, account_a.id, account_b.id)
        reverse = executor.submit(lock_in_opposite_order, account_b.id, account_a.id)
        outcomes = sorted((forward.result(timeout=10.0), reverse.result(timeout=10.0)))

    assert outcomes == ["40P01", "committed"]
    assert _balance_rows(db_pool, (account_a.id, account_b.id))[account_a.id][0] == 0
    assert _balance_rows(db_pool, (account_a.id, account_b.id))[account_b.id][0] == 0


def test_bypassing_row_locks_reproduces_a_lost_update_in_isolated_schema(
    db_pool: ConnectionPool[psycopg.Connection],
) -> None:
    """A scratch schema proves stale read/absolute writes diverge from its ledger."""
    schema_name = f"step23_negative_{uuid.uuid4().hex}"
    schema = sql.Identifier(schema_name)
    with psycopg.connect(Settings().migration_database_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        connection.execute(
            sql.SQL(
                "CREATE TABLE {}.balances "
                "(account_id TEXT PRIMARY KEY, balance_minor BIGINT NOT NULL)"
            ).format(schema)
        )
        connection.execute(
            sql.SQL("CREATE TABLE {}.transactions (id UUID PRIMARY KEY)").format(schema)
        )
        connection.execute(
            sql.SQL(
                """CREATE TABLE {}.entries (
                    transaction_id UUID NOT NULL REFERENCES {}.transactions(id),
                    account_id TEXT NOT NULL,
                    amount_minor BIGINT NOT NULL
                )"""
            ).format(schema, schema)
        )
        connection.execute(
            sql.SQL("INSERT INTO {}.balances VALUES ('customer', 100), ('system', 0)").format(
                schema
            )
        )
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO ledger_runtime").format(schema))
        connection.execute(
            sql.SQL(
                "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA {} TO ledger_runtime"
            ).format(schema)
        )

    barrier = Barrier(2)

    def unsafe_unlocked_withdrawal() -> uuid.UUID:
        transaction_id = uuid.uuid4()
        with transaction_scope(db_pool) as connection:
            customer = connection.execute(
                sql.SQL(
                    "SELECT balance_minor FROM {}.balances WHERE account_id = 'customer'"
                ).format(schema)
            ).fetchone()
            system = connection.execute(
                sql.SQL("SELECT balance_minor FROM {}.balances WHERE account_id = 'system'").format(
                    schema
                )
            ).fetchone()
            assert customer is not None and system is not None
            barrier.wait(timeout=5.0)
            connection.execute(
                sql.SQL("INSERT INTO {}.transactions VALUES (%s)").format(schema),
                (transaction_id,),
            )
            connection.execute(
                sql.SQL(
                    "INSERT INTO {}.entries VALUES (%s, 'customer', -60), (%s, 'system', 60)"
                ).format(schema),
                (transaction_id, transaction_id),
            )
            connection.execute(
                sql.SQL(
                    "UPDATE {}.balances SET balance_minor = %s WHERE account_id = 'customer'"
                ).format(schema),
                (customer[0] - 60,),
            )
            connection.execute(
                sql.SQL(
                    "UPDATE {}.balances SET balance_minor = %s WHERE account_id = 'system'"
                ).format(schema),
                (system[0] + 60,),
            )
        return transaction_id

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            transaction_ids = list(executor.map(lambda _: unsafe_unlocked_withdrawal(), range(2)))
        with psycopg.connect(Settings().migration_database_url) as connection:
            customer = connection.execute(
                sql.SQL(
                    "SELECT balance_minor FROM {}.balances WHERE account_id = 'customer'"
                ).format(schema)
            ).fetchone()
            customer_ledger = connection.execute(
                sql.SQL(
                    "SELECT COALESCE(SUM(amount_minor), 0) FROM {}.entries "
                    "WHERE account_id = 'customer'"
                ).format(schema)
            ).fetchone()
            totals = connection.execute(
                sql.SQL(
                    "SELECT transaction_id, SUM(amount_minor) FROM {}.entries "
                    "GROUP BY transaction_id"
                ).format(schema)
            ).fetchall()
        assert len(transaction_ids) == 2
        assert customer == (40,)
        assert customer_ledger == (-120,)
        assert all(total == 0 for _, total in totals)
        assert customer[0] != 100 + customer_ledger[0]
    finally:
        with psycopg.connect(Settings().migration_database_url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
