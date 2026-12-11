"""PostgreSQL-backed API tests for Step 20 account functionality."""

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from app.config import Settings
from app.db.repositories import AccountBalanceRepository
from app.domain.money import BIGINT_MAX
from app.main import create_app
from fastapi.testclient import TestClient

from tests.security_helpers import AUTH_HEADERS


@pytest.fixture()
def api_client() -> Iterator[TestClient]:
    """Run the API with its real pool connected to the configured test database."""
    with TestClient(
        create_app(Settings()), raise_server_exceptions=False, headers=AUTH_HEADERS
    ) as client:
        yield client


def _delete_account(account_id: uuid.UUID) -> None:
    """Remove an account fixture that has no ledger entries."""
    with psycopg.connect(Settings().migration_database_url) as connection:
        connection.execute("DELETE FROM account_balances WHERE account_id = %s", (account_id,))
        connection.execute("DELETE FROM accounts WHERE id = %s", (account_id,))


def test_create_account_and_retrieve_account_and_balance(api_client: TestClient) -> None:
    response = api_client.post(
        "/accounts",
        json={"name": "Primary wallet", "currency": "USD", "overdraft_limit_minor": 2500},
    )

    assert response.status_code == 201
    account = response.json()
    account_id = uuid.UUID(account["id"])
    assert account == {
        "id": str(account_id),
        "name": "Primary wallet",
        "currency": "USD",
        "overdraft_limit_minor": 2500,
        "status": "active",
        "is_system": False,
        "created_at": account["created_at"],
    }
    assert account["created_at"]

    try:
        details = api_client.get(f"/accounts/{account_id}")
        assert details.status_code == 200
        assert details.json() == account

        balance = api_client.get(f"/accounts/{account_id}/balance")
        assert balance.status_code == 200
        assert balance.json() == {
            "account_id": str(account_id),
            "currency": "USD",
            "balance_minor": 0,
        }
    finally:
        _delete_account(account_id)


def test_sql_injection_text_is_stored_as_account_name(api_client: TestClient) -> None:
    injection_text = f"wallet'; DROP TABLE accounts; -- {uuid.uuid4()}"
    created = api_client.post("/accounts", json={"name": injection_text, "currency": "USD"})
    assert created.status_code == 201
    account_id = uuid.UUID(created.json()["id"])
    try:
        assert api_client.get(f"/accounts/{account_id}").json()["name"] == injection_text
        with psycopg.connect(Settings().migration_database_url) as connection:
            assert connection.execute("SELECT to_regclass('public.accounts')").fetchone() == (
                "accounts",
            )
    finally:
        _delete_account(account_id)


def test_account_and_balance_endpoints_return_404_for_unknown_id(
    api_client: TestClient,
) -> None:
    missing_id = uuid.uuid4()

    account = api_client.get(f"/accounts/{missing_id}")
    balance = api_client.get(f"/accounts/{missing_id}/balance")

    assert account.status_code == 404
    assert account.json()["error"] == {
        "code": "account_not_found",
        "message": "Account was not found.",
    }
    assert balance.status_code == 404
    assert balance.json()["error"] == account.json()["error"]


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "  ", "currency": "USD"},
        {"name": "Wallet", "currency": "usd"},
        {"name": "Wallet", "currency": "US"},
        {"name": "Wallet", "currency": "USD", "overdraft_limit_minor": -1},
        {"name": "Wallet", "currency": "USD", "overdraft_limit_minor": True},
        {"name": "Wallet", "currency": "USD", "overdraft_limit_minor": BIGINT_MAX + 1},
    ],
)
def test_create_account_rejects_invalid_input(
    api_client: TestClient, payload: dict[str, object]
) -> None:
    response = api_client.post("/accounts", json=payload)

    assert response.status_code == 422


def test_duplicate_account_id_is_mapped_to_conflict(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = uuid.uuid4()
    monkeypatch.setattr("app.services.accounts.uuid4", lambda: account_id)
    payload = {"name": "Conflict test", "currency": "USD"}

    try:
        first = api_client.post("/accounts", json=payload)
        second = api_client.post("/accounts", json=payload)

        assert first.status_code == 201
        assert second.status_code == 409
        assert second.json() == {
            "error": {
                "code": "account_conflict",
                "message": "Account conflicts with existing data.",
            }
        }
    finally:
        _delete_account(account_id)


def test_balance_insert_failure_rolls_back_account_insert(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = uuid.uuid4()
    monkeypatch.setattr("app.services.accounts.uuid4", lambda: account_id)

    def fail_balance_insert(
        _connection: psycopg.Connection,
        _account_id: uuid.UUID,
        *,
        balance_minor: int = 0,
    ) -> None:
        del balance_minor
        raise RuntimeError("simulated balance insert failure")

    monkeypatch.setattr(
        AccountBalanceRepository, "create_for_account", staticmethod(fail_balance_insert)
    )
    response = api_client.post("/accounts", json={"name": "Rollback test", "currency": "USD"})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "simulated balance insert failure" not in response.text
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM accounts WHERE id = %s),
                (SELECT COUNT(*) FROM account_balances WHERE account_id = %s)
            """,
            (account_id, account_id),
        ).fetchone()
    assert row == (0, 0)
