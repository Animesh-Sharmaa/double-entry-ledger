"""Unit tests for configuration, liveness, and readiness behavior."""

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
    settings = Settings()
    assert settings.app_name == "double-entry-ledger"
    assert settings.db_pool_min_size >= 1
    assert settings.db_pool_max_size >= settings.db_pool_min_size


def test_health_is_process_liveness_independent_of_database() -> None:
    response = TestClient(_build_test_app()).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_returns_503_when_pool_missing() -> None:
    response = TestClient(_build_test_app()).get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "database": "unreachable"}


def test_readiness_reports_database_available(monkeypatch: MonkeyPatch) -> None:
    test_app = _build_test_app()
    test_app.state.db_pool = object()
    monkeypatch.setattr("app.api.health.check_db_connection", lambda _pool: True)
    response = TestClient(test_app).get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok"}


def test_readiness_returns_503_when_database_is_unavailable(monkeypatch: MonkeyPatch) -> None:
    test_app = _build_test_app()
    test_app.state.db_pool = object()
    monkeypatch.setattr("app.api.health.check_db_connection", lambda _pool: False)
    response = TestClient(test_app).get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "database": "unreachable"}
