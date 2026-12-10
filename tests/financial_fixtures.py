"""Reusable PostgreSQL fixtures that create ledger-valid starting balances."""

import atexit
import uuid
from dataclasses import replace

import psycopg
from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.db.repositories import AccountBalanceRepository, AccountRepository
from app.db.transaction import transaction_scope
from app.domain.entities import Account, AccountStatus
from app.domain.exceptions import InvalidAmountError
from app.services.ledger import LedgerMovementService
from psycopg_pool import ConnectionPool

_TEST_POOL: ConnectionPool[psycopg.Connection] | None = None


def _pool() -> ConnectionPool[psycopg.Connection]:
    global _TEST_POOL
    if _TEST_POOL is None:
        _TEST_POOL = create_pool(Settings())
        _TEST_POOL.open(wait=True, timeout=5.0)
    return _TEST_POOL


@atexit.register
def _close_test_pool() -> None:
    if _TEST_POOL is not None:
        close_pool(_TEST_POOL)


def create_financial_test_account(
    *,
    name_prefix: str,
    balance_minor: int = 0,
    currency: str = "USD",
    overdraft_limit_minor: int = 0,
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    """Create an account and represent any starting value with a posted movement.

    Positive starting balances are deposits from the configured cash-in/out account;
    negative starting balances are withdrawals within the account's overdraft limit.
    """
    if balance_minor < -overdraft_limit_minor:
        raise InvalidAmountError("Test opening balance exceeds the configured overdraft limit.")

    pool = _pool()
    initial_status = AccountStatus.ACTIVE if balance_minor else status
    account = Account(
        id=uuid.uuid4(),
        name=f"{name_prefix}-{uuid.uuid4()}",
        currency=currency,
        overdraft_limit_minor=overdraft_limit_minor,
        status=initial_status,
    )
    with transaction_scope(pool) as connection:
        created = AccountRepository.create(connection, account)
        balance = AccountBalanceRepository.create_for_account(connection, account.id)
        if balance is None:
            raise RuntimeError("Test account balance row was not created.")

    if balance_minor > 0:
        LedgerMovementService(pool).deposit(
            account_id=account.id,
            amount_minor=balance_minor,
            description="test fixture opening funds",
        )
    elif balance_minor < 0:
        LedgerMovementService(pool).withdraw(
            account_id=account.id,
            amount_minor=-balance_minor,
            description="test fixture opening overdraft",
        )

    if status is not initial_status:
        with transaction_scope(pool) as connection:
            connection.execute(
                "UPDATE accounts SET status = %s WHERE id = %s",
                (status.value, account.id),
            )
        created = replace(created, status=status)
    return created
