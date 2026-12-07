"""Pure Python domain entities, identifiers, and enumerations."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.exceptions import (
    CurrencyMismatchError,
    InsufficientFundsError,
    InvalidAccountStateError,
    InvalidAmountError,
    InvalidTransactionError,
    ValidationError,
)
from app.domain.money import BIGINT_MAX, Money, validate_currency

AccountId = uuid.UUID
TransactionId = uuid.UUID


class AccountStatus(StrEnum):
    """Lifecycle states of a ledger account."""

    ACTIVE = "active"
    FROZEN = "frozen"
    CLOSED = "closed"


class TransactionType(StrEnum):
    """Supported ledger transaction categories."""

    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    TRANSFER = "transfer"
    REVERSAL = "reversal"


@dataclass(frozen=True, slots=True)
class Account:
    """Domain representation of a ledger account."""

    id: AccountId
    name: str
    currency: str
    overdraft_limit_minor: int = 0
    status: AccountStatus = AccountStatus.ACTIVE
    is_system: bool = False
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, uuid.UUID):
            raise ValidationError("Account id must be a UUID.")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValidationError("Account name must be a non-empty string.")
        validate_currency(self.currency)
        if isinstance(self.overdraft_limit_minor, bool) or not isinstance(
            self.overdraft_limit_minor, int
        ):
            raise InvalidAmountError("Overdraft limit must be an integer in minor units.")
        if self.overdraft_limit_minor < 0 or self.overdraft_limit_minor > BIGINT_MAX:
            raise InvalidAmountError(
                "Overdraft limit must be between 0 and signed 64-bit integer max."
            )
        if not isinstance(self.status, AccountStatus):
            raise ValidationError(f"Invalid account status: {self.status!r}.")

    def ensure_active(self) -> None:
        """Raise InvalidAccountStateError if the account is not active."""
        if self.status is not AccountStatus.ACTIVE:
            raise InvalidAccountStateError(
                f"Account {self.id} is {self.status.value} and cannot participate in movements."
            )

    def ensure_sufficient_funds(self, debit_amount: Money, current_balance_minor: int) -> None:
        """Verify that debiting debit_amount does not breach the overdraft limit."""
        debit_amount.require_positive()
        if debit_amount.currency != self.currency:
            raise CurrencyMismatchError(
                f"Account {self.id} uses {self.currency}, cannot debit {debit_amount.currency}."
            )
        if isinstance(current_balance_minor, bool) or not isinstance(current_balance_minor, int):
            raise InvalidAmountError("Current balance must be an integer in minor units.")
        projected_balance = current_balance_minor - debit_amount.amount_minor
        if projected_balance < -self.overdraft_limit_minor:
            raise InsufficientFundsError(
                f"Account {self.id} has insufficient funds for debit of "
                f"{debit_amount.amount_minor} {debit_amount.currency}."
            )


@dataclass(frozen=True, slots=True)
class Entry:
    """Single immutable double-entry posting line."""

    transaction_id: TransactionId
    account_id: AccountId
    amount: Money
    id: int | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.transaction_id, uuid.UUID):
            raise ValidationError("Entry transaction_id must be a UUID.")
        if not isinstance(self.account_id, uuid.UUID):
            raise ValidationError("Entry account_id must be a UUID.")
        if not isinstance(self.amount, Money):
            raise ValidationError("Entry amount must be a Money instance.")
        self.amount.require_non_zero()


@dataclass(frozen=True, slots=True)
class Transaction:
    """Immutable business event grouping balanced ledger entries."""

    id: TransactionId
    type: TransactionType
    entries: tuple[Entry, ...]
    reverses_transaction_id: TransactionId | None = None
    description: str | None = None
    metadata: Mapping[str, object] | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, uuid.UUID):
            raise ValidationError("Transaction id must be a UUID.")
        if not isinstance(self.type, TransactionType):
            raise ValidationError(f"Invalid transaction type: {self.type!r}.")
        if len(self.entries) < 2:
            raise InvalidTransactionError("A transaction must contain at least 2 entries.")

        if self.reverses_transaction_id is not None:
            if not isinstance(self.reverses_transaction_id, uuid.UUID):
                raise ValidationError("reverses_transaction_id must be a UUID.")
            if self.reverses_transaction_id == self.id:
                raise InvalidTransactionError("A transaction cannot reverse itself.")

        if self.type is TransactionType.REVERSAL and self.reverses_transaction_id is None:
            raise InvalidTransactionError(
                "Reversal transactions must reference reverses_transaction_id."
            )
        if self.type is not TransactionType.REVERSAL and self.reverses_transaction_id is not None:
            raise InvalidTransactionError(
                "Only reversal transactions may set reverses_transaction_id."
            )

        expected_currency = self.entries[0].amount.currency
        total = Money.zero(expected_currency)
        for entry in self.entries:
            if entry.transaction_id != self.id:
                raise InvalidTransactionError(
                    f"Entry references transaction {entry.transaction_id}, expected {self.id}."
                )
            total = total + entry.amount

        if not total.is_zero():
            raise InvalidTransactionError(
                f"Transaction entries must sum to zero (got {total.amount_minor} {total.currency})."
            )
