"""Direct SQL integration tests verifying database-enforced ledger invariants."""

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from app.config import Settings
from psycopg import errors

SYSTEM_CASH_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
SYSTEM_FEES_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _postgres_is_available(dsn: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=2):
            return True
    except psycopg.Error:
        return False


@pytest.fixture(scope="module")
def db_dsn() -> str:
    """Return DATABASE_URL if PostgreSQL is reachable and migrated, otherwise skip."""
    dsn = Settings().database_url
    if not _postgres_is_available(dsn):
        pytest.skip(f"PostgreSQL is not reachable at {dsn}")
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.accounts')")
        row = cur.fetchone()
        if row is None or row[0] is None:
            pytest.skip("Ledger schema is not migrated yet; run `alembic upgrade head`.")
    return dsn


@pytest.fixture()
def db_conn(db_dsn: str) -> Iterator[psycopg.Connection]:
    """Yield a connection whose changes are always rolled back after each test."""
    with psycopg.connect(db_dsn) as conn:
        yield conn
        conn.rollback()


def _create_account(
    cur: psycopg.Cursor,
    *,
    name: str = "Alice",
    currency: str = "USD",
    overdraft_limit_minor: int = 0,
    balance_minor: int = 0,
) -> uuid.UUID:
    account_id = uuid.uuid4()
    cur.execute(
        """
        INSERT INTO accounts (id, name, currency, overdraft_limit_minor, status)
        VALUES (%s, %s, %s, %s, 'active')
        """,
        (account_id, name, currency, overdraft_limit_minor),
    )
    cur.execute(
        """
        INSERT INTO account_balances (account_id, balance_minor, overdraft_limit_minor, version)
        VALUES (%s, %s, %s, 0)
        """,
        (account_id, balance_minor, overdraft_limit_minor),
    )
    return account_id


def _insert_balanced_transfer(
    cur: psycopg.Cursor,
    *,
    source_id: uuid.UUID,
    dest_id: uuid.UUID,
    amount_minor: int,
    tx_type: str = "transfer",
) -> uuid.UUID:
    tx_id = uuid.uuid4()
    cur.execute(
        """
        INSERT INTO transactions (id, type, description)
        VALUES (%s, %s, 'test transfer')
        """,
        (tx_id, tx_type),
    )
    cur.execute(
        """
        INSERT INTO entries (transaction_id, account_id, amount_minor)
        VALUES (%s, %s, %s), (%s, %s, %s)
        """,
        (tx_id, source_id, -amount_minor, tx_id, dest_id, amount_minor),
    )
    return tx_id


def test_schema_tables_and_indexes_exist(db_conn: psycopg.Connection) -> None:
    """All required tables and key indexes exist after migration."""
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT tablename
              FROM pg_tables
             WHERE schemaname = 'public'
            """
        )
        tables = {row[0] for row in cur.fetchall()}
        assert {
            "accounts",
            "account_balances",
            "transactions",
            "entries",
            "idempotency_keys",
        }.issubset(tables)

        cur.execute(
            """
            SELECT indexname
              FROM pg_indexes
             WHERE schemaname = 'public'
            """
        )
        indexes = {row[0] for row in cur.fetchall()}
        assert {
            "idx_entries_account_created_id",
            "idx_entries_transaction_id",
            "uq_transactions_client_idempotency_key",
            "uq_transactions_reverses_once",
            "uq_accounts_system_name_currency",
        }.issubset(indexes)


def test_system_accounts_seeded_and_idempotent(db_conn: psycopg.Connection) -> None:
    """System accounts exist and re-running seed SQL does not create duplicates."""
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, name, currency, is_system
              FROM accounts
             WHERE is_system = TRUE
             ORDER BY id
            """
        )
        rows = cur.fetchall()
        assert len(rows) == 2
        assert rows[0][0] == SYSTEM_CASH_ACCOUNT_ID
        assert rows[0][1] == "cash-in/out"
        assert rows[1][0] == SYSTEM_FEES_ACCOUNT_ID
        assert rows[1][1] == "fees"

        # Re-run idempotent seed statement inside the rolled-back transaction.
        cur.execute(
            """
            INSERT INTO accounts (id, name, currency, overdraft_limit_minor, status, is_system)
            VALUES
                (%s, 'cash-in/out', 'USD', 100000000000000, 'active', TRUE),
                (%s, 'fees', 'USD', 0, 'active', TRUE)
            ON CONFLICT (id) DO NOTHING
            """,
            (SYSTEM_CASH_ACCOUNT_ID, SYSTEM_FEES_ACCOUNT_ID),
        )
        cur.execute("SELECT COUNT(*) FROM accounts WHERE is_system = TRUE")
        count_row = cur.fetchone()
        assert count_row is not None and count_row[0] == 2


