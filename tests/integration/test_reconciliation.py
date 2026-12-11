"""PostgreSQL reconciliation checks over isolated temporary ledger tables."""

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.services.reconciliation import (
    ReconciliationCheck,
    ReconciliationReport,
    ReconciliationService,
)


@pytest.fixture()
def connection() -> Iterator[psycopg.Connection]:
    connection = psycopg.connect(Settings().migration_database_url)
    connection.execute(
        """
        CREATE TEMP TABLE accounts (
            id UUID PRIMARY KEY,
            currency CHAR(3) NOT NULL
        );
        CREATE TEMP TABLE account_balances (
            account_id UUID PRIMARY KEY,
            balance_minor BIGINT NOT NULL
        );
        CREATE TEMP TABLE transactions (
            id UUID PRIMARY KEY,
            type TEXT NOT NULL,
            reverses_transaction_id UUID
        );
        CREATE TEMP TABLE entries (
            id BIGSERIAL PRIMARY KEY,
            transaction_id UUID NOT NULL,
            account_id UUID NOT NULL,
            amount_minor BIGINT NOT NULL
        );
        """
    )
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _service_report(connection: psycopg.Connection) -> ReconciliationReport:
    return ReconciliationService.reconcile_connection(connection)


def _insert_account(
    connection: psycopg.Connection, account_id: uuid.UUID, currency: str, balance_minor: int = 0
) -> None:
    connection.execute(
        "INSERT INTO accounts (id, currency) VALUES (%s, %s)", (account_id, currency)
    )
    connection.execute(
        "INSERT INTO account_balances (account_id, balance_minor) VALUES (%s, %s)",
        (account_id, balance_minor),
    )


