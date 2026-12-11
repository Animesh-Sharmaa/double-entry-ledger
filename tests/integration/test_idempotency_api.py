"""PostgreSQL-backed idempotency API, replay, expiry, and concurrency tests."""

import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import psycopg
import pytest
from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.db.repositories import (
    AccountBalance,
    AccountBalanceRepository,
    IdempotencyKeyRepository,
)
from app.db.transaction import transaction_scope
from app.domain.entities import Account
from app.main import create_app
from app.maintenance import cleanup_expired_idempotency_keys
from app.services.idempotency import IDEMPOTENCY_CLIENT_SCOPE, hash_request
from fastapi.testclient import TestClient
from httpx import Response

from tests.financial_fixtures import create_financial_test_account
from tests.security_helpers import AUTH_HEADERS, LEGACY_API_KEY, TEST_API_KEYS


@pytest.fixture()
def api_client() -> Iterator[TestClient]:
    with TestClient(
        create_app(Settings(api_keys=TEST_API_KEYS)),
        raise_server_exceptions=False,
        headers=AUTH_HEADERS,
    ) as client:
        yield client


def _create_account(*, balance_minor: int = 0) -> Account:
    return create_financial_test_account(name_prefix="step24", balance_minor=balance_minor)


def _headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid.uuid4())}


def _payload(
    operation: str, account_id: uuid.UUID, destination_id: uuid.UUID | None, amount: int
) -> dict[str, object]:
    if operation == "transfer":
        assert destination_id is not None
        return {
            "source_account_id": str(account_id),
            "destination_account_id": str(destination_id),
            "amount_minor": amount,
        }
    return {"account_id": str(account_id), "amount_minor": amount}


def _post(
    client: TestClient,
    operation: str,
    payload: dict[str, object],
    key: str,
) -> Response:
    endpoint = "/transfers" if operation == "transfer" else f"/{operation}s"
    return client.post(endpoint, json=payload, headers=_headers(key))


def _balance(account_id: uuid.UUID) -> int:
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            "SELECT balance_minor FROM account_balances WHERE account_id = %s", (account_id,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def _transactions_and_entries(account_id: uuid.UUID) -> tuple[int, int]:
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            """
            SELECT COUNT(DISTINCT t.id), COUNT(e.id)
            FROM transactions AS t
            JOIN entries AS e ON e.transaction_id = t.id
            WHERE e.account_id = %s
            """,
            (account_id,),
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def _transaction_entry_totals(transaction_id: uuid.UUID) -> tuple[int, int]:
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount_minor), 0) FROM entries "
            "WHERE transaction_id = %s",
            (transaction_id,),
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def _idempotency_record(key: str) -> tuple[str, int | None, dict[str, Any] | None] | None:
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            """
            SELECT request_hash, response_status, response_body
            FROM idempotency_keys
            WHERE client_id = %s AND key = %s
            """,
            ("test-client", key),
        ).fetchone()
    return None if row is None else (row[0], row[1], row[2])


@pytest.mark.parametrize("operation", ["transfer", "deposit", "withdrawal"])
def test_new_key_replays_identical_response_and_rejects_changed_payload(
    api_client: TestClient, operation: str
) -> None:
    source = _create_account(balance_minor=1_000)
    destination = _create_account(balance_minor=250) if operation == "transfer" else None
    source_activity = _transactions_and_entries(source.id)
    payload = _payload(operation, source.id, None if destination is None else destination.id, 100)
    key = str(uuid.uuid4())

    first = _post(api_client, operation, payload, key)
    equivalent_payload = {"description": None, **dict(reversed(list(payload.items())))}
    replay = _post(api_client, operation, equivalent_payload, key)

    assert first.status_code == replay.status_code == 201
    assert first.json() == replay.json()
    transaction_id = uuid.UUID(first.json()["id"])
    assert _transactions_and_entries(source.id) == (source_activity[0] + 1, source_activity[1] + 1)
    assert _transaction_entry_totals(transaction_id) == (2, 0)
    assert _balance(source.id) == (900 if operation != "deposit" else 1_100)
    if destination is not None:
        assert _balance(destination.id) == 350

    original_record = _idempotency_record(key)
    assert original_record is not None
    assert original_record[1] == 201
    assert original_record[2] == first.json()

    conflicting_payload = _payload(
        operation, source.id, None if destination is None else destination.id, 101
    )
    conflict = _post(api_client, operation, conflicting_payload, key)
    assert conflict.status_code == 409
    assert _idempotency_record(key) == original_record
    assert _transactions_and_entries(source.id) == (source_activity[0] + 1, source_activity[1] + 1)
    assert _transaction_entry_totals(transaction_id) == (2, 0)
    assert _balance(source.id) == (900 if operation != "deposit" else 1_100)


