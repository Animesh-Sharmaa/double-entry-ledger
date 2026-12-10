"""Unit tests for domain entities, validation rules, exceptions, and layer purity."""

import ast
import uuid
from pathlib import Path

import pytest
from app.domain import (
    Account,
    AccountStatus,
    CurrencyMismatchError,
    Entry,
    InsufficientFundsError,
    InvalidAccountStateError,
    InvalidAmountError,
    InvalidDomainOperationError,
    InvalidTransactionError,
    Money,
    Transaction,
    TransactionType,
    ValidationError,
    build_reversal_transaction,
    validate_reversal_target,
    validate_transfer,
)

PROHIBITED_DOMAIN_IMPORTS = {
    "fastapi",
    "starlette",
    "pydantic",
    "pydantic_settings",
    "psycopg",
    "psycopg_pool",
    "alembic",
    "sqlalchemy",
    "httpx",
    "uvicorn",
}


def _make_account(
    *,
    name: str = "Alice",
    currency: str = "USD",
    overdraft_limit_minor: int = 0,
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    return Account(
        id=uuid.uuid4(),
        name=name,
        currency=currency,
        overdraft_limit_minor=overdraft_limit_minor,
        status=status,
    )


def test_domain_layer_has_no_infrastructure_imports() -> None:
    """Every module in app/domain must remain pure Python without framework/DB imports."""
    domain_dir = Path("app/domain")
    for py_file in domain_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_pkg = alias.name.split(".")[0]
                    assert (
                        root_pkg not in PROHIBITED_DOMAIN_IMPORTS
                    ), f"Prohibited import {alias.name!r} in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root_pkg = node.module.split(".")[0]
                assert (
                    root_pkg not in PROHIBITED_DOMAIN_IMPORTS
                ), f"Prohibited import {node.module!r} in {py_file}"


def test_account_construction_validation() -> None:
    """Account validates name, currency, overdraft limit, and status."""
    account = _make_account(name="Main Wallet", currency="USD", overdraft_limit_minor=500)
    assert account.status is AccountStatus.ACTIVE

    with pytest.raises(ValidationError):
        _make_account(name="   ")
    with pytest.raises(ValidationError):
        _make_account(currency="usd")
    with pytest.raises(InvalidAmountError):
        _make_account(overdraft_limit_minor=-1)
    with pytest.raises(InvalidAmountError):
        _make_account(overdraft_limit_minor=True)


def test_entry_rejects_zero_amount() -> None:
    """Entry rejects zero-value Money amounts."""
    with pytest.raises(InvalidAmountError):
        Entry(
            transaction_id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            amount=Money(0, "USD"),
        )


def test_transaction_valid_and_invalid_states() -> None:
    """Transaction enforces zero-sum, minimum entries, matching tx_id, and reversal rules."""
    tx_id = uuid.uuid4()
    alice = _make_account(name="Alice")
    bob = _make_account(name="Bob")

    valid_tx = Transaction(
        id=tx_id,
        type=TransactionType.TRANSFER,
        entries=(
            Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),
            Entry(transaction_id=tx_id, account_id=bob.id, amount=Money(500, "USD")),
        ),
    )
    assert len(valid_tx.entries) == 2

    # Fewer than 2 entries
    with pytest.raises(InvalidTransactionError):
        Transaction(
            id=tx_id,
            type=TransactionType.TRANSFER,
            entries=(Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),),
        )

    # Unbalanced entries
    with pytest.raises(InvalidTransactionError):
        Transaction(
            id=tx_id,
            type=TransactionType.TRANSFER,
            entries=(
                Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),
                Entry(transaction_id=tx_id, account_id=bob.id, amount=Money(400, "USD")),
            ),
        )

    # Entry referencing a different transaction ID
    with pytest.raises(InvalidTransactionError):
        Transaction(
            id=tx_id,
            type=TransactionType.TRANSFER,
            entries=(
                Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),
                Entry(transaction_id=uuid.uuid4(), account_id=bob.id, amount=Money(500, "USD")),
            ),
        )

    # Currency mismatch across entries
    with pytest.raises(CurrencyMismatchError):
        Transaction(
            id=tx_id,
            type=TransactionType.TRANSFER,
            entries=(
                Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),
                Entry(transaction_id=tx_id, account_id=bob.id, amount=Money(500, "EUR")),
            ),
        )

    # Self-reversal
    with pytest.raises(InvalidTransactionError):
        Transaction(
            id=tx_id,
            type=TransactionType.REVERSAL,
            reverses_transaction_id=tx_id,
            entries=(
                Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),
                Entry(transaction_id=tx_id, account_id=bob.id, amount=Money(500, "USD")),
            ),
        )

    # Reversal missing reverses_transaction_id
    with pytest.raises(InvalidTransactionError):
        Transaction(
            id=tx_id,
            type=TransactionType.REVERSAL,
            entries=(
                Entry(transaction_id=tx_id, account_id=alice.id, amount=Money(-500, "USD")),
                Entry(transaction_id=tx_id, account_id=bob.id, amount=Money(500, "USD")),
            ),
        )


