"""Parameterized Psycopg repositories for the ledger schema."""

import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import cast

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.domain.entities import Account, AccountStatus, Entry, Transaction, TransactionType
from app.domain.money import Money
from app.observability.metrics import observe_lock_wait

Row = dict[str, object]


def _row(cursor: psycopg.Cursor[Row]) -> Row | None:
    """Fetch a dictionary row with a type suitable for mapping into domain objects."""
    return cursor.fetchone()


def _account_from_row(row: Row) -> Account:
    return Account(
        id=cast(uuid.UUID, row["id"]),
        name=cast(str, row["name"]),
        currency=cast(str, row["currency"]),
        overdraft_limit_minor=cast(int, row["overdraft_limit_minor"]),
        status=AccountStatus(cast(str, row["status"])),
        is_system=cast(bool, row["is_system"]),
        created_at=cast(datetime, row["created_at"]),
    )


@dataclass(frozen=True, slots=True)
class AccountBalance:
    """Persisted balance snapshot corresponding to an account."""

    account_id: uuid.UUID
    balance_minor: int
    overdraft_limit_minor: int
    version: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Stored idempotency request and optional response fields."""

    client_id: str
    key: str
    request_hash: str
    response_status: int | None
    response_body: Mapping[str, object] | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class IdempotencyClaim:
    """A newly reserved key or the existing record that won its unique-key race."""

    record: IdempotencyRecord
    is_new: bool


def _balance_from_row(row: Row) -> AccountBalance:
    return AccountBalance(
        account_id=cast(uuid.UUID, row["account_id"]),
        balance_minor=cast(int, row["balance_minor"]),
        overdraft_limit_minor=cast(int, row["overdraft_limit_minor"]),
        version=cast(int, row["version"]),
        updated_at=cast(datetime, row["updated_at"]),
    )


class AccountRepository:
    """Persistence operations for accounts."""

    @staticmethod
    def create(connection: psycopg.Connection, account: Account) -> Account:
        """Insert an account; create its balance row separately in the same transaction."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                INSERT INTO accounts (id, name, currency, overdraft_limit_minor, status, is_system)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, name, currency, overdraft_limit_minor, status, is_system, created_at
                """,
                (
                    account.id,
                    account.name,
                    account.currency,
                    account.overdraft_limit_minor,
                    account.status.value,
                    account.is_system,
                ),
            )
            row = _row(cursor)
        if row is None:
            raise psycopg.DatabaseError("Account insert returned no row.")
        return _account_from_row(row)

    @staticmethod
    def get_by_id(connection: psycopg.Connection, account_id: uuid.UUID) -> Account | None:
        """Fetch an account by its UUID."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT id, name, currency, overdraft_limit_minor, status, is_system, created_at
                FROM accounts
                WHERE id = %s
                """,
                (account_id,),
            )
            row = _row(cursor)
        return None if row is None else _account_from_row(row)

    @staticmethod
    def get_system_account(connection: psycopg.Connection, currency: str) -> Account | None:
        """Find the existing cash-in/out system account for a currency, if seeded."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT id, name, currency, overdraft_limit_minor, status, is_system, created_at
                FROM accounts
                WHERE is_system = TRUE AND name = %s AND currency = %s
                """,
                ("cash-in/out", currency),
            )
            row = _row(cursor)
        return None if row is None else _account_from_row(row)


class AccountBalanceRepository:
    """Persistence operations for materialized account balances and row locks."""

    @staticmethod
    def create_for_account(
        connection: psycopg.Connection, account_id: uuid.UUID, *, balance_minor: int = 0
    ) -> AccountBalance | None:
        """Create a balance row using the overdraft limit configured on its account."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                INSERT INTO account_balances (account_id, balance_minor, overdraft_limit_minor)
                SELECT id, %s, overdraft_limit_minor
                FROM accounts
                WHERE id = %s
                RETURNING account_id, balance_minor, overdraft_limit_minor, version, updated_at
                """,
                (balance_minor, account_id),
            )
            row = _row(cursor)
        return None if row is None else _balance_from_row(row)

    @staticmethod
    def get_by_account_id(
        connection: psycopg.Connection, account_id: uuid.UUID
    ) -> AccountBalance | None:
        """Fetch a balance row without locking it."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT account_id, balance_minor, overdraft_limit_minor, version, updated_at
                FROM account_balances
                WHERE account_id = %s
                """,
                (account_id,),
            )
            row = _row(cursor)
        return None if row is None else _balance_from_row(row)

    @staticmethod
    def update_balance(
        connection: psycopg.Connection, account_id: uuid.UUID, balance_minor: int
    ) -> AccountBalance | None:
        """Update a balance and increment its version, subject to database constraints."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                UPDATE account_balances
                SET balance_minor = %s, version = version + 1, updated_at = now()
                WHERE account_id = %s
                RETURNING account_id, balance_minor, overdraft_limit_minor, version, updated_at
                """,
                (balance_minor, account_id),
            )
            row = _row(cursor)
        return None if row is None else _balance_from_row(row)

    @staticmethod
    def lock_by_account_ids(
        connection: psycopg.Connection, account_ids: Iterable[uuid.UUID]
    ) -> tuple[AccountBalance, ...]:
        """Lock requested balance rows in UUID order to avoid opposite-order deadlocks.

        Missing IDs are omitted from the returned tuple; callers can compare the returned IDs
        with their request and decide how to report missing accounts.
        """
        ordered_ids = tuple(sorted(set(account_ids), key=lambda account_id: account_id.int))
        if not ordered_ids:
            return ()

        started = time.perf_counter()
        try:
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    """
                    SELECT account_id, balance_minor, overdraft_limit_minor, version, updated_at
                    FROM account_balances
                    WHERE account_id = ANY(%s)
                    ORDER BY account_id
                    FOR UPDATE
                    """,
                    (list(ordered_ids),),
                )
                rows = cast(list[Row], cursor.fetchall())
        finally:
            observe_lock_wait("account_balance", time.perf_counter() - started)
        return tuple(_balance_from_row(row) for row in rows)


class EntryRepository:
    """Persistence operations for immutable ledger entries."""

    @staticmethod
    def create_many(connection: psycopg.Connection, entries: Iterable[Entry]) -> tuple[Entry, ...]:
        """Insert entry lines and return their database IDs and timestamps."""
        created: list[Entry] = []
        with connection.cursor(row_factory=dict_row) as cursor:
            for entry in entries:
                cursor.execute(
                    """
                    INSERT INTO entries (transaction_id, account_id, amount_minor)
                    VALUES (%s, %s, %s)
                    RETURNING id, created_at
                    """,
                    (entry.transaction_id, entry.account_id, entry.amount.amount_minor),
                )
                row = _row(cursor)
                if row is None:
                    raise psycopg.DatabaseError("Entry insert returned no row.")
                created.append(
                    Entry(
                        transaction_id=entry.transaction_id,
                        account_id=entry.account_id,
                        amount=entry.amount,
                        id=cast(int, row["id"]),
                        created_at=cast(datetime, row["created_at"]),
                    )
                )
        return tuple(created)

    @staticmethod
    def get_for_transaction(
        connection: psycopg.Connection, transaction_id: uuid.UUID
    ) -> tuple[Entry, ...]:
        """Fetch a transaction's entries with currency from their account rows."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT e.id, e.transaction_id, e.account_id, e.amount_minor, e.created_at,
                       a.currency
                FROM entries AS e
                JOIN accounts AS a ON a.id = e.account_id
                WHERE e.transaction_id = %s
                ORDER BY e.id
                """,
                (transaction_id,),
            )
            rows = cast(list[Row], cursor.fetchall())
        return tuple(
            Entry(
                id=cast(int, row["id"]),
                transaction_id=cast(uuid.UUID, row["transaction_id"]),
                account_id=cast(uuid.UUID, row["account_id"]),
                amount=Money(cast(int, row["amount_minor"]), cast(str, row["currency"])),
                created_at=cast(datetime, row["created_at"]),
            )
            for row in rows
        )

    @staticmethod
    def list_for_account(
        connection: psycopg.Connection,
        account_id: uuid.UUID,
        *,
        limit: int,
        cursor_created_at: datetime | None = None,
        cursor_id: int | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        transaction_type: TransactionType | None = None,
    ) -> tuple[tuple[Entry, TransactionType], ...]:
        """Read an account's entry page in descending keyset order."""
        predicates = ["e.account_id = %s"]
        parameters: list[object] = [account_id]
        if from_date is not None:
            predicates.append("e.created_at >= %s")
            parameters.append(from_date)
        if to_date is not None:
            predicates.append("e.created_at < %s")
            parameters.append(to_date)
        if transaction_type is not None:
            predicates.append("t.type = %s")
            parameters.append(transaction_type.value)
        if cursor_created_at is not None and cursor_id is not None:
            predicates.append("(e.created_at, e.id) < (%s, %s)")
            parameters.extend((cursor_created_at, cursor_id))
        parameters.append(limit)

        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                f"""
                SELECT e.id, e.transaction_id, e.account_id, e.amount_minor, e.created_at,
                       a.currency, t.type AS transaction_type
                FROM entries AS e
                JOIN accounts AS a ON a.id = e.account_id
                JOIN transactions AS t ON t.id = e.transaction_id
                WHERE {' AND '.join(predicates)}
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT %s
                """,
                parameters,
            )
            rows = cast(list[Row], cursor.fetchall())
        return tuple(
            (
                Entry(
                    id=cast(int, row["id"]),
                    transaction_id=cast(uuid.UUID, row["transaction_id"]),
                    account_id=cast(uuid.UUID, row["account_id"]),
                    amount=Money(cast(int, row["amount_minor"]), cast(str, row["currency"])),
                    created_at=cast(datetime, row["created_at"]),
                ),
                TransactionType(cast(str, row["transaction_type"])),
            )
            for row in rows
        )


