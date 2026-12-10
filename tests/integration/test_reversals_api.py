"""PostgreSQL-backed reversal, rollback, and at-most-once API tests."""

import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import psycopg
import pytest
from app.config import Settings
from app.db.repositories import AccountBalance, AccountBalanceRepository, AccountRepository
from app.domain.entities import Account, AccountStatus
from app.main import create_app
from fastapi.testclient import TestClient
from httpx import Response


@pytest.fixture()
def api_client() -> Iterator[TestClient]:
    with TestClient(create_app(Settings()), raise_server_exceptions=False) as client:
        yield client


def _create_account(
    *,
    balance_minor: int = 0,
    overdraft_limit_minor: int = 0,
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        name=f"step25-{uuid.uuid4()}",
        currency="USD",
        overdraft_limit_minor=overdraft_limit_minor,
        status=status,
    )
    with psycopg.connect(Settings().database_url) as connection:
        AccountRepository.create(connection, account)
        balance = AccountBalanceRepository.create_for_account(connection, account.id)
        assert balance is not None
        if balance_minor:
            assert (
                AccountBalanceRepository.update_balance(connection, account.id, balance_minor)
                is not None
            )
    return account


def _headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid.uuid4())}


def _transfer(
    client: TestClient, source: Account, destination: Account, amount_minor: int
) -> Response:
    return client.post(
        "/transfers",
        json={
            "source_account_id": str(source.id),
            "destination_account_id": str(destination.id),
            "amount_minor": amount_minor,
        },
        headers=_headers(),
    )


