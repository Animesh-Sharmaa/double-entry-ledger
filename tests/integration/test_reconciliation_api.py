"""PostgreSQL-backed admin reconciliation and CLI checks."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import cast

import psycopg
import pytest
from app.api.admin import get_reconciliation_service
from app.config import Settings
from app.main import create_app
from app.reconcile import main as reconciliation_cli_main
from app.services.reconciliation import ReconciliationCheck, ReconciliationReport
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.security_helpers import AUTH_HEADERS


@pytest.fixture()
def api_client() -> Iterator[TestClient]:
    with TestClient(
        create_app(Settings()), raise_server_exceptions=False, headers=AUTH_HEADERS
    ) as client:
        yield client


def _financial_row_counts() -> tuple[int, int, int, int]:
    with psycopg.connect(Settings().database_url) as connection:
        row = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM accounts),
                (SELECT COUNT(*) FROM account_balances),
                (SELECT COUNT(*) FROM transactions),
                (SELECT COUNT(*) FROM entries)
            """
        ).fetchone()
    assert row is not None
    return tuple(int(value) for value in row)  # type: ignore[return-value]


def test_admin_api_returns_all_checks_and_structured_summary(api_client: TestClient) -> None:
    before = _financial_row_counts()

    response = api_client.get("/admin/reconciliation")

    after = _financial_row_counts()
    assert response.status_code == 200
    report = response.json()
    assert report["status"] in {"consistent", "inconsistent"}
    assert report["consistent"] is (report["status"] == "consistent")
    assert report["discrepancy_count"] >= 0
    assert report["affected_account_count"] >= 0
    assert report["affected_transaction_count"] >= 0
    assert {check["name"] for check in report["checks"]} == {
        "global_currency_balance",
        "transaction_balances",
        "account_balance_consistency",
        "entry_references",
        "account_balance_records",
        "orphan_balance_records",
        "reversal_references",
        "reversal_at_most_once",
        "reversal_entries_match_original",
    }
    assert all(check["passed"] is (check["affected_count"] == 0) for check in report["checks"])
    assert all(
        "name" not in issue for check in report["checks"] for issue in check["discrepancies"]
    )
    assert before == after


def test_admin_api_returns_clear_success_when_every_check_passes(api_client: TestClient) -> None:
    report = ReconciliationReport(
        checked_at=datetime.now(UTC),
        consistent=True,
        checks=(ReconciliationCheck("global_currency_balance", True, 0, ()),),
        discrepancy_count=0,
        affected_account_count=0,
        affected_transaction_count=0,
    )

    class ConsistentService:
        def reconcile(self) -> ReconciliationReport:
            return report

    cast(FastAPI, api_client.app).dependency_overrides[get_reconciliation_service] = (
        lambda: ConsistentService()
    )

    response = api_client.get("/admin/reconciliation")

    assert response.status_code == 200
    assert response.json()["status"] == "consistent"
    assert response.json()["consistent"] is True
    assert response.json()["discrepancy_count"] == 0
    assert response.json()["checks"] == [
        {
            "name": "global_currency_balance",
            "passed": True,
            "affected_count": 0,
            "discrepancies": [],
        }
    ]


def test_cli_uses_postgres_service_and_returns_status_consistent_with_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = reconciliation_cli_main()
    output = capsys.readouterr().out

    assert "Overall status: " in output
    assert exit_code in {0, 1}
    assert ("Overall status: consistent" in output) == (exit_code == 0)
    assert "Checks passed:" in output