def test_missing_and_malformed_keys_are_rejected_without_claiming_a_key(
    api_client: TestClient,
) -> None:
    account = _create_account(balance_minor=10)
    activity_before = _transactions_and_entries(account.id)
    payload = {"account_id": str(account.id), "amount_minor": 1}

    missing = api_client.post("/deposits", json=payload)
    malformed = api_client.post("/deposits", json=payload, headers=_headers("bad key with spaces"))
    too_long = api_client.post("/deposits", json=payload, headers=_headers("k" * 256))

    assert missing.status_code == malformed.status_code == too_long.status_code == 422
    assert _transactions_and_entries(account.id) == activity_before
    assert _balance(account.id) == 10


def test_validation_failure_does_not_persist_a_key(api_client: TestClient) -> None:
    account = _create_account(balance_minor=0)
    key = str(uuid.uuid4())
    rejected = _post(
        api_client,
        "withdrawal",
        _payload("withdrawal", account.id, None, 1),
        key,
    )
    assert rejected.status_code == 422
    assert _idempotency_record(key) is None
    assert _transactions_and_entries(account.id) == (0, 0)


def test_database_rejects_a_committed_incomplete_idempotency_record() -> None:
    key = str(uuid.uuid4())
    pool = create_pool(Settings())
    pool.open(wait=True, timeout=5.0)
    try:
        with pytest.raises(psycopg.errors.CheckViolation), transaction_scope(pool) as connection:
            claim = IdempotencyKeyRepository.claim(
                connection,
                client_id=IDEMPOTENCY_CLIENT_SCOPE,
                key=key,
                request_hash="test-hash",
                retention_seconds=24 * 60 * 60,
            )
            assert claim.is_new
        assert _idempotency_record(key) is None
    finally:
        close_pool(pool)


def test_financial_failure_rolls_back_key_response_and_ledger_then_allows_retry(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _create_account(balance_minor=100)
    destination = _create_account()
    source_activity = _transactions_and_entries(source.id)
    key = str(uuid.uuid4())
    payload = _payload("transfer", source.id, destination.id, 25)
    original_update = AccountBalanceRepository.update_balance

    def fail_source_update(
        connection: psycopg.Connection, account_id: uuid.UUID, balance_minor: int
    ) -> AccountBalance | None:
        if account_id == source.id:
            raise psycopg.OperationalError("simulated connection loss after ledger writes")
        return original_update(connection, account_id, balance_minor)

    monkeypatch.setattr(
        AccountBalanceRepository, "update_balance", staticmethod(fail_source_update)
    )
    failed = _post(api_client, "transfer", payload, key)
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "database_unavailable"
    assert "simulated connection loss" not in failed.text
    assert _idempotency_record(key) is None
    assert _transactions_and_entries(source.id) == source_activity
    assert _balance(source.id) == 100
    assert _balance(destination.id) == 0

    monkeypatch.setattr(AccountBalanceRepository, "update_balance", staticmethod(original_update))
    retried = _post(api_client, "transfer", payload, key)
    assert retried.status_code == 201
    assert _idempotency_record(key) is not None
    assert _transactions_and_entries(source.id) == (source_activity[0] + 1, source_activity[1] + 1)
    assert _transaction_entry_totals(uuid.UUID(retried.json()["id"])) == (2, 0)
    assert _balance(source.id) == 75
    assert _balance(destination.id) == 25


def test_twenty_concurrent_identical_requests_create_one_transfer(
    api_client: TestClient,
) -> None:
    source = _create_account(balance_minor=1_000)
    destination = _create_account()
    source_activity = _transactions_and_entries(source.id)
    payload = _payload("transfer", source.id, destination.id, 10)
    key = str(uuid.uuid4())
    request_count = 20
    barrier = Barrier(request_count)

    def send_request() -> tuple[int, dict[str, Any]]:
        barrier.wait(timeout=10.0)
        response = _post(api_client, "transfer", payload, key)
        return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=request_count) as executor:
        responses = list(executor.map(lambda _: send_request(), range(request_count)))

    assert {status for status, _ in responses} == {201}
    bodies = [body for _, body in responses]
    assert all(body == bodies[0] for body in bodies)
    assert _transactions_and_entries(source.id) == (source_activity[0] + 1, source_activity[1] + 1)
    assert _transaction_entry_totals(uuid.UUID(bodies[0]["id"])) == (2, 0)
    assert _balance(source.id) == 990
    assert _balance(destination.id) == 10
    record = _idempotency_record(key)
    assert record is not None and record[2] == bodies[0]