def test_balanced_transaction_succeeds_at_commit(db_dsn: str) -> None:
    """A balanced two-entry transaction commits cleanly and can be queried."""
    alice_id = uuid.uuid4()
    bob_id = uuid.uuid4()
    tx_id = uuid.uuid4()

    with psycopg.connect(db_dsn) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO accounts (id, name, currency, overdraft_limit_minor, status)
                    VALUES (%s, 'Alice', 'USD', 0, 'active'),
                           (%s, 'Bob', 'USD', 0, 'active')
                    """,
                    (alice_id, bob_id),
                )
                cur.execute(
                    """
                    INSERT INTO account_balances (account_id, balance_minor, overdraft_limit_minor)
                    VALUES (%s, 1000, 0), (%s, 0, 0)
                    """,
                    (alice_id, bob_id),
                )
                cur.execute(
                    """
                    INSERT INTO transactions (id, type, description)
                    VALUES (%s, 'transfer', 'balanced commit test')
                    """,
                    (tx_id,),
                )
                cur.execute(
                    """
                    INSERT INTO entries (transaction_id, account_id, amount_minor)
                    VALUES (%s, %s, -500)
                    """,
                    (tx_id, alice_id),
                )
                cur.execute(
                    """
                    INSERT INTO entries (transaction_id, account_id, amount_minor)
                    VALUES (%s, %s, 500)
                    """,
                    (tx_id, bob_id),
                )
            conn.commit()

            with conn.cursor() as cur:
                cur.execute(
                    "SELECT SUM(amount_minor) FROM entries WHERE transaction_id = %s", (tx_id,)
                )
                sum_row = cur.fetchone()
                assert sum_row is not None and sum_row[0] == 0
        finally:
            # Clean up pending state; committed ledger rows remain immutable.
            conn.rollback()


def test_unbalanced_transaction_rejected_on_commit(db_dsn: str) -> None:
    """Deferred zero-sum trigger rejects unbalanced transactions at commit."""
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            alice_id = _create_account(cur, name="Alice", balance_minor=1000)
            bob_id = _create_account(cur, name="Bob", balance_minor=0)
            tx_id = uuid.uuid4()
            cur.execute("INSERT INTO transactions (id, type) VALUES (%s, 'transfer')", (tx_id,))
            cur.execute(
                """
                INSERT INTO entries (transaction_id, account_id, amount_minor)
                VALUES (%s, %s, -500), (%s, %s, 400)
                """,
                (tx_id, alice_id, tx_id, bob_id),
            )
        with pytest.raises(errors.CheckViolation, match="summing to zero"):
            conn.commit()


def test_transaction_without_entries_rejected_on_commit(db_dsn: str) -> None:
    """Deferred zero-sum trigger rejects a transaction with zero entries at commit."""
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            tx_id = uuid.uuid4()
            cur.execute("INSERT INTO transactions (id, type) VALUES (%s, 'transfer')", (tx_id,))
        with pytest.raises(errors.CheckViolation, match="at least 2 entries"):
            conn.commit()


def test_entries_are_immutable(db_conn: psycopg.Connection) -> None:
    """UPDATE and DELETE on entries are rejected by the immutability trigger."""
    with db_conn.cursor() as cur:
        alice_id = _create_account(cur, name="Alice", balance_minor=1000)
        bob_id = _create_account(cur, name="Bob", balance_minor=0)
        tx_id = _insert_balanced_transfer(cur, source_id=alice_id, dest_id=bob_id, amount_minor=250)

        cur.execute("SAVEPOINT sp_update_entry")
        with pytest.raises(errors.RestrictViolation, match="entries rows are immutable"):
            cur.execute(
                "UPDATE entries SET amount_minor = -300 WHERE transaction_id = %s", (tx_id,)
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_update_entry")

        cur.execute("SAVEPOINT sp_delete_entry")
        with pytest.raises(errors.RestrictViolation, match="entries rows are immutable"):
            cur.execute("DELETE FROM entries WHERE transaction_id = %s", (tx_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_delete_entry")


def test_transactions_are_immutable(db_conn: psycopg.Connection) -> None:
    """UPDATE and DELETE on transactions are rejected by the immutability trigger."""
    with db_conn.cursor() as cur:
        alice_id = _create_account(cur, name="Alice", balance_minor=1000)
        bob_id = _create_account(cur, name="Bob", balance_minor=0)
        tx_id = _insert_balanced_transfer(cur, source_id=alice_id, dest_id=bob_id, amount_minor=250)

        cur.execute("SAVEPOINT sp_update_tx")
        with pytest.raises(errors.RestrictViolation, match="transactions rows are immutable"):
            cur.execute("UPDATE transactions SET description = 'tampered' WHERE id = %s", (tx_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_update_tx")

        cur.execute("SAVEPOINT sp_delete_tx")
        with pytest.raises(errors.RestrictViolation, match="transactions rows are immutable"):
            cur.execute("DELETE FROM transactions WHERE id = %s", (tx_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_delete_tx")


def test_overdraft_limit_enforced(db_conn: psycopg.Connection) -> None:
    """account_balances rejects balances below -overdraft_limit_minor."""
    with db_conn.cursor() as cur:
        alice_id = _create_account(cur, name="Alice", overdraft_limit_minor=0, balance_minor=500)
        overdraft_id = _create_account(
            cur, name="Margin", overdraft_limit_minor=1000, balance_minor=0
        )

        cur.execute("SAVEPOINT sp_no_overdraft")
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                "UPDATE account_balances SET balance_minor = -1 WHERE account_id = %s",
                (alice_id,),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_no_overdraft")

        # Within configured overdraft limit (-1000) succeeds; -1001 fails.
        cur.execute(
            "UPDATE account_balances SET balance_minor = -1000 WHERE account_id = %s",
            (overdraft_id,),
        )
        cur.execute("SAVEPOINT sp_exceed_overdraft")
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                "UPDATE account_balances SET balance_minor = -1001 WHERE account_id = %s",
                (overdraft_id,),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_exceed_overdraft")


def test_overdraft_limit_must_match_account(db_conn: psycopg.Connection) -> None:
    """account_balances cannot diverge from accounts.overdraft_limit_minor."""
    with db_conn.cursor() as cur:
        account_id = uuid.uuid4()
        cur.execute(
            """
            INSERT INTO accounts (id, name, currency, overdraft_limit_minor)
            VALUES (%s, 'Mismatch', 'USD', 0)
            """,
            (account_id,),
        )
        with pytest.raises(errors.ForeignKeyViolation):
            cur.execute(
                """
                INSERT INTO account_balances (account_id, balance_minor, overdraft_limit_minor)
                VALUES (%s, 0, 500)
                """,
                (account_id,),
            )


def test_zero_value_entry_rejected(db_conn: psycopg.Connection) -> None:
    """Entries with amount_minor = 0 are rejected by CHECK constraint."""
    with db_conn.cursor() as cur:
        alice_id = _create_account(cur, name="Alice", balance_minor=1000)
        tx_id = uuid.uuid4()
        cur.execute("INSERT INTO transactions (id, type) VALUES (%s, 'transfer')", (tx_id,))
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                """
                INSERT INTO entries (transaction_id, account_id, amount_minor)
                VALUES (%s, %s, 0)
                """,
                (tx_id, alice_id),
            )


def test_invalid_foreign_keys_rejected(db_conn: psycopg.Connection) -> None:
    """Foreign keys reject nonexistent transaction_id, account_id, or reversal target."""
    with db_conn.cursor() as cur:
        alice_id = _create_account(cur, name="Alice", balance_minor=1000)
        tx_id = uuid.uuid4()
        cur.execute("INSERT INTO transactions (id, type) VALUES (%s, 'transfer')", (tx_id,))

        cur.execute("SAVEPOINT sp_bad_tx")
        with pytest.raises(errors.ForeignKeyViolation):
            cur.execute(
                """
                INSERT INTO entries (transaction_id, account_id, amount_minor)
                VALUES (%s, %s, 100)
                """,
                (uuid.uuid4(), alice_id),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_tx")

        cur.execute("SAVEPOINT sp_bad_account")
        with pytest.raises(errors.ForeignKeyViolation):
            cur.execute(
                """
                INSERT INTO entries (transaction_id, account_id, amount_minor)
                VALUES (%s, %s, 100)
                """,
                (tx_id, uuid.uuid4()),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_account")

        cur.execute("SAVEPOINT sp_bad_reversal")
        with pytest.raises(errors.ForeignKeyViolation):
            cur.execute(
                """
                INSERT INTO transactions (id, type, reverses_transaction_id)
                VALUES (%s, 'reversal', %s)
                """,
                (uuid.uuid4(), uuid.uuid4()),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_reversal")


def test_account_and_transaction_check_and_unique_constraints(
    db_conn: psycopg.Connection,
) -> None:
    """Verify CHECK and UNIQUE constraints across accounts, transactions, and idempotency_keys."""
    with db_conn.cursor() as cur:
        cur.execute("SAVEPOINT sp_bad_currency")
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                "INSERT INTO accounts (id, name, currency) VALUES (%s, 'Bad', 'usd')",
                (uuid.uuid4(),),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_currency")

        cur.execute("SAVEPOINT sp_bad_status")
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                """
                INSERT INTO accounts (id, name, currency, status)
                VALUES (%s, 'Bad', 'USD', 'deleted')
                """,
                (uuid.uuid4(),),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_status")

        cur.execute("SAVEPOINT sp_bad_tx_type")
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                "INSERT INTO transactions (id, type) VALUES (%s, 'magic')",
                (uuid.uuid4(),),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_tx_type")

        cur.execute("SAVEPOINT sp_self_reversal")
        self_id = uuid.uuid4()
        with pytest.raises(errors.CheckViolation):
            cur.execute(
                """
                INSERT INTO transactions (id, type, reverses_transaction_id)
                VALUES (%s, 'reversal', %s)
                """,
                (self_id, self_id),
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_self_reversal")

        cur.execute(
            """
            INSERT INTO idempotency_keys (client_id, key, request_hash)
            VALUES ('client-1', 'key-1', 'hash-a')
            """
        )
        cur.execute("SAVEPOINT sp_dup_idem")
        with pytest.raises(errors.UniqueViolation):
            cur.execute(
                """
                INSERT INTO idempotency_keys (client_id, key, request_hash)
                VALUES ('client-1', 'key-1', 'hash-b')
                """
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_dup_idem")


def test_restricted_ledger_app_role_permissions(db_conn: psycopg.Connection) -> None:
    """Restricted ledger_app role can insert/select ledger history but cannot update or delete."""
    with db_conn.cursor() as cur:
        alice_id = _create_account(cur, name="Alice", balance_minor=1000)
        bob_id = _create_account(cur, name="Bob", balance_minor=0)
        tx_id = _insert_balanced_transfer(cur, source_id=alice_id, dest_id=bob_id, amount_minor=100)

        cur.execute("SET LOCAL ROLE ledger_app")

        # Allowed: SELECT and INSERT on transactions/entries
        cur.execute("SELECT COUNT(*) FROM entries WHERE transaction_id = %s", (tx_id,))
        count_row = cur.fetchone()
        assert count_row is not None and count_row[0] == 2

        # Forbidden by table privileges: UPDATE/DELETE on entries and transactions
        cur.execute("SAVEPOINT sp_role_update_entry")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute(
                "UPDATE entries SET amount_minor = -200 WHERE transaction_id = %s", (tx_id,)
            )
        cur.execute("ROLLBACK TO SAVEPOINT sp_role_update_entry")

        cur.execute("SAVEPOINT sp_role_delete_entry")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("DELETE FROM entries WHERE transaction_id = %s", (tx_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_role_delete_entry")

        cur.execute("SAVEPOINT sp_role_update_tx")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("UPDATE transactions SET description = 'x' WHERE id = %s", (tx_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_role_update_tx")

        cur.execute("SAVEPOINT sp_role_delete_tx")
        with pytest.raises(errors.InsufficientPrivilege):
            cur.execute("DELETE FROM transactions WHERE id = %s", (tx_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_role_delete_tx")