def _insert_transaction(
    connection: psycopg.Connection,
    transaction_id: uuid.UUID,
    entry_pairs: tuple[tuple[uuid.UUID, int], ...],
    *,
    transaction_type: str = "transfer",
    reverses_transaction_id: uuid.UUID | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO transactions (id, type, reverses_transaction_id)
        VALUES (%s, %s, %s)
        """,
        (transaction_id, transaction_type, reverses_transaction_id),
    )
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO entries (transaction_id, account_id, amount_minor) VALUES (%s, %s, %s)",
            [(transaction_id, account_id, amount) for account_id, amount in entry_pairs],
        )


def _check(report: ReconciliationReport, name: str) -> ReconciliationCheck:
    return next(check for check in report.checks if check.name == name)


def test_consistent_multi_currency_ledger_passes_every_check(
    connection: psycopg.Connection,
) -> None:
    usd_customer = uuid.uuid4()
    usd_system = uuid.uuid4()
    eur_customer = uuid.uuid4()
    eur_system = uuid.uuid4()
    _insert_account(connection, usd_customer, "USD", 75)
    _insert_account(connection, usd_system, "USD", -75)
    _insert_account(connection, eur_customer, "EUR", 42)
    _insert_account(connection, eur_system, "EUR", -42)
    _insert_transaction(connection, uuid.uuid4(), ((usd_customer, 75), (usd_system, -75)))
    _insert_transaction(connection, uuid.uuid4(), ((eur_customer, 42), (eur_system, -42)))

    report = _service_report(connection)

    assert report.consistent
    assert report.status == "consistent"
    assert report.discrepancy_count == 0
    assert report.affected_account_count == report.affected_transaction_count == 0
    assert len(report.checks) == 9
    assert all(check.passed and check.affected_count == 0 for check in report.checks)


def test_empty_ledger_is_consistent(connection: psycopg.Connection) -> None:
    report = _service_report(connection)
    assert report.consistent
    assert report.discrepancy_count == 0
    assert all(check.passed for check in report.checks)


def test_global_totals_are_checked_separately_for_each_currency(
    connection: psycopg.Connection,
) -> None:
    usd_account = uuid.uuid4()
    eur_account = uuid.uuid4()
    _insert_account(connection, usd_account, "USD", 12)
    _insert_account(connection, eur_account, "EUR", -12)
    _insert_transaction(connection, uuid.uuid4(), ((usd_account, 12), (eur_account, -12)))

    report = _service_report(connection)

    check = _check(report, "global_currency_balance")
    assert not check.passed
    assert {issue.currency for issue in check.discrepancies} == {"USD", "EUR"}
    assert all(issue.details is not None for issue in check.discrepancies)
    transaction_check = _check(report, "transaction_balances")
    assert not transaction_check.passed
    assert transaction_check.discrepancies[0].details == {
        "type": "transfer",
        "entry_count": 2,
        "currency_count": 2,
        "total_minor": 0,
    }


def test_transaction_imbalance_is_reported_with_exact_total(
    connection: psycopg.Connection,
) -> None:
    first = uuid.uuid4()
    second = uuid.uuid4()
    _insert_account(connection, first, "USD", 8)
    _insert_account(connection, second, "USD", 4)
    transaction_id = uuid.uuid4()
    _insert_transaction(connection, transaction_id, ((first, 8), (second, 4)))

    report = _service_report(connection)

    check = _check(report, "transaction_balances")
    assert not check.passed
    assert check.affected_count == 1
    assert check.discrepancies[0].transaction_id == transaction_id
    assert check.discrepancies[0].details == {
        "type": "transfer",
        "entry_count": 2,
        "currency_count": 1,
        "total_minor": 12,
    }


def test_stored_account_balance_mismatch_reports_stored_and_calculated_values(
    connection: psycopg.Connection,
) -> None:
    account_id = uuid.uuid4()
    _insert_account(connection, account_id, "USD", 25)

    report = _service_report(connection)

    check = _check(report, "account_balance_consistency")
    assert not check.passed
    assert check.discrepancies[0].account_id == account_id
    assert check.discrepancies[0].currency == "USD"
    assert check.discrepancies[0].details == {"stored_minor": 25, "calculated_minor": 0}
    stored_balance = connection.execute(
        "SELECT balance_minor FROM account_balances WHERE account_id = %s", (account_id,)
    ).fetchone()
    assert stored_balance == (25,)


def test_missing_balance_and_orphan_reference_records_are_reported(
    connection: psycopg.Connection,
) -> None:
    missing_balance_account = uuid.uuid4()
    _insert_account(connection, missing_balance_account, "USD")
    connection.execute(
        "DELETE FROM account_balances WHERE account_id = %s", (missing_balance_account,)
    )
    orphan_entry_id = uuid.uuid4()
    connection.execute(
        "INSERT INTO entries (transaction_id, account_id, amount_minor) VALUES (%s, %s, %s)",
        (orphan_entry_id, uuid.uuid4(), 1),
    )
    orphan_balance_id = uuid.uuid4()
    connection.execute(
        "INSERT INTO account_balances (account_id, balance_minor) VALUES (%s, %s)",
        (orphan_balance_id, 40),
    )

    report = _service_report(connection)

    missing_balances = _check(report, "account_balance_records")
    assert [issue.account_id for issue in missing_balances.discrepancies] == [
        missing_balance_account
    ]
    orphans = _check(report, "entry_references")
    assert len(orphans.discrepancies) == 1
    assert orphans.discrepancies[0].details == {
        "missing_account": True,
        "missing_transaction": True,
    }
    orphan_balances = _check(report, "orphan_balance_records")
    assert len(orphan_balances.discrepancies) == 1
    assert orphan_balances.discrepancies[0].account_id == orphan_balance_id
    assert report.affected_account_count >= 1


def test_reversal_relationship_at_most_once_and_entry_content_are_checked(
    connection: psycopg.Connection,
) -> None:
    first = uuid.uuid4()
    second = uuid.uuid4()
    _insert_account(connection, first, "USD", 0)
    _insert_account(connection, second, "USD", 0)
    original_id = uuid.uuid4()
    _insert_transaction(connection, original_id, ((first, -20), (second, 20)))
    reversal_one = uuid.uuid4()
    reversal_two = uuid.uuid4()
    _insert_transaction(
        connection,
        reversal_one,
        ((first, 10), (second, -10)),
        transaction_type="reversal",
        reverses_transaction_id=original_id,
    )
    _insert_transaction(
        connection,
        reversal_two,
        ((first, 10), (second, -10)),
        transaction_type="reversal",
        reverses_transaction_id=original_id,
    )

    report = _service_report(connection)

    assert _check(report, "transaction_balances").passed
    assert _check(report, "reversal_references").passed
    assert _check(report, "reversal_at_most_once").discrepancies[0].details == {
        "reversal_count": 2,
        "reversal_ids": f"{reversal_one},{reversal_two}"
        if reversal_one.int < reversal_two.int
        else f"{reversal_two},{reversal_one}",
    }
    mismatch = _check(report, "reversal_entries_match_original")
    assert mismatch.affected_count == 2
    assert {issue.transaction_id for issue in mismatch.discrepancies} == {
        reversal_one,
        reversal_two,
    }
    assert _check(report, "account_balance_consistency").passed


def test_invalid_reversal_reference_is_detected(connection: psycopg.Connection) -> None:
    reversal_id = uuid.uuid4()
    first = uuid.uuid4()
    second = uuid.uuid4()
    _insert_account(connection, first, "USD")
    _insert_account(connection, second, "USD")
    _insert_transaction(
        connection,
        reversal_id,
        ((first, 5), (second, -5)),
        transaction_type="reversal",
        reverses_transaction_id=None,
    )

    report = _service_report(connection)

    check = _check(report, "reversal_references")
    assert check.affected_count == 1
    assert check.discrepancies[0].transaction_id == reversal_id


def test_reconciliation_service_uses_read_only_database_transaction() -> None:
    pool = create_pool(Settings())
    pool.open(wait=True, timeout=5.0)
    try:
        report = ReconciliationService(pool).reconcile()
        assert report.status in {"consistent", "inconsistent"}
        assert len(report.checks) == 9
    finally:
        close_pool(pool)
