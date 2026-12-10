"""Pure domain validation rules for money movements."""

import uuid

from app.domain.entities import Account, Entry, Transaction, TransactionType
from app.domain.exceptions import (
    CurrencyMismatchError,
    InvalidDomainOperationError,
    InvalidTransactionError,
)
from app.domain.money import Money


def validate_accounts_for_movement(
    source: Account,
    destination: Account,
    amount: Money,
) -> None:
    """Validate that source and destination accounts can move the given Money."""
    if source.id == destination.id:
        raise InvalidTransactionError("Source and destination accounts must be distinct.")

    amount.require_positive()
    source.ensure_active()
    destination.ensure_active()

    if source.currency != destination.currency:
        raise CurrencyMismatchError(
            f"Account currency mismatch: {source.currency} vs {destination.currency}."
        )
    if source.currency != amount.currency:
        raise CurrencyMismatchError(
            f"Transfer currency {amount.currency} does not match "
            f"account currency {source.currency}."
        )


def validate_transfer(
    source: Account,
    destination: Account,
    amount: Money,
    source_balance_minor: int,
) -> None:
    """Validate all domain invariants for a transfer between two accounts."""
    validate_accounts_for_movement(source=source, destination=destination, amount=amount)
    source.ensure_sufficient_funds(debit_amount=amount, current_balance_minor=source_balance_minor)


def validate_reversal_target(original: Transaction) -> None:
    """Validate that an existing transaction is eligible to be reversed."""
    if original.type is TransactionType.REVERSAL:
        raise InvalidDomainOperationError("A reversal transaction cannot be reversed.")


def build_reversal_transaction(
    original: Transaction, *, reversal_id: uuid.UUID, description: str | None = None
) -> Transaction:
    """Create a new immutable transaction with the opposite entries of the original."""
    validate_reversal_target(original)
    return Transaction(
        id=reversal_id,
        type=TransactionType.REVERSAL,
        reverses_transaction_id=original.id,
        description=description,
        entries=tuple(
            Entry(
                transaction_id=reversal_id,
                account_id=entry.account_id,
                amount=-entry.amount,
            )
            for entry in original.entries
        ),
    )
