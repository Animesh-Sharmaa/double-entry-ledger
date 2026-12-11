"""Deposit, withdrawal, and ledger read use cases."""

import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg_pool import ConnectionPool

from app.db.repositories import (
    AccountBalance,
    AccountBalanceRepository,
    AccountRepository,
    EntryRepository,
    TransactionRepository,
)
from app.db.transaction import DatabaseUnavailableError, transaction_scope
from app.domain.entities import Account, Entry, Transaction, TransactionType
from app.domain.exceptions import CurrencyMismatchError, InvalidAccountStateError
from app.domain.money import Money
from app.observability.events import log_financial_operation
from app.services.accounts import AccountConsistencyError, AccountNotFoundError
from app.services.idempotency import (
    IdempotencyContext,
    StoredHttpResponse,
    claim_idempotency_response,
    store_idempotency_response,
)


class UnsupportedSystemCurrencyError(ValueError):
    """Raised when no seeded cash-in/out account exists for a currency."""


class LedgerIntegrityError(RuntimeError):
    """Raised when persisted ledger records violate a required invariant."""


class TransactionNotFoundError(LookupError):
    """Raised when a requested transaction does not exist."""


class InvalidEntryCursorError(ValueError):
    """Raised when an entry-history cursor is malformed or invalid."""


class InvalidEntryFilterError(ValueError):
    """Raised when account entry-history date filters are invalid."""


@dataclass(frozen=True, slots=True)
class MovementResult:
    """Committed deposit or withdrawal and its customer-facing account details."""

    transaction: Transaction
    account_id: uuid.UUID
    amount: Money


@dataclass(frozen=True, slots=True)
class EntryCursor:
    """Keyset position for account entry pagination."""

    created_at: datetime
    entry_id: int


@dataclass(frozen=True, slots=True)
class EntryPage:
    """One page of account entries and an optional continuation cursor."""

    items: tuple[tuple[Entry, TransactionType], ...]
    next_cursor: str | None