def test_concurrent_conflicting_payloads_allow_only_one_winner(api_client: TestClient) -> None:
    source = _create_account(balance_minor=1_000)
    destination = _create_account()
    source_activity = _transactions_and_entries(source.id)
    key = str(uuid.uuid4())
    payloads = (
        _payload("transfer", source.id, destination.id, 100),
        _payload("transfer", source.id, destination.id, 200),
    )
    barrier = Barrier(2)

    def send(payload: dict[str, object]) -> tuple[int, dict[str, Any], int]:
        barrier.wait(timeout=5.0)
        response = _post(api_client, "transfer", payload, key)
        amount = payload["amount_minor"]
        assert isinstance(amount, int)
        return response.status_code, response.json(), amount

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(send, payloads))

    winners = [body for status, body, _ in results if status == 201]
    conflicts = [body for status, body, _ in results if status == 409]
    assert len(winners) == len(conflicts) == 1
    winning_amount = winners[0]["amount_minor"]
    assert any(amount == winning_amount for _, _, amount in results)
    assert _transactions_and_entries(source.id) == (source_activity[0] + 1, source_activity[1] + 1)
    assert _transaction_entry_totals(uuid.UUID(winners[0]["id"])) == (2, 0)
    assert _balance(source.id) == 1_000 - winning_amount
    assert _balance(destination.id) == winning_amount
    record = _idempotency_record(key)
    assert record is not None and record[2] == winners[0]


def test_different_keys_execute_independently(api_client: TestClient) -> None:
    account = _create_account()
    payload = _payload("deposit", account.id, None, 10)
    first = _post(api_client, "deposit", payload, str(uuid.uuid4()))
    second = _post(api_client, "deposit", payload, str(uuid.uuid4()))

    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert _transactions_and_entries(account.id) == (2, 2)
    assert _transaction_entry_totals(uuid.UUID(first.json()["id"])) == (2, 0)
    assert _transaction_entry_totals(uuid.UUID(second.json()["id"])) == (2, 0)
    assert _balance(account.id) == 20


def test_same_idempotency_key_is_isolated_between_api_clients(api_client: TestClient) -> None:
    source = _create_account(balance_minor=1_000)
    destination = _create_account()
    payload = {
        "source_account_id": str(source.id),
        "destination_account_id": str(destination.id),
        "amount_minor": 100,
    }
    key = str(uuid.uuid4())

    first = api_client.post("/transfers", json=payload, headers={"Idempotency-Key": key})
    second = api_client.post(
        "/transfers",
        json=payload,
        headers={
            "Idempotency-Key": key,
            "X-API-Key": "Second_Test_Key_0123456789_abcdefghijklmnopqrstuvwxyz",
        },
    )

    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert _transactions_and_entries(source.id) == (3, 3)
    assert _balance(source.id) == 800


