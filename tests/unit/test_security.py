"""Unit tests for API authentication, rate limiting, and request-size enforcement."""

import uuid
from typing import Never, cast

import psycopg
import pytest
from app.api.accounts import AccountCreateRequest
from app.api.ledger import MovementCreateRequest
from app.api.security import parse_api_keys
from app.api.transfers import TransferCreateRequest
from app.config import Settings
from app.db.pool import check_db_connection, create_pool
from app.main import create_app
from fastapi import Request
from fastapi.testclient import TestClient
from psycopg_pool import ConnectionPool
from pydantic import ValidationError

from tests.security_helpers import TEST_API_KEY, TEST_API_KEYS


def _client(settings: Settings | None = None) -> TestClient:
    application = create_app(settings or Settings(api_keys=TEST_API_KEYS))
    application.state.db_pool = object()

    async def identify(request: Request) -> dict[str, str]:
        return {"client_id": request.state.client_id}

    async def echo_size(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    application.add_api_route("/_test/client", identify, methods=["GET"])
    application.add_api_route("/_test/body", echo_size, methods=["POST"])
    return TestClient(application)


def test_authentication_requires_a_single_valid_key() -> None:
    client = _client()
    assert client.get("/_test/client").status_code == 401
    assert client.get("/_test/client", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/_test/client", headers={"X-API-Key": TEST_API_KEY}).json() == {
        "client_id": "test-client"
    }
    assert (
        client.get(
            "/_test/client",
            headers=[("X-API-Key", TEST_API_KEY), ("X-API-Key", TEST_API_KEY)],
        ).status_code
        == 401
    )
    assert client.get("/accounts").status_code == 401


def test_health_is_public_and_invalid_key_configuration_fails_closed() -> None:
    client = TestClient(create_app(Settings(api_keys="")))
    assert client.get("/health").status_code == 200
    readiness = client.get("/ready")
    assert readiness.status_code == 503
    assert readiness.json() == {"status": "not_ready", "database": "unreachable"}
    assert client.get("/metrics").status_code == 503
    unavailable = client.get("/accounts")
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "api_key_configuration_error"


def test_rate_limit_is_per_client_and_returns_retry_after() -> None:
    settings = Settings(api_keys=TEST_API_KEYS, rate_limit_requests=1, rate_limit_window_seconds=30)
    client = _client(settings)
    first = client.get("/_test/client", headers={"X-API-Key": TEST_API_KEY})
    limited = client.get("/_test/client", headers={"X-API-Key": TEST_API_KEY})
    other = client.get(
        "/_test/client",
        headers={"X-API-Key": "Second_Test_Key_0123456789_abcdefghijklmnopqrstuvwxyz"},
    )
    assert first.status_code == 200
    assert limited.status_code == 429
    assert limited.headers["Retry-After"].isdigit()
    assert other.status_code == 200


def test_request_size_limit_and_api_key_validation() -> None:
    settings = Settings(api_keys=TEST_API_KEYS, max_request_body_bytes=4)
    client = _client(settings)
    accepted = client.post("/_test/body", content=b"1234", headers={"X-API-Key": TEST_API_KEY})
    rejected = client.post("/_test/body", content=b"12345", headers={"X-API-Key": TEST_API_KEY})
    assert accepted.status_code == 200
    assert rejected.status_code == 413

    for value in (
        "client=short",
        f"client={TEST_API_KEY};client={TEST_API_KEY}",
        f"client={TEST_API_KEY};other={TEST_API_KEY}",
        f"bad client={TEST_API_KEY}",
        f"client={'A' * 129}",
    ):
        try:
            parse_api_keys(value, minimum=32, maximum=128)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid API_KEYS configuration was accepted.")


def test_financial_amount_string_and_pagination_limits_are_applied() -> None:
    source_id = uuid.uuid4()
    destination_id = uuid.uuid4()
    max_amount = Settings().max_transaction_amount_minor
    TransferCreateRequest.model_validate(
        {
            "source_account_id": source_id,
            "destination_account_id": destination_id,
            "amount_minor": max_amount,
        }
    )
    invalid_requests = (
        (
            {
                "source_account_id": source_id,
                "destination_account_id": destination_id,
                "amount_minor": max_amount + 1,
            },
            TransferCreateRequest,
        ),
        ({"account_id": source_id, "amount_minor": max_amount + 1}, MovementCreateRequest),
        ({"name": "W" * 121, "currency": "USD"}, AccountCreateRequest),
        (
            {
                "source_account_id": source_id,
                "destination_account_id": destination_id,
                "amount_minor": 1,
                "description": "D" * 501,
            },
            TransferCreateRequest,
        ),
        (
            {"account_id": source_id, "amount_minor": 1, "description": "D" * 501},
            MovementCreateRequest,
        ),
    )
    for payload, schema in invalid_requests:
        with pytest.raises(ValidationError):
            schema.model_validate(payload)

    client = _client()
    response = client.get(
        f"/accounts/{source_id}/entries?limit=101", headers={"X-API-Key": TEST_API_KEY}
    )
    assert response.status_code == 422


def test_invalid_api_key_never_appears_in_response_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_marker = "Invalid_Secret_Key_Marker_0123456789"
    response = _client().get("/_test/client", headers={"X-API-Key": secret_marker})
    assert response.status_code == 401
    assert secret_marker not in response.text
    assert secret_marker not in caplog.text


def test_application_pool_rejects_administrative_database_urls() -> None:
    settings = Settings(database_url="postgresql://ledger:password@localhost/ledger")
    with pytest.raises(ValueError, match="restricted ledger_runtime"):
        create_pool(settings)


def test_database_health_logging_redacts_connection_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FailingPool:
        def connection(self, *, timeout: float) -> Never:
            raise psycopg.OperationalError(
                "postgresql://ledger:private-password@localhost:5432/ledger"
            )

    pool = cast(ConnectionPool[psycopg.Connection], FailingPool())
    assert not check_db_connection(pool)
    assert "private-password" not in caplog.text
    assert "postgresql://" not in caplog.text
    assert "OperationalError" in caplog.text