class TransactionRepository:
    """Persistence operations for immutable transaction headers."""

    @staticmethod
    def create(
        connection: psycopg.Connection,
        transaction: Transaction,
    ) -> uuid.UUID:
        """Insert a transaction header; key state lives in idempotency_keys."""
        metadata = dict(transaction.metadata or {})
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO transactions (
                    id, type, reverses_transaction_id, description, metadata
                )
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    transaction.id,
                    transaction.type.value,
                    transaction.reverses_transaction_id,
                    transaction.description,
                    Jsonb(metadata),
                ),
            )
            row = cursor.fetchone()
        if row is None:
            raise psycopg.DatabaseError("Transaction insert returned no row.")
        return cast(uuid.UUID, row[0])

    @staticmethod
    def get_by_id(
        connection: psycopg.Connection,
        transaction_id: uuid.UUID,
    ) -> Transaction | None:
        """Fetch a transaction and its entries without locking immutable ledger rows."""
        with connection.cursor(row_factory=dict_row) as cursor:
            query = """
                SELECT id, type, reverses_transaction_id, description, metadata, created_at
                FROM transactions
                WHERE id = %s
            """
            cursor.execute(query, (transaction_id,))
            row = _row(cursor)
        if row is None:
            return None

        metadata_value = row["metadata"]
        metadata = cast(Mapping[str, object], metadata_value)
        return Transaction(
            id=cast(uuid.UUID, row["id"]),
            type=TransactionType(cast(str, row["type"])),
            entries=EntryRepository.get_for_transaction(connection, transaction_id),
            reverses_transaction_id=cast(uuid.UUID | None, row["reverses_transaction_id"]),
            description=cast(str | None, row["description"]),
            metadata=metadata,
            created_at=cast(datetime, row["created_at"]),
        )

    @staticmethod
    def lock_for_reversal(connection: psycopg.Connection, transaction_id: uuid.UUID) -> None:
        """Serialize reversal attempts without granting UPDATE on immutable transactions."""
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
            (str(transaction_id),),
        )

    @staticmethod
    def has_reversal(connection: psycopg.Connection, transaction_id: uuid.UUID) -> bool:
        """Return whether a reversal already references the requested transaction."""
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM transactions WHERE reverses_transaction_id = %s
                )
                """,
                (transaction_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise psycopg.DatabaseError("Reversal existence query returned no row.")
        return bool(row[0])


class IdempotencyKeyRepository:
    """Persistence operations for atomic idempotency claims, responses, and cleanup."""

    @staticmethod
    def claim(
        connection: psycopg.Connection,
        *,
        client_id: str,
        key: str,
        request_hash: str,
        retention_seconds: int,
    ) -> IdempotencyClaim:
        """Atomically insert a key or reclaim it only after its retention window expires."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                INSERT INTO idempotency_keys (client_id, key, request_hash)
                VALUES (%s, %s, %s)
                ON CONFLICT (client_id, key) DO UPDATE
                SET request_hash = EXCLUDED.request_hash,
                    response_status = NULL,
                    response_body = NULL,
                    created_at = now()
                WHERE idempotency_keys.created_at
                    < now() - (%s * INTERVAL '1 second')
                RETURNING client_id, key, request_hash, response_status, response_body, created_at
                """,
                (client_id, key, request_hash, retention_seconds),
            )
            row = _row(cursor)
        if row is not None:
            return IdempotencyClaim(record=_idempotency_from_row(row), is_new=True)

        existing = IdempotencyKeyRepository.get(connection, client_id=client_id, key=key)
        if existing is None:
            raise psycopg.DatabaseError("The idempotency key disappeared during claim.")
        return IdempotencyClaim(record=existing, is_new=False)

    @staticmethod
    def create(
        connection: psycopg.Connection,
        *,
        client_id: str,
        key: str,
        request_hash: str,
    ) -> IdempotencyRecord:
        """Insert a request key before its response is known."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                INSERT INTO idempotency_keys (client_id, key, request_hash)
                VALUES (%s, %s, %s)
                RETURNING client_id, key, request_hash, response_status, response_body, created_at
                """,
                (client_id, key, request_hash),
            )
            row = _row(cursor)
        if row is None:
            raise psycopg.DatabaseError("Idempotency-key insert returned no row.")
        return _idempotency_from_row(row)

    @staticmethod
    def get(
        connection: psycopg.Connection, *, client_id: str, key: str
    ) -> IdempotencyRecord | None:
        """Fetch a stored request key."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT client_id, key, request_hash, response_status, response_body, created_at
                FROM idempotency_keys
                WHERE client_id = %s AND key = %s
                """,
                (client_id, key),
            )
            row = _row(cursor)
        return None if row is None else _idempotency_from_row(row)

    @staticmethod
    def save_response(
        connection: psycopg.Connection,
        *,
        client_id: str,
        key: str,
        response_status: int,
        response_body: Mapping[str, object],
    ) -> IdempotencyRecord | None:
        """Store a response for a key; return None if the key does not exist."""
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                UPDATE idempotency_keys
                SET response_status = %s, response_body = %s
                WHERE client_id = %s AND key = %s
                RETURNING client_id, key, request_hash, response_status, response_body, created_at
                """,
                (response_status, Jsonb(dict(response_body)), client_id, key),
            )
            row = _row(cursor)
        return None if row is None else _idempotency_from_row(row)

    @staticmethod
    def delete_expired(
        connection: psycopg.Connection, *, retention_seconds: int, batch_size: int
    ) -> int:
        """Delete one bounded batch of expired keys without waiting on active claimers."""
        with connection.cursor() as cursor:
            cursor.execute(
                """
                WITH expired AS (
                    SELECT id
                    FROM idempotency_keys
                    WHERE created_at < now() - (%s * INTERVAL '1 second')
                    ORDER BY created_at, id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                DELETE FROM idempotency_keys AS keys
                USING expired
                WHERE keys.id = expired.id
                RETURNING keys.id
                """,
                (retention_seconds, batch_size),
            )
            return len(cursor.fetchall())


def _idempotency_from_row(row: Row) -> IdempotencyRecord:
    response_body_value = row["response_body"]
    response_body = (
        None if response_body_value is None else cast(Mapping[str, object], response_body_value)
    )
    return IdempotencyRecord(
        client_id=cast(str, row["client_id"]),
        key=cast(str, row["key"]),
        request_hash=cast(str, row["request_hash"]),
        response_status=cast(int | None, row["response_status"]),
        response_body=response_body,
        created_at=cast(datetime, row["created_at"]),
    )
