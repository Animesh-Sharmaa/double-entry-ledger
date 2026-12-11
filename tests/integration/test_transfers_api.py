"""PostgreSQL-backed API and service tests for Step 21 transfers."""

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from app.config import Settings
from app.db.repositories import AccountBalance, AccountBalanceRepository
from app.domain.entities import Account, AccountStatus
from app.main import create_app
from fastapi.testclient import TestClient

from tests.financial_fixtures import create_financial_test_account
from tests.security_helpers import AUTH_HEADERS


@pytest.fixture()
def api_client() -> Iterator[TestClient]:
    """Run the API against the configured, migrated PostgreSQL database."""
    with TestClient(
        create_app(Settings()), raise_server_exceptions=False, headers=AUTH_HEADERS
    ) as client:
        yield client


def _create_account(
    *,
    currency: str = "USD",
    balance_minor: int = 0,
    overdraft_limit_minor: int = 0,
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    """Create a test account with any opening funds posted to the ledger."""
    return create_financial_test_account(
        name_prefix="step21",
        currency=currency,
        balance_minor=balance_minor,
        overdraft_limit_minor=overdraft_limit_minor,
        status=status,
    )


def _delete_accounts(account_ids: tuple[uuid.UUID, ...]) -> None:
    """Delete test accounts that have no committed ledger entries."""
    if not account_ids:
        return
    with psycopg.connect(Settings().migration_database_url) as connection:
        connection.execute(
            """
            DELETE FROM account_balances AS b
            WHERE b.account_id = ANY(%s)
              AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.account_id = b.account_id)
            """,
            (list(account_ids),),
        )
        connection.execute(
            """
            DELETE FROM accounts AS a
            WHERE a.id = ANY(%s)
              AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.account_id = a.id)
            """,
            (list(account_ids),),
        )


def _read_balances(account_ids: tuple[uuid.UUID, ...]) -> dict[uuid.UUID, int]:
    with psycopg.connect(Settings().migration_database_url) as connection:
        rows = connection.execute(
            """
            SELECT account_id, balance_minor
            FROM account_balances
            WHERE account_id = ANY(%s)
            """,
            (list(account_ids),),
        ).fetchall()
    return {row[0]: row[1] for row in rows}


def _idempotency_headers() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4())}


