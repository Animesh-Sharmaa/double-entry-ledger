"""PostgreSQL-backed tests for Step 22 movements and read APIs."""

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
    return create_financial_test_account(
        name_prefix="step22",
        currency=currency,
        balance_minor=balance_minor,
        overdraft_limit_minor=overdraft_limit_minor,
        status=status,
    )


def _balance(account_id: uuid.UUID) -> int:
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            "SELECT balance_minor FROM account_balances WHERE account_id = %s", (account_id,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def _idempotency_headers() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4())}


def _delete_unused_account(account_id: uuid.UUID) -> None:
    with psycopg.connect(Settings().migration_database_url) as connection:
        connection.execute(
            """
            DELETE FROM account_balances AS b
            WHERE b.account_id = %s
              AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.account_id = b.account_id)
            """,
            (account_id,),
        )
        connection.execute(
            """
            DELETE FROM accounts AS a
            WHERE a.id = %s
              AND NOT EXISTS (SELECT 1 FROM entries AS e WHERE e.account_id = a.id)
            """,
            (account_id,),
        )


def test_deposit_and_withdrawal_post_balanced_entries_and_update_balances(
    api_client: TestClient,
) -> None:
    account = _create_account(balance_minor=100, overdraft_limit_minor=25)
    deposit = api_client.post(
        "/deposits",
        json={"account_id": str(account.id), "amount_minor": 50},
        headers=_idempotency_headers(),
    )
    assert deposit.status_code == 201
    deposited = deposit.json()
    assert deposited["type"] == "deposit"
    assert deposited["amount_minor"] == 50
    assert len(deposited["entries"]) == 2
    assert sum(entry["amount_minor"] for entry in deposited["entries"]) == 0
    assert (
        next(
            entry["amount_minor"]
            for entry in deposited["entries"]
            if entry["account_id"] == str(account.id)
        )
        == 50
    )
    assert _balance(account.id) == 150

    withdrawal = api_client.post(
        "/withdrawals",
        json={"account_id": str(account.id), "amount_minor": 175, "description": "cash out"},
        headers=_idempotency_headers(),
    )
    assert withdrawal.status_code == 201
    withdrawn = withdrawal.json()
    assert withdrawn["type"] == "withdrawal"
    assert withdrawn["description"] == "cash out"
    assert sum(entry["amount_minor"] for entry in withdrawn["entries"]) == 0
    assert _balance(account.id) == -25
    # Successful ledger rows and their account remain immutable historical test data.


def test_failed_withdrawal_and_mid_write_error_are_atomic(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = _create_account(balance_minor=10)
    before = _balance(account.id)
    too_large = api_client.post(
        "/withdrawals",
        json={"account_id": str(account.id), "amount_minor": 11},
        headers=_idempotency_headers(),
    )
    assert too_large.status_code == 422
    assert _balance(account.id) == before

    with psycopg.connect(Settings().migration_database_url) as connection:
        before_row = connection.execute("SELECT COUNT(*) FROM transactions").fetchone()
        assert before_row is not None
        before_count = before_row[0]

    original_update = AccountBalanceRepository.update_balance

    def fail_system_update(
        connection: psycopg.Connection, account_id: uuid.UUID, balance_minor: int
    ) -> AccountBalance | None:
        if account_id != account.id:
            raise RuntimeError("simulated system balance update failure")
        return original_update(connection, account_id, balance_minor)

    monkeypatch.setattr(
        AccountBalanceRepository, "update_balance", staticmethod(fail_system_update)
    )
    failed = api_client.post(
        "/deposits",
        json={"account_id": str(account.id), "amount_minor": 5},
        headers=_idempotency_headers(),
    )
    assert failed.status_code == 500
    assert failed.json()["error"]["code"] == "internal_error"
    assert "simulated system balance update failure" not in failed.text
    assert _balance(account.id) == before
    with psycopg.connect(Settings().migration_database_url) as connection:
        after_row = connection.execute("SELECT COUNT(*) FROM transactions").fetchone()
        assert after_row is not None
        after_count = after_row[0]
    assert after_count == before_count
    _delete_unused_account(account.id)


@pytest.mark.parametrize("path", ["/deposits", "/withdrawals"])
def test_movement_rejects_missing_inactive_or_unsupported_accounts(
    api_client: TestClient, path: str
) -> None:
    missing = api_client.post(
        path,
        json={"account_id": str(uuid.uuid4()), "amount_minor": 1},
        headers=_idempotency_headers(),
    )
    assert missing.status_code == 404

    inactive = _create_account(status=AccountStatus.FROZEN)
    unsupported = _create_account(currency="EUR")
    try:
        frozen = api_client.post(
            path,
            json={"account_id": str(inactive.id), "amount_minor": 1},
            headers=_idempotency_headers(),
        )
        unsupported_currency = api_client.post(
            path,
            json={"account_id": str(unsupported.id), "amount_minor": 1},
            headers=_idempotency_headers(),
        )
        assert frozen.status_code == 422
        assert unsupported_currency.status_code == 422
    finally:
        _delete_unused_account(inactive.id)
        _delete_unused_account(unsupported.id)


def test_system_accounts_cannot_be_used_as_customer_movement_accounts(
    api_client: TestClient,
) -> None:
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            """
            SELECT id FROM accounts
            WHERE is_system = TRUE AND name = 'cash-in/out' AND currency = 'USD'
            """
        ).fetchone()
    assert row is not None
    response = api_client.post(
        "/deposits",
        json={"account_id": str(row[0]), "amount_minor": 1},
        headers=_idempotency_headers(),
    )
    assert response.status_code == 422


