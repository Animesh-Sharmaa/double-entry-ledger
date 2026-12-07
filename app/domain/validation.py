"""Pure domain validation rules for money movements."""

from app.domain.entities import Account, Transaction, TransactionType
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