def test_successful_transfer_posts_two_balanced_entries_and_updates_balances(
    api_client: TestClient,
) -> None:
    source = _create_account(balance_minor=100, overdraft_limit_minor=50)
    destination = _create_account(balance_minor=20)
    description = f"step21-success-{uuid.uuid4()}"

    response = api_client.post(
        "/transfers",
        json={
            "source_account_id": str(source.id),
            "destination_account_id": str(destination.id),
            "amount_minor": 150,
            "description": description,
        },
        headers=_idempotency_headers(),
    )

    assert response.status_code == 201
    body = response.json()
    transaction_id = uuid.UUID(body["id"])
    assert body["type"] == "transfer"
    assert body["source_account_id"] == str(source.id)
    assert body["destination_account_id"] == str(destination.id)
    assert body["amount_minor"] == 150
    assert body["currency"] == "USD"
    assert body["description"] == description
    assert len(body["entries"]) == 2
    assert {entry["amount_minor"] for entry in body["entries"]} == {-150, 150}
    assert all(entry["currency"] == "USD" for entry in body["entries"])

    balances = _read_balances((source.id, destination.id))
    assert balances == {source.id: -50, destination.id: 170}
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(amount_minor), 0)
            FROM entries
            WHERE transaction_id = %s
            """,
            (transaction_id,),
        ).fetchone()
    assert row is not None
    count, total = row
    assert count == 2
    assert total == 0
    # The transfer is intentionally retained: ledger transactions and entries are immutable.


@pytest.mark.parametrize("missing_side", ["source", "destination"])
def test_unknown_source_or_destination_returns_404(
    api_client: TestClient, missing_side: str
) -> None:
    existing = _create_account()
    source_id = uuid.uuid4() if missing_side == "source" else existing.id
    destination_id = existing.id if missing_side == "source" else uuid.uuid4()

    try:
        response = api_client.post(
            "/transfers",
            json={
                "source_account_id": str(source_id),
                "destination_account_id": str(destination_id),
                "amount_minor": 1,
            },
            headers=_idempotency_headers(),
        )
        assert response.status_code == 404
    finally:
        _delete_accounts((existing.id,))


def test_transfer_rejects_same_source_and_destination(api_client: TestClient) -> None:
    account = _create_account(balance_minor=100)
    try:
        response = api_client.post(
            "/transfers",
            json={
                "source_account_id": str(account.id),
                "destination_account_id": str(account.id),
                "amount_minor": 1,
            },
            headers=_idempotency_headers(),
        )
        assert response.status_code == 422
    finally:
        _delete_accounts((account.id,))


@pytest.mark.parametrize("inactive_side", ["source", "destination"])
def test_transfer_rejects_inactive_accounts(api_client: TestClient, inactive_side: str) -> None:
    source = _create_account(balance_minor=100)
    destination = _create_account()
    inactive_id = source.id if inactive_side == "source" else destination.id
    try:
        with psycopg.connect(Settings().migration_database_url) as connection:
            connection.execute(
                "UPDATE accounts SET status = 'frozen' WHERE id = %s",
                (inactive_id,),
            )
        response = api_client.post(
            "/transfers",
            json={
                "source_account_id": str(source.id),
                "destination_account_id": str(destination.id),
                "amount_minor": 1,
            },
            headers=_idempotency_headers(),
        )
        assert response.status_code == 422
    finally:
        _delete_accounts((source.id, destination.id))


def test_transfer_rejects_currency_mismatch(api_client: TestClient) -> None:
    source = _create_account(currency="USD", balance_minor=100)
    destination = _create_account(currency="EUR")
    try:
        response = api_client.post(
            "/transfers",
            json={
                "source_account_id": str(source.id),
                "destination_account_id": str(destination.id),
                "amount_minor": 1,
            },
            headers=_idempotency_headers(),
        )
        assert response.status_code == 422
    finally:
        _delete_accounts((source.id, destination.id))


@pytest.mark.parametrize("amount_minor", [0, -1])
def test_transfer_rejects_non_positive_amount(api_client: TestClient, amount_minor: int) -> None:
    response = api_client.post(
        "/transfers",
        json={
            "source_account_id": str(uuid.uuid4()),
            "destination_account_id": str(uuid.uuid4()),
            "amount_minor": amount_minor,
        },
        headers=_idempotency_headers(),
    )

    assert response.status_code == 422


def test_transfer_rejects_amount_beyond_overdraft_limit(api_client: TestClient) -> None:
    source = _create_account(balance_minor=100, overdraft_limit_minor=50)
    destination = _create_account()
    try:
        response = api_client.post(
            "/transfers",
            json={
                "source_account_id": str(source.id),
                "destination_account_id": str(destination.id),
                "amount_minor": 151,
                "description": f"step21-insufficient-{uuid.uuid4()}",
            },
            headers=_idempotency_headers(),
        )
        assert response.status_code == 422
        assert _read_balances((source.id, destination.id)) == {
            source.id: 100,
            destination.id: 0,
        }
    finally:
        _delete_accounts((source.id, destination.id))


def test_intermediate_balance_failure_rolls_back_transaction_entries_and_first_update(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _create_account(balance_minor=500)
    destination = _create_account(balance_minor=25)
    description = f"step21-rollback-{uuid.uuid4()}"
    original_update = AccountBalanceRepository.update_balance

    def fail_destination_update(
        connection: psycopg.Connection, account_id: uuid.UUID, balance_minor: int
    ) -> AccountBalance | None:
        if account_id == destination.id:
            raise RuntimeError("simulated destination balance update failure")
        return original_update(connection, account_id, balance_minor)

    monkeypatch.setattr(
        AccountBalanceRepository,
        "update_balance",
        staticmethod(fail_destination_update),
    )
    try:
        response = api_client.post(
            "/transfers",
            json={
                "source_account_id": str(source.id),
                "destination_account_id": str(destination.id),
                "amount_minor": 100,
                "description": description,
            },
            headers=_idempotency_headers(),
        )

        assert response.status_code == 500
        assert response.json()["error"]["code"] == "internal_error"
        assert "simulated destination balance update failure" not in response.text
        assert _read_balances((source.id, destination.id)) == {
            source.id: 500,
            destination.id: 25,
        }
        with psycopg.connect(Settings().migration_database_url) as connection:
            row = connection.execute(
                """
                SELECT COUNT(*)
                FROM transactions
                WHERE description = %s
                """,
                (description,),
            ).fetchone()
            assert row == (0,)
    finally:
        _delete_accounts((source.id, destination.id))