def encode_entry_cursor(created_at: datetime, entry_id: int) -> str:
    """Encode the descending keyset position as URL-safe base64 JSON."""
    if created_at.tzinfo is None or created_at.utcoffset() is None or entry_id < 1:
        raise InvalidEntryCursorError("Entry cursor position is invalid.")
    payload = json.dumps(
        {"created_at": created_at.isoformat(), "id": entry_id}, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_entry_cursor(value: str) -> EntryCursor:
    """Decode and validate a URL-safe base64 JSON entry position."""
    try:
        padded = value + "=" * (-len(value) % 4)
        payload = base64.b64decode(padded, altchars=b"-_", validate=True)
        data = json.loads(payload)
        if not isinstance(data, dict) or set(data) != {"created_at", "id"}:
            raise ValueError
        created_at = datetime.fromisoformat(data["created_at"])
        entry_id = data["id"]
        if (
            created_at.tzinfo is None
            or created_at.utcoffset() is None
            or isinstance(entry_id, bool)
            or not isinstance(entry_id, int)
            or entry_id < 1
        ):
            raise ValueError
        return EntryCursor(created_at=created_at, entry_id=entry_id)
    except (binascii.Error, json.JSONDecodeError, TypeError, UnicodeError, ValueError) as exc:
        raise InvalidEntryCursorError("The entry cursor is malformed.") from exc


class LedgerMovementService:
    """Post deposits and withdrawals against the seeded cash-in/out account."""

    def __init__(self, pool: ConnectionPool[psycopg.Connection]) -> None:
        self._pool = pool

    def deposit(
        self, *, account_id: uuid.UUID, amount_minor: int, description: str | None = None
    ) -> MovementResult:
        result = self._post(
            account_id=account_id,
            amount_minor=amount_minor,
            transaction_type=TransactionType.DEPOSIT,
            description=description,
        )
        if isinstance(result, StoredHttpResponse):
            raise RuntimeError("A non-idempotent deposit returned a stored response.")
        log_financial_operation("deposit", result.transaction.id)
        return result

    def withdraw(
        self, *, account_id: uuid.UUID, amount_minor: int, description: str | None = None
    ) -> MovementResult:
        result = self._post(
            account_id=account_id,
            amount_minor=amount_minor,
            transaction_type=TransactionType.WITHDRAWAL,
            description=description,
        )
        if isinstance(result, StoredHttpResponse):
            raise RuntimeError("A non-idempotent withdrawal returned a stored response.")
        log_financial_operation("withdrawal", result.transaction.id)
        return result

    def deposit_idempotent(
        self,
        *,
        account_id: uuid.UUID,
        amount_minor: int,
        description: str | None,
        idempotency: IdempotencyContext[MovementResult],
    ) -> StoredHttpResponse:
        result = self._post(
            account_id=account_id,
            amount_minor=amount_minor,
            transaction_type=TransactionType.DEPOSIT,
            description=description,
            idempotency=idempotency,
        )
        if not isinstance(result, StoredHttpResponse):
            raise RuntimeError("An idempotent deposit did not return its stored response.")
        log_financial_operation("deposit", uuid.UUID(str(result.body["id"])))
        return result

    def withdraw_idempotent(
        self,
        *,
        account_id: uuid.UUID,
        amount_minor: int,
        description: str | None,
        idempotency: IdempotencyContext[MovementResult],
    ) -> StoredHttpResponse:
        result = self._post(
            account_id=account_id,
            amount_minor=amount_minor,
            transaction_type=TransactionType.WITHDRAWAL,
            description=description,
            idempotency=idempotency,
        )
        if not isinstance(result, StoredHttpResponse):
            raise RuntimeError("An idempotent withdrawal did not return its stored response.")
        log_financial_operation("withdrawal", uuid.UUID(str(result.body["id"])))
        return result

    def _post(
        self,
        *,
        account_id: uuid.UUID,
        amount_minor: int,
        transaction_type: TransactionType,
        description: str | None,
        idempotency: IdempotencyContext[MovementResult] | None = None,
    ) -> MovementResult | StoredHttpResponse:
        try:
            with transaction_scope(self._pool) as connection:
                if idempotency is not None:
                    replay = claim_idempotency_response(connection, idempotency)
                    if replay is not None:
                        return replay

                account = AccountRepository.get_by_id(connection, account_id)
                if account is None:
                    raise AccountNotFoundError(f"Account {account_id} does not exist.")
                if account.is_system:
                    raise InvalidAccountStateError(
                        "System accounts cannot be used as customer movement accounts."
                    )
                system = AccountRepository.get_system_account(connection, account.currency)
                if system is None:
                    raise UnsupportedSystemCurrencyError(
                        f"No cash-in/out system account is configured for {account.currency}."
                    )
                if not system.is_system:
                    raise LedgerIntegrityError("The cash-in/out account is not a system account.")

                balances = AccountBalanceRepository.lock_by_account_ids(
                    connection, (account.id, system.id)
                )
                balances_by_id = {balance.account_id: balance for balance in balances}
                account_balance = balances_by_id.get(account.id)
                system_balance = balances_by_id.get(system.id)
                if account_balance is None or system_balance is None:
                    raise AccountConsistencyError("An account is missing its balance row.")

                amount = Money(amount_minor, account.currency).require_positive()
                account.ensure_active()
                system.ensure_active()
                if account.currency != system.currency:
                    raise CurrencyMismatchError("Account and cash-in/out currencies do not match.")

                if transaction_type is TransactionType.DEPOSIT:
                    customer_delta, system_delta = amount, -amount
                else:
                    account.ensure_sufficient_funds(amount, account_balance.balance_minor)
                    customer_delta, system_delta = -amount, amount

                transaction_id = uuid.uuid4()
                transaction = Transaction(
                    id=transaction_id,
                    type=transaction_type,
                    description=description,
                    entries=(
                        Entry(transaction_id, account.id, customer_delta),
                        Entry(transaction_id, system.id, system_delta),
                    ),
                )
                TransactionRepository.create(connection, transaction)
                EntryRepository.create_many(connection, transaction.entries)
                self._update_balance(
                    connection,
                    account,
                    account_balance,
                    Money(account_balance.balance_minor, account.currency) + customer_delta,
                )
                self._update_balance(
                    connection,
                    system,
                    system_balance,
                    Money(system_balance.balance_minor, system.currency) + system_delta,
                )
                persisted = TransactionRepository.get_by_id(connection, transaction_id)
                if persisted is None:
                    raise LedgerIntegrityError("The posted transaction could not be reloaded.")
                result = MovementResult(transaction=persisted, account_id=account_id, amount=amount)
                if idempotency is not None:
                    response_body = idempotency.response_factory(result)
                    return store_idempotency_response(connection, idempotency, response_body)
        except psycopg.errors.CheckViolation as exc:
            raise LedgerIntegrityError(
                "The movement violates a ledger database constraint."
            ) from exc
        except psycopg.errors.UniqueViolation as exc:
            raise LedgerIntegrityError(
                "The movement conflicts with an existing ledger record."
            ) from exc
        except DatabaseUnavailableError:
            raise
        return result

    @staticmethod
    def _update_balance(
        connection: psycopg.Connection,
        account: Account,
        current: AccountBalance,
        updated_money: Money,
    ) -> None:
        updated = AccountBalanceRepository.update_balance(
            connection, account.id, updated_money.amount_minor
        )
        if updated is None:
            raise AccountConsistencyError(f"Account {current.account_id} has no balance row.")


class LedgerReadService:
    """Read transaction details and stable account entry pages."""

    def __init__(self, pool: ConnectionPool[psycopg.Connection]) -> None:
        self._pool = pool

    def get_transaction(self, transaction_id: uuid.UUID) -> Transaction:
        with transaction_scope(self._pool) as connection:
            transaction = TransactionRepository.get_by_id(connection, transaction_id)
        if transaction is None:
            raise TransactionNotFoundError(f"Transaction {transaction_id} does not exist.")
        return transaction

    def list_account_entries(
        self,
        account_id: uuid.UUID,
        *,
        limit: int,
        cursor: str | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        transaction_type: TransactionType | None = None,
    ) -> EntryPage:
        if from_date is not None and from_date.tzinfo is None:
            raise InvalidEntryFilterError("from_date must include a timezone.")
        if to_date is not None and to_date.tzinfo is None:
            raise InvalidEntryFilterError("to_date must include a timezone.")
        if from_date is not None and to_date is not None and from_date >= to_date:
            raise InvalidEntryFilterError("from_date must be earlier than to_date.")
        position = decode_entry_cursor(cursor) if cursor is not None else None
        with transaction_scope(self._pool) as connection:
            if AccountRepository.get_by_id(connection, account_id) is None:
                raise AccountNotFoundError(f"Account {account_id} does not exist.")
            rows = EntryRepository.list_for_account(
                connection,
                account_id,
                limit=limit + 1,
                cursor_created_at=None if position is None else position.created_at,
                cursor_id=None if position is None else position.entry_id,
                from_date=from_date,
                to_date=to_date,
                transaction_type=transaction_type,
            )
        has_more = len(rows) > limit
        items = rows[:limit]
        next_cursor = None
        if has_more and items:
            last_entry = items[-1][0]
            if last_entry.created_at is None or last_entry.id is None:
                raise LedgerIntegrityError("An account entry is missing its pagination fields.")
            next_cursor = encode_entry_cursor(last_entry.created_at, last_entry.id)
        return EntryPage(items=items, next_cursor=next_cursor)
