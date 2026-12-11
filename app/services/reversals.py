"""Atomic use case for immutable, full financial transaction reversals."""

import uuid
from collections import defaultdict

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
from app.domain.entities import Account, Transaction
from app.domain.money import Money
from app.domain.validation import build_reversal_transaction
from app.observability.events import log_financial_operation
from app.services.accounts import AccountConsistencyError
from app.services.idempotency import (
    IdempotencyContext,
    StoredHttpResponse,
    claim_idempotency_response,
    store_idempotency_response,
)


class ReversalNotFoundError(LookupError):
    """Raised when the requested original transaction does not exist."""


class TransactionAlreadyReversedError(RuntimeError):
    """Raised when the original transaction already has a full reversal."""


class ReversalIntegrityError(RuntimeError):
    """Raised when PostgreSQL rejects a reversal on a ledger integrity constraint."""


class ReversalService:
    """Create one full reversal and update every affected balance atomically."""

    def __init__(self, pool: ConnectionPool[psycopg.Connection]) -> None:
        self._pool = pool

    def reverse(
        self,
        *,
        transaction_id: uuid.UUID,
        description: str | None = None,
    ) -> Transaction:
        """Reverse an original transaction without using the idempotency API wrapper."""
        result = self._execute(
            transaction_id=transaction_id,
            description=description,
            idempotency=None,
        )
        if isinstance(result, StoredHttpResponse):
            raise RuntimeError("A non-idempotent reversal returned a stored response.")
        log_financial_operation("reversal", result.id)
        return result

    def reverse_idempotent(
        self,
        *,
        transaction_id: uuid.UUID,
        description: str | None,
        idempotency: IdempotencyContext[Transaction],
    ) -> StoredHttpResponse:
        """Replay or create a reversal, storing the response in the same transaction."""
        result = self._execute(
            transaction_id=transaction_id,
            description=description,
            idempotency=idempotency,
        )
        if not isinstance(result, StoredHttpResponse):
            raise RuntimeError("An idempotent reversal did not return its stored response.")
        log_financial_operation("reversal", uuid.UUID(str(result.body["id"])))
        return result

    def _execute(
        self,
        *,
        transaction_id: uuid.UUID,
        description: str | None,
        idempotency: IdempotencyContext[Transaction] | None,
    ) -> Transaction | StoredHttpResponse:
        try:
            with transaction_scope(self._pool) as connection:
                if idempotency is not None:
                    replay = claim_idempotency_response(connection, idempotency)
                    if replay is not None:
                        return replay

                TransactionRepository.lock_for_reversal(connection, transaction_id)
                original = TransactionRepository.get_by_id(connection, transaction_id)
                if original is None:
                    raise ReversalNotFoundError(f"Transaction {transaction_id} does not exist.")
                if TransactionRepository.has_reversal(connection, transaction_id):
                    raise TransactionAlreadyReversedError(
                        f"Transaction {transaction_id} has already been reversed."
                    )

                reversal = build_reversal_transaction(
                    original, reversal_id=uuid.uuid4(), description=description
                )
                self._post_reversal(connection, original, reversal)
                persisted = TransactionRepository.get_by_id(connection, reversal.id)
                if persisted is None:
                    raise ReversalIntegrityError("The reversal transaction could not be reloaded.")

                if idempotency is not None:
                    response_body = idempotency.response_factory(persisted)
                    return store_idempotency_response(connection, idempotency, response_body)
                return persisted
        except psycopg.errors.UniqueViolation as exc:
            raise TransactionAlreadyReversedError(
                f"Transaction {transaction_id} has already been reversed."
            ) from exc
        except psycopg.errors.CheckViolation as exc:
            raise ReversalIntegrityError(
                "The reversal violates a ledger database constraint."
            ) from exc

    @staticmethod
    def _post_reversal(
        connection: psycopg.Connection,
        original: Transaction,
        reversal: Transaction,
    ) -> None:
        """Lock and update all account balances before the enclosing transaction commits."""
        accounts: dict[uuid.UUID, Account] = {}
        for entry in original.entries:
            if entry.account_id not in accounts:
                account = AccountRepository.get_by_id(connection, entry.account_id)
                if account is None:
                    raise AccountConsistencyError(
                        f"Entry account {entry.account_id} does not exist."
                    )
                accounts[entry.account_id] = account

        balances = AccountBalanceRepository.lock_by_account_ids(connection, accounts)
        balances_by_id = {balance.account_id: balance for balance in balances}
        if set(balances_by_id) != set(accounts):
            raise AccountConsistencyError("An affected account is missing its balance row.")

        deltas: defaultdict[uuid.UUID, Money] = defaultdict(
            lambda: Money.zero(original.entries[0].amount.currency)
        )
        for entry in reversal.entries:
            deltas[entry.account_id] = deltas[entry.account_id] + entry.amount

        updated_balances: list[tuple[Account, AccountBalance, Money]] = []
        for account_id, account in accounts.items():
            account.ensure_active()
            balance = balances_by_id[account_id]
            delta = deltas[account_id]
            if delta.is_negative():
                account.ensure_sufficient_funds(-delta, balance.balance_minor)
            updated_balances.append(
                (account, balance, Money(balance.balance_minor, account.currency) + delta)
            )

        TransactionRepository.create(connection, reversal)
        EntryRepository.create_many(connection, reversal.entries)
        for account, current, new_balance in updated_balances:
            updated = AccountBalanceRepository.update_balance(
                connection, account.id, new_balance.amount_minor
            )
            if updated is None:
                raise AccountConsistencyError(f"Account {current.account_id} has no balance row.")
