"""Unit tests for configuration and the health-check endpoint."""

from app.api.health import router as health_router
from app.config import Settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pytest import MonkeyPatch


def _build_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.include_router(health_router)
    return test_app


def test_settings_defaults() -> None:
    """Verify default configuration values are populated."""
    settings = Settings()
    assert settings.app_name == "double-entry-ledger"
    assert settings.db_pool_min_size >= 1
    assert settings.db_pool_max_size >= settings.db_pool_min_size


def test_health_check_returns_ok_when_db_is_reachable(monkeypatch: MonkeyPatch) -> None:
    """GET /health returns 200 when the database pool reports connectivity."""
    test_app = _build_test_app()
    test_app.state.db_pool = object()
    monkeypatch.setattr("app.api.health.check_db_connection", lambda _pool: True)

    client = TestClient(test_app)
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_health_check_returns_503_when_db_pool_missing() -> None:
    """GET /health returns 503 when no database pool is attached."""
    test_app = _build_test_app()

    client = TestClient(test_app)
    response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "database": "unreachable"}


def test_health_check_returns_503_when_db_unreachable(monkeypatch: MonkeyPatch) -> None:
    """GET /health returns 503 when the database check fails."""
    test_app = _build_test_app()
    test_app.state.db_pool = object()
    monkeypatch.setattr("app.api.health.check_db_connection", lambda _pool: False)

    client = TestClient(test_app)
    response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "database": "unreachable"}