def test_legacy_client_can_replay_pre_authentication_idempotency_record(
    api_client: TestClient,
) -> None:
    key = str(uuid.uuid4())
    payload = {
        "source_account_id": str(uuid.uuid4()),
        "destination_account_id": str(uuid.uuid4()),
        "amount_minor": 100,
    }
    request_hash = hash_request("transfer", payload)
    stored_response = {"id": str(uuid.uuid4()), "legacy_replay": True}
    pool = create_pool(Settings())
    pool.open(wait=True, timeout=5.0)
    try:
        with transaction_scope(pool) as connection:
            claim = IdempotencyKeyRepository.claim(
                connection,
                client_id=IDEMPOTENCY_CLIENT_SCOPE,
                key=key,
                request_hash=request_hash,
                retention_seconds=24 * 60 * 60,
            )
            assert claim.is_new
            assert (
                IdempotencyKeyRepository.save_response(
                    connection,
                    client_id=IDEMPOTENCY_CLIENT_SCOPE,
                    key=key,
                    response_status=201,
                    response_body=stored_response,
                )
                is not None
            )

        replay = api_client.post(
            "/transfers",
            json=payload,
            headers={"Idempotency-Key": key, "X-API-Key": LEGACY_API_KEY},
        )
        assert replay.status_code == 201
        assert replay.json() == stored_response
    finally:
        with transaction_scope(pool) as connection:
            connection.execute(
                "DELETE FROM idempotency_keys WHERE client_id = %s AND key = %s",
                (IDEMPOTENCY_CLIENT_SCOPE, key),
            )
        close_pool(pool)


def test_expired_key_can_execute_again_and_cleanup_keeps_financial_history(
    api_client: TestClient,
) -> None:
    account = _create_account()
    key = str(uuid.uuid4())
    payload = _payload("deposit", account.id, None, 10)
    first = _post(api_client, "deposit", payload, key)
    first_id = uuid.UUID(first.json()["id"])

    with psycopg.connect(Settings().migration_database_url) as connection:
        connection.execute(
            """
            UPDATE idempotency_keys
                SET created_at = now() - INTERVAL '25 hours'
            WHERE client_id = %s AND key = %s
            """,
            ("test-client", key),
        )

    second = _post(api_client, "deposit", payload, key)
    second_id = uuid.UUID(second.json()["id"])
    assert second.status_code == 201
    assert second_id != first_id
    assert _balance(account.id) == 20
    assert _transactions_and_entries(account.id) == (2, 2)
    assert _transaction_entry_totals(first_id) == (2, 0)
    assert _transaction_entry_totals(second_id) == (2, 0)

    with psycopg.connect(Settings().migration_database_url) as connection:
        connection.execute(
            """
            UPDATE idempotency_keys
                SET created_at = TIMESTAMPTZ '1900-01-01 00:00:00+00'
            WHERE client_id = %s AND key = %s
            """,
            ("test-client", key),
        )

    pool = create_pool(Settings())
    pool.open(wait=True, timeout=5.0)
    try:
        with (
            psycopg.connect(Settings().migration_database_url) as blocker,
            blocker.transaction(),
        ):
            blocker.execute(
                """
                    SELECT id FROM idempotency_keys
                    WHERE client_id = %s AND key = %s
                    FOR UPDATE
                    """,
                ("test-client", key),
            )
            with transaction_scope(pool) as connection:
                skipped = connection.execute(
                    """
                        WITH expired AS (
                            SELECT id FROM idempotency_keys
                            WHERE client_id = %s AND key = %s
                                AND created_at < now() - (86400 * INTERVAL '1 second')
                            ORDER BY created_at, id
                            FOR UPDATE SKIP LOCKED
                            LIMIT 10
                        )
                        DELETE FROM idempotency_keys AS keys USING expired
                        WHERE keys.id = expired.id
                        RETURNING keys.id
                        """,
                    ("test-client", key),
                ).fetchall()
            assert skipped == []

        deleted = cleanup_expired_idempotency_keys(pool, batch_size=10)
        assert deleted >= 1
    finally:
        close_pool(pool)

    assert _idempotency_record(key) is None
    with psycopg.connect(Settings().migration_database_url) as connection:
        row = connection.execute(
            """
            SELECT COUNT(*) FROM transactions WHERE id = ANY(%s)
            """,
            ([first_id, second_id],),
        ).fetchone()
    assert row == (2,)
    assert _transactions_and_entries(account.id) == (2, 2)