def _balance(account_id: uuid.UUID) -> int:
    with psycopg.connect(Settings().database_url) as connection:
        row = connection.execute(
            "SELECT balance_minor FROM account_balances WHERE account_id = %s",
            (account_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _transaction_counts(transaction_id: uuid.UUID) -> tuple[int, int, int]:
    with psycopg.connect(Settings().database_url) as connection:
        row = connection.execute(
            """
            SELECT COUNT(DISTINCT t.id), COUNT(e.id), COALESCE(SUM(e.amount_minor), 0)
            FROM transactions AS t
            LEFT JOIN entries AS e ON e.transaction_id = t.id
            WHERE t.id = %s
            """,
            (transaction_id,),
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1]), int(row[2])


def _reversal_count(transaction_id: uuid.UUID) -> int:
    with psycopg.connect(Settings().database_url) as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE reverses_transaction_id = %s",
            (transaction_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _reverse(
    client: TestClient,
    transaction_id: uuid.UUID,
    *,
    key: str | None = None,
    description: str | None = None,
) -> Response:
    body: dict[str, object] | None = None
    if description is not None:
        body = {"description": description}
    return client.post(
        f"/transactions/{transaction_id}/reverse",
        json=body,
        headers=_headers(key),
    )


@pytest.mark.parametrize("transaction_type", ["deposit", "withdrawal", "transfer"])
def test_reversal_posts_opposite_entries_and_preserves_original(
    api_client: TestClient, transaction_type: str
) -> None:
    first = _create_account(balance_minor=100 if transaction_type != "deposit" else 0)
    second = _create_account(balance_minor=20) if transaction_type == "transfer" else None

    if transaction_type == "deposit":
        original_response = api_client.post(
            "/deposits",
            json={"account_id": str(first.id), "amount_minor": 30},
            headers=_headers(),
        )
        expected_balances = {first.id: 0}
    elif transaction_type == "withdrawal":
        original_response = api_client.post(
            "/withdrawals",
            json={"account_id": str(first.id), "amount_minor": 30},
            headers=_headers(),
        )
        expected_balances = {first.id: 100}
    else:
        assert second is not None
        original_response = _transfer(api_client, first, second, 30)
        expected_balances = {first.id: 100, second.id: 20}

    assert original_response.status_code == 201
    original_id = uuid.UUID(original_response.json()["id"])
    original_before = api_client.get(f"/transactions/{original_id}").json()
    original_sums = _transaction_counts(original_id)
    assert original_sums[1] == 2 and original_sums[2] == 0

    response = _reverse(api_client, original_id, description="requested correction")
    assert response.status_code == 201
    reversal = response.json()
    reversal_id = uuid.UUID(reversal["id"])
    assert reversal["type"] == "reversal"
    assert reversal["reverses_transaction_id"] == str(original_id)
    assert reversal["description"] == "requested correction"
    assert _transaction_counts(reversal_id)[1:] == (2, 0)
    assert _reversal_count(original_id) == 1

    original_by_account = {
        entry["account_id"]: entry["amount_minor"] for entry in original_before["entries"]
    }
    reversal_by_account = {
        entry["account_id"]: entry["amount_minor"] for entry in reversal["entries"]
    }
    assert reversal_by_account == {
        account_id: -amount for account_id, amount in original_by_account.items()
    }
    assert api_client.get(f"/transactions/{original_id}").json() == original_before
    assert {
        account.id: _balance(account.id) for account in (first, second) if account is not None
    } == expected_balances

    history = api_client.get(f"/transactions/{reversal_id}")
    assert history.status_code == 200
    assert history.json() == reversal


def test_unknown_transaction_returns_not_found(api_client: TestClient) -> None:
    response = _reverse(api_client, uuid.uuid4())
    assert response.status_code == 404


def test_already_reversed_transaction_returns_conflict(api_client: TestClient) -> None:
    source = _create_account(balance_minor=100)
    destination = _create_account()
    original = _transfer(api_client, source, destination, 25)
    assert original.status_code == 201
    original_id = uuid.UUID(original.json()["id"])

    first = _reverse(api_client, original_id)
    second = _reverse(api_client, original_id)

    assert first.status_code == 201
    assert second.status_code == 409
    assert _reversal_count(original_id) == 1
    assert _balance(source.id) == 100
    assert _balance(destination.id) == 0


def test_concurrent_reversals_allow_only_one_success(api_client: TestClient) -> None:
    source = _create_account(balance_minor=100)
    destination = _create_account()
    original = _transfer(api_client, source, destination, 25)
    assert original.status_code == 201
    original_id = uuid.UUID(original.json()["id"])
    count = 12
    barrier = Barrier(count)

    def reverse_once(_: int) -> tuple[int, dict[str, Any]]:
        barrier.wait(timeout=10.0)
        response = _reverse(api_client, original_id)
        return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=count) as executor:
        outcomes = list(executor.map(reverse_once, range(count)))

    assert sum(status == 201 for status, _ in outcomes) == 1
    assert sum(status == 409 for status, _ in outcomes) == count - 1
    assert _reversal_count(original_id) == 1
    reversal_id = uuid.UUID(next(body["id"] for status, body in outcomes if status == 201))
    assert _transaction_counts(reversal_id)[1:] == (2, 0)
    assert _balance(source.id) == 100
    assert _balance(destination.id) == 0


def test_reversal_idempotency_replays_response_and_conflicts_on_new_payload(
    api_client: TestClient,
) -> None:
    source = _create_account(balance_minor=100)
    destination = _create_account()
    original = _transfer(api_client, source, destination, 25)
    original_id = uuid.UUID(original.json()["id"])
    key = str(uuid.uuid4())

    first = _reverse(api_client, original_id, key=key, description="corrected")
    replay = _reverse(api_client, original_id, key=key, description="corrected")
    conflict = _reverse(api_client, original_id, key=key, description="different")

    assert first.status_code == replay.status_code == 201
    assert first.content == replay.content
    assert conflict.status_code == 409
    assert _reversal_count(original_id) == 1


def test_spent_counterparty_funds_reject_reversal_without_partial_changes(
    api_client: TestClient,
) -> None:
    source = _create_account(balance_minor=100)
    counterparty = _create_account()
    third = _create_account()
    original = _transfer(api_client, source, counterparty, 60)
    assert original.status_code == 201
    original_id = uuid.UUID(original.json()["id"])
    spent = _transfer(api_client, counterparty, third, 60)
    assert spent.status_code == 201
    balances_before = tuple(_balance(account.id) for account in (source, counterparty, third))

    rejected = _reverse(api_client, original_id)

    assert rejected.status_code == 422
    assert _reversal_count(original_id) == 0
    assert tuple(_balance(account.id) for account in (source, counterparty, third)) == (
        balances_before
    )
    assert _transaction_counts(original_id)[1:] == (2, 0)


def test_failure_after_first_balance_update_rolls_back_reversal_and_key(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _create_account(balance_minor=100)
    destination = _create_account()
    original = _transfer(api_client, source, destination, 25)
    assert original.status_code == 201
    original_id = uuid.UUID(original.json()["id"])
    key = str(uuid.uuid4())
    original_update = AccountBalanceRepository.update_balance
    updates = 0

    def fail_on_second_update(
        connection: psycopg.Connection, account_id: uuid.UUID, balance_minor: int
    ) -> AccountBalance | None:
        nonlocal updates
        updates += 1
        if updates == 2:
            raise RuntimeError("simulated failure during reversal balance updates")
        return original_update(connection, account_id, balance_minor)

    monkeypatch.setattr(
        AccountBalanceRepository, "update_balance", staticmethod(fail_on_second_update)
    )
    balances_before = (_balance(source.id), _balance(destination.id))
    failed = _reverse(api_client, original_id, key=key)

    assert failed.status_code == 500
    assert _reversal_count(original_id) == 0
    assert (_balance(source.id), _balance(destination.id)) == balances_before
    with psycopg.connect(Settings().database_url) as connection:
        record = connection.execute(
            "SELECT COUNT(*) FROM idempotency_keys WHERE key = %s", (key,)
        ).fetchone()
    assert record == (0,)
