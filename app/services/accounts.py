"""Account use cases coordinating domain validation and persistence operations."""

from uuid import UUID, uuid4

import psycopg
from psycopg_pool import ConnectionPool

from app.db.repositories import (
    AccountBalance,
    AccountBalanceRepository,
    AccountRepository,
)
from app.db.transaction import DatabaseUnavailableError, transaction_scope
from app.domain.entities import Account


class AccountNotFoundError(LookupError):
    """Raised when an account requested by ID does not exist."""


class AccountConflictError(RuntimeError):
    """Raised when database uniqueness or relationship constraints conflict."""


class AccountDataError(ValueError):
    """Raised when account data violates a database check constraint."""


class AccountConsistencyError(RuntimeError):
    """Raised when an account is missing its required balance row."""


class AccountService:
    """Application-level use cases for creating and reading ledger accounts."""

    def __init__(self, pool: ConnectionPool[psycopg.Connection]) -> None:
        self._pool = pool

    def create_account(
        self, *, name: str, currency: str, overdraft_limit_minor: int = 0
    ) -> Account:
        """Create an account and its zeroed balance row atomically."""
        account = Account(
            id=uuid4(),
            name=name,
            currency=currency,
            overdraft_limit_minor=overdraft_limit_minor,
        )
        try:
            with transaction_scope(self._pool) as connection:
                created_account = AccountRepository.create(connection, account)
                balance = AccountBalanceRepository.create_for_account(connection, account.id)
                if balance is None:
                    raise AccountConsistencyError(
                        "The account balance row could not be created for the new account."
                    )
        except psycopg.errors.UniqueViolation as exc:
            raise AccountConflictError("An account with conflicting data already exists.") from exc
        except (psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation) as exc:
            raise AccountDataError("The account data violates a database constraint.") from exc
        except DatabaseUnavailableError:
            raise
        return created_account

    def get_account(self, account_id: UUID) -> Account:
        """Return an account or raise AccountNotFoundError."""
        with transaction_scope(self._pool) as connection:
            account = AccountRepository.get_by_id(connection, account_id)
        if account is None:
            raise AccountNotFoundError(f"Account {account_id} does not exist.")
        return account

    def get_balance(self, account_id: UUID) -> tuple[Account, AccountBalance]:
        """Return the account and its stored balance without recalculating or changing it."""
        with transaction_scope(self._pool) as connection:
            account = AccountRepository.get_by_id(connection, account_id)
            if account is None:
                raise AccountNotFoundError(f"Account {account_id} does not exist.")
            balance = AccountBalanceRepository.get_by_account_id(connection, account_id)
        if balance is None:
            raise AccountConsistencyError(f"Account {account_id} has no balance row.")
        return account, balance