def test_validate_transfer_rules() -> None:
    """validate_transfer enforces positive amount, active status, currency, and funds."""
    alice = _make_account(name="Alice", currency="USD", overdraft_limit_minor=0)
    bob = _make_account(name="Bob", currency="USD")
    eur_bob = _make_account(name="Bob EUR", currency="EUR")
    frozen = _make_account(name="Frozen", status=AccountStatus.FROZEN)
    closed = _make_account(name="Closed", status=AccountStatus.CLOSED)
    margin = _make_account(name="Margin", overdraft_limit_minor=500)

    # Valid transfer
    validate_transfer(alice, bob, Money(500, "USD"), source_balance_minor=1000)
    # Valid transfer using overdraft limit
    validate_transfer(margin, bob, Money(500, "USD"), source_balance_minor=0)

    # Same-account transfer rejected
    with pytest.raises(InvalidTransactionError):
        validate_transfer(alice, alice, Money(100, "USD"), source_balance_minor=1000)

    # Non-positive amount rejected
    with pytest.raises(InvalidAmountError):
        validate_transfer(alice, bob, Money(0, "USD"), source_balance_minor=1000)
    with pytest.raises(InvalidAmountError):
        validate_transfer(alice, bob, Money(-100, "USD"), source_balance_minor=1000)

    # Inactive accounts rejected
    with pytest.raises(InvalidAccountStateError):
        validate_transfer(frozen, bob, Money(100, "USD"), source_balance_minor=1000)
    with pytest.raises(InvalidAccountStateError):
        validate_transfer(alice, closed, Money(100, "USD"), source_balance_minor=1000)

    # Currency mismatch rejected
    with pytest.raises(CurrencyMismatchError):
        validate_transfer(alice, eur_bob, Money(100, "USD"), source_balance_minor=1000)
    with pytest.raises(CurrencyMismatchError):
        validate_transfer(alice, bob, Money(100, "EUR"), source_balance_minor=1000)

    # Insufficient funds rejected
    with pytest.raises(InsufficientFundsError):
        validate_transfer(alice, bob, Money(501, "USD"), source_balance_minor=500)
    with pytest.raises(InsufficientFundsError):
        validate_transfer(margin, bob, Money(501, "USD"), source_balance_minor=0)


def test_validate_reversal_target() -> None:
    """Reversing a reversal transaction is rejected."""
    alice = _make_account(name="Alice")
    bob = _make_account(name="Bob")

    orig_id = uuid.uuid4()
    orig = Transaction(
        id=orig_id,
        type=TransactionType.TRANSFER,
        entries=(
            Entry(transaction_id=orig_id, account_id=alice.id, amount=Money(-100, "USD")),
            Entry(transaction_id=orig_id, account_id=bob.id, amount=Money(100, "USD")),
        ),
    )
    validate_reversal_target(orig)

    rev_id = uuid.uuid4()
    rev = Transaction(
        id=rev_id,
        type=TransactionType.REVERSAL,
        reverses_transaction_id=orig_id,
        entries=(
            Entry(transaction_id=rev_id, account_id=alice.id, amount=Money(100, "USD")),
            Entry(transaction_id=rev_id, account_id=bob.id, amount=Money(-100, "USD")),
        ),
    )
    with pytest.raises(InvalidDomainOperationError):
        validate_reversal_target(rev)


def test_build_reversal_transaction_creates_opposite_balanced_entries() -> None:
    alice = _make_account(name="Alice")
    bob = _make_account(name="Bob")
    original_id = uuid.uuid4()
    original = Transaction(
        id=original_id,
        type=TransactionType.TRANSFER,
        entries=(
            Entry(original_id, alice.id, Money(-450, "USD")),
            Entry(original_id, bob.id, Money(450, "USD")),
        ),
    )

    reversal_id = uuid.uuid4()
    reversal = build_reversal_transaction(
        original, reversal_id=reversal_id, description="correction"
    )

    assert reversal.id == reversal_id
    assert reversal.type is TransactionType.REVERSAL
    assert reversal.reverses_transaction_id == original.id
    assert reversal.description == "correction"
    assert tuple(entry.account_id for entry in reversal.entries) == (alice.id, bob.id)
    assert tuple(entry.amount for entry in reversal.entries) == (
        Money(450, "USD"),
        Money(-450, "USD"),
    )
    assert sum(entry.amount.amount_minor for entry in reversal.entries) == 0


def test_build_reversal_transaction_rejects_reversals_of_reversals() -> None:
    account_a = _make_account(name="Alice")
    account_b = _make_account(name="Bob")
    original_id = uuid.uuid4()
    reversal_id = uuid.uuid4()
    reversal = Transaction(
        id=reversal_id,
        type=TransactionType.REVERSAL,
        reverses_transaction_id=original_id,
        entries=(
            Entry(reversal_id, account_a.id, Money(10, "USD")),
            Entry(reversal_id, account_b.id, Money(-10, "USD")),
        ),
    )
    with pytest.raises(InvalidDomainOperationError):
        build_reversal_transaction(reversal, reversal_id=uuid.uuid4())
