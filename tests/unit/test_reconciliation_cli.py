"""Unit tests for reconciliation CLI status codes and diagnostic output."""

from datetime import UTC, datetime
from io import StringIO
from uuid import uuid4

from app.reconcile import print_report
from app.services.reconciliation import (
    ReconciliationCheck,
    ReconciliationDiscrepancy,
    ReconciliationReport,
)


def _report(consistent: bool) -> ReconciliationReport:
    issue = ReconciliationDiscrepancy(
        entity_type="account",
        entity_id=str(uuid4()),
        account_id=uuid4(),
        currency="USD",
        details={"stored_minor": 25, "calculated_minor": 20},
    )
    check = ReconciliationCheck(
        name="account_balance_consistency",
        passed=consistent,
        affected_count=0 if consistent else 1,
        discrepancies=() if consistent else (issue,),
    )
    return ReconciliationReport(
        checked_at=datetime.now(UTC),
        consistent=consistent,
        checks=(check,),
        discrepancy_count=0 if consistent else 1,
        affected_account_count=0 if consistent else 1,
        affected_transaction_count=0,
    )


def test_cli_prints_success_and_returns_zero_for_consistent_report() -> None:
    output = StringIO()

    code = print_report(_report(consistent=True), output)

    assert code == 0
    assert "Overall status: consistent" in output.getvalue()
    assert "[PASS] account_balance_consistency: 0 affected" in output.getvalue()


def test_cli_prints_diagnostics_and_returns_nonzero_for_discrepancies() -> None:
    output = StringIO()

    code = print_report(_report(consistent=False), output)

    assert code == 1
    assert "Overall status: inconsistent" in output.getvalue()
    assert "[FAIL] account_balance_consistency: 1 affected" in output.getvalue()
    assert "stored_minor=25, calculated_minor=20" in output.getvalue()
