"""Unit tests for consistent and sanitized API error responses."""

import logging
from collections.abc import Callable

import psycopg
import pytest
from app.config import Settings
from app.db.transaction import (
    DatabaseDeadlockError,
    DatabaseLockTimeoutError,
    DatabaseStatementTimeoutError,
    DatabaseUnavailableError,
)
from app.domain.exceptions import InsufficientFundsError, InvalidAmountError
from app.main import create_app
from app.services.ledger import InvalidEntryCursorError
from fastapi.testclient import TestClient
from psycopg_pool import PoolClosed, PoolTimeout

from tests.security_helpers import AUTH_HEADERS


def _test_client() -> TestClient:
    """Build an app without entering its database-backed lifespan."""
    application = create_app(Settings())
    application.state.db_pool = object()

    def _raise(exception: Exception) -> Callable[[], None]:
        def endpoint() -> None:
            raise exception

        return endpoint

    for path, exception in (
        ("domain", InsufficientFundsError("private balance detail")),
        ("invalid-amount", InvalidAmountError("secret amount input")),
        ("invalid-cursor", InvalidEntryCursorError("secret cursor")),
        ("unavailable", DatabaseUnavailableError("postgres://secret/internal")),
        ("pool-closed", PoolClosed("closed pool state")),
        ("pool-timeout", PoolTimeout("pool has private worker state")),
        ("connection", psycopg.OperationalError("secret connection string")),
        ("lock-timeout", DatabaseLockTimeoutError("lock detail", sqlstate="55P03")),
        (
            "statement-timeout",
            DatabaseStatementTimeoutError("statement detail", sqlstate="57014"),
        ),
        ("deadlock", DatabaseDeadlockError("deadlock detail", sqlstate="40P01")),
        ("internal", RuntimeError("SQL and password=private")),
    ):
        application.add_api_route(f"/_test/errors/{path}", _raise(exception), methods=["GET"])
    return TestClient(application, raise_server_exceptions=False, headers=AUTH_HEADERS)


def test_domain_error_uses_stable_safe_error_envelope() -> None:
    client = _test_client()
    response = client.get("/_test/errors/domain")

    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "insufficient_funds",
            "message": "The account has insufficient available funds.",
        }
    }
    assert "private balance detail" not in response.text


def test_invalid_amount_domain_error_uses_safe_message() -> None:
    client = _test_client()
    response = client.get("/_test/errors/invalid-amount")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_amount"
    assert "secret amount input" not in response.text


def test_invalid_cursor_uses_safe_error_code() -> None:
    client = _test_client()
    response = client.get("/_test/errors/invalid-cursor")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_cursor"
    assert "secret cursor" not in response.text


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("unavailable", 503, "database_unavailable"),
        ("pool-closed", 503, "database_unavailable"),
        ("pool-timeout", 503, "database_unavailable"),
        ("connection", 503, "database_unavailable"),
        ("lock-timeout", 503, "database_lock_timeout"),
        ("statement-timeout", 503, "database_statement_timeout"),
        ("deadlock", 503, "database_deadlock"),
    ],
)
def test_database_failures_have_safe_stable_codes(path: str, status: int, code: str) -> None:
    client = _test_client()
    response = client.get(f"/_test/errors/{path}")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert "Traceback" not in response.text
    assert "secret" not in response.text


def test_unexpected_error_is_logged_but_not_exposed(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="app.api.errors")
    client = _test_client()

    response = client.get("/_test/errors/internal")

    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "internal_error", "message": "An internal error occurred."}
    }
    assert "Traceback" not in response.text
    assert "password=private" not in response.text
    assert "internal_error" in caplog.text
    assert "password=private" not in caplog.text


@pytest.mark.parametrize(
    ("path", "method", "payload", "headers", "query", "marker"),
    [
        ("/transfers", "POST", {}, {}, "", "private-request-marker"),
        (
            "/transfers",
            "POST",
            {
                "source_account_id": "private-request-marker",
                "destination_account_id": "bad-uuid",
                "amount_minor": 0,
            },
            {"Idempotency-Key": "bad key"},
            "",
            "private-request-marker",
        ),
        (
            "/transfers",
            "POST",
            {
                "source_account_id": "f9894273-d80f-48f6-8fc6-f5a8201db30b",
                "destination_account_id": "97be04db-328b-4f54-81d2-0805c4149540",
                "amount_minor": -1,
            },
            {"Idempotency-Key": "valid-test-key"},
            "",
            "private-request-marker",
        ),
        (
            "/accounts",
            "POST",
            {"name": "private-request-marker", "currency": "usd"},
            {},
            "",
            "private-request-marker",
        ),
        (
            "/accounts/not-a-uuid/entries",
            "GET",
            None,
            {},
            "limit=0",
            "private-request-marker",
        ),
    ],
)
def test_request_validation_is_consistent_and_does_not_echo_input(
    path: str,
    method: str,
    payload: object,
    headers: dict[str, str],
    query: str,
    marker: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _test_client()
    url = path if not query else f"{path}?{query}"
    response = client.request(method, url, json=payload, headers=headers)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "request_validation_error"
    assert response.json()["error"]["message"] == "Request validation failed."
    assert isinstance(response.json()["error"]["details"]["issues"], list)
    assert all(
        "input" not in issue and "ctx" not in issue
        for issue in response.json()["error"]["details"]["issues"]
    )
    assert marker not in response.text
    assert marker not in caplog.text


def test_malformed_json_returns_validation_envelope() -> None:
    client = _test_client()
    response = client.post(
        "/accounts",
        content="{not-json-secret",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "request_validation_error"
    assert "not-json-secret" not in response.text


def test_http_exception_uses_the_same_response_envelope() -> None:
    from fastapi import HTTPException

    application = create_app(Settings())

    def bad_filter() -> None:
        raise HTTPException(status_code=422, detail="from_date must include a timezone.")

    application.add_api_route("/_test/http-error", bad_filter, methods=["GET"])
    response = TestClient(application, raise_server_exceptions=False, headers=AUTH_HEADERS).get(
        "/_test/http-error"
    )

    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "request_validation_error",
            "message": "Request validation failed.",
        }
    }
