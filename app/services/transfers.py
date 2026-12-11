"""Transfer use case coordinating domain validation and persistence operations."""

import uuid
from dataclasses import dataclass

import psycopg
from psycopg_pool import ConnectionPool

from app.db.repositories import (
    AccountBalance,
    AccountBalanceRepository,
    AccountRepository,
    EntryRepository,
    TransactionRepository,
)
from app.db.transaction import transaction_scope
from app.domain.entities import Account, Entry, Transaction, TransactionType
from app.domain.money import Money
from app.domain.validation import validate_transfer
from app.observability.events import log_financial_operation
from app.services.accounts import AccountConsistencyError, AccountNotFoundError
from app.services.idempotency import (
    IdempotencyContext,
    StoredHttpResponse,
    claim_idempotency_response,
    store_idempotency_response,
)


class TransferConflictError(RuntimeError):
    """Raised when a transaction conflicts with an existing persisted record."""


class TransferIntegrityError(RuntimeError):
    """Raised when PostgreSQL rejects a transfer on a ledger integrity constraint."""


@dataclass(frozen=True, slots=True)
class TransferResult:
    """Transfer details returned by the application service."""

    transaction: Transaction
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: Money


class TransferService:
    """Single-threaded, atomic money transfer use case."""

    def __init__(self, pool: ConnectionPool[psycopg.Connection]) -> None:
        self._pool = pool

    def transfer(
        self,
        *,
        source_account_id: uuid.UUID,
        destination_account_id: uuid.UUID,
        amount_minor: int,
        description: str | None = None,
    ) -> TransferResult:
        """Validate, post, and persist a balanced transfer in one database transaction."""
        result = self._execute_transfer(
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            amount_minor=amount_minor,
            description=description,
            idempotency=None,
        )
        if isinstance(result, StoredHttpResponse):
            raise RuntimeError("A non-idempotent transfer returned a stored response.")
        log_financial_operation("transfer", result.transaction.id)
        return result

    def transfer_idempotent(
        self,
        *,
        source_account_id: uuid.UUID,
        destination_account_id: uuid.UUID,
        amount_minor: int,
        description: str | None,
        idempotency: IdempotencyContext[TransferResult],
    ) -> StoredHttpResponse:
        """Return the prior response or atomically store one with a new transfer."""
        result = self._execute_transfer(
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            amount_minor=amount_minor,
            description=description,
            idempotency=idempotency,
        )
        if not isinstance(result, StoredHttpResponse):
            raise RuntimeError("An idempotent transfer did not return its stored response.")
        log_financial_operation("transfer", uuid.UUID(str(result.body["id"])))
        return result

    def _execute_transfer(
        self,
        *,
        source_account_id: uuid.UUID,
        destination_account_id: uuid.UUID,
        amount_minor: int,
        description: str | None,
        idempotency: IdempotencyContext[TransferResult] | None,
    ) -> TransferResult | StoredHttpResponse:
        try:
            with transaction_scope(self._pool) as connection:
                if idempotency is not None:
                    replay = claim_idempotency_response(connection, idempotency)
                    if replay is not None:
                        return replay

                result = self._post_transfer(
                    connection,
                    source_account_id=source_account_id,
                    destination_account_id=destination_account_id,
                    amount_minor=amount_minor,
                    description=description,
                )
                if idempotency is not None:
                    response_body = idempotency.response_factory(result)
                    return store_idempotency_response(connection, idempotency, response_body)
                return result
        except psycopg.errors.UniqueViolation as exc:
            raise TransferConflictError("A conflicting transaction record already exists.") from exc
        except psycopg.errors.CheckViolation as exc:
            raise TransferIntegrityError(
                "The transfer violates a ledger database constraint."
            ) from exc

    def _post_transfer(
        self,
        connection: psycopg.Connection,
        *,
        source_account_id: uuid.UUID,
        destination_account_id: uuid.UUID,
        amount_minor: int,
        description: str | None,
    ) -> TransferResult:
        """Apply the transfer while its caller owns the encompassing transaction."""
        source = AccountRepository.get_by_id(connection, source_account_id)
        destination = AccountRepository.get_by_id(connection, destination_account_id)
        if source is None:
            raise AccountNotFoundError(f"Account {source_account_id} does not exist.")
        if destination is None:
            raise AccountNotFoundError(f"Account {destination_account_id} does not exist.")

        balances = AccountBalanceRepository.lock_by_account_ids(
            connection, (source_account_id, destination_account_id)
        )
        balances_by_id = {balance.account_id: balance for balance in balances}
        source_balance = balances_by_id.get(source_account_id)
        destination_balance = balances_by_id.get(destination_account_id)
        if source_balance is None or destination_balance is None:
            raise AccountConsistencyError("An account is missing its balance row.")

        amount = Money(amount_minor=amount_minor, currency=source.currency).require_positive()
        validate_transfer(
            source=source,
            destination=destination,
            amount=amount,
            source_balance_minor=source_balance.balance_minor,
        )

        new_source_balance = Money(source_balance.balance_minor, source.currency) - amount
        new_destination_balance = (
            Money(destination_balance.balance_minor, destination.currency) + amount
        )
        transaction_id = uuid.uuid4()
        transaction = Transaction(
            id=transaction_id,
            type=TransactionType.TRANSFER,
            description=description,
            entries=(
                Entry(transaction_id, source_account_id, -amount),
                Entry(transaction_id, destination_account_id, amount),
            ),
        )

        TransactionRepository.create(connection, transaction)
        EntryRepository.create_many(connection, transaction.entries)
        self._update_balance(connection, source, new_source_balance, source_balance)
        self._update_balance(connection, destination, new_destination_balance, destination_balance)

        persisted_transaction = TransactionRepository.get_by_id(connection, transaction_id)
        if persisted_transaction is None:
            raise TransferIntegrityError("The transfer transaction could not be reloaded.")
        return TransferResult(
            transaction=persisted_transaction,
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            amount=amount,
        )

    @staticmethod
    def _update_balance(
        connection: psycopg.Connection,
        account: Account,
        new_balance: Money,
        current_balance: AccountBalance,
    ) -> None:
        """Persist a validated balance change or fail the surrounding transaction."""
        updated = AccountBalanceRepository.update_balance(
            connection, account.id, new_balance.amount_minor
        )
        if updated is None:
            raise AccountConsistencyError(
                f"Account {current_balance.account_id} has no balance row."
            )