@pytest.mark.parametrize("amount", [0, -1, 2**63])
def test_movement_rejects_invalid_amounts(api_client: TestClient, amount: int) -> None:
    response = api_client.post(
        "/deposits",
        json={"account_id": str(uuid.uuid4()), "amount_minor": amount},
        headers=_idempotency_headers(),
    )
    assert response.status_code == 422


def test_transaction_retrieval_and_account_entry_keyset_filters(api_client: TestClient) -> None:
    account = _create_account()
    empty = api_client.get(f"/accounts/{account.id}/entries")
    assert empty.status_code == 200 and empty.json()["entries"] == []
    responses = [
        api_client.post(
            "/deposits",
            json={"account_id": str(account.id), "amount_minor": n},
            headers=_idempotency_headers(),
        )
        for n in (10, 20, 30)
    ]
    assert all(response.status_code == 201 for response in responses)
    transaction_id = responses[0].json()["id"]

    fetched = api_client.get(f"/transactions/{transaction_id}")
    missing = api_client.get(f"/transactions/{uuid.uuid4()}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == transaction_id
    assert len(fetched.json()["entries"]) == 2
    assert missing.status_code == 404

    first = api_client.get(f"/accounts/{account.id}/entries", params={"limit": 2})
    assert first.status_code == 200
    first_page = first.json()
    assert len(first_page["entries"]) == 2
    assert first_page["next_cursor"]
    second = api_client.get(
        f"/accounts/{account.id}/entries",
        params={"limit": 2, "cursor": first_page["next_cursor"]},
    )
    assert second.status_code == 200
    second_page = second.json()
    ids = [entry["id"] for entry in first_page["entries"] + second_page["entries"]]
    assert len(ids) == len(set(ids)) == 3
    assert ids == sorted(ids, reverse=True)
    assert all(entry["type"] == "deposit" for entry in second_page["entries"])

    newest_timestamp = responses[-1].json()["created_at"]
    date_filtered = api_client.get(
        f"/accounts/{account.id}/entries",
        params={"from_date": newest_timestamp, "limit": 100},
    )
    assert date_filtered.status_code == 200
    assert len(date_filtered.json()["entries"]) == 1

    filtered = api_client.get(
        f"/accounts/{account.id}/entries",
        params={"transaction_type": "withdrawal", "limit": 100},
    )
    empty = api_client.get(f"/accounts/{account.id}/entries", params={"limit": 100})
    assert filtered.status_code == 200 and filtered.json()["entries"] == []
    assert empty.status_code == 200 and len(empty.json()["entries"]) == 3


def test_entry_history_validates_cursor_limit_dates_and_account(api_client: TestClient) -> None:
    account = _create_account()
    bad_cursor = api_client.get(
        f"/accounts/{account.id}/entries", params={"cursor": "not a cursor"}
    )
    bad_limit = api_client.get(f"/accounts/{account.id}/entries", params={"limit": 101})
    missing = api_client.get(f"/accounts/{uuid.uuid4()}/entries")
    bad_dates = api_client.get(
        f"/accounts/{account.id}/entries",
        params={"from_date": "2026-12-10T12:00:00Z", "to_date": "2026-12-10T11:00:00Z"},
    )
    assert bad_cursor.status_code == 422
    assert bad_cursor.json()["error"]["code"] == "invalid_cursor"
    assert bad_limit.status_code == 422
    assert bad_limit.json()["error"]["code"] == "request_validation_error"
    assert missing.status_code == 404
    assert bad_dates.status_code == 422
    assert bad_dates.json()["error"]["code"] == "invalid_entry_filter"
    _delete_unused_account(account.id)
