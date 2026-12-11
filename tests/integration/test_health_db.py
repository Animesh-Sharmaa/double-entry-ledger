"""PostgreSQL-backed readiness endpoint tests."""

import psycopg
import pytest
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def _postgres_is_available(dsn: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=2):
            return True
    except psycopg.Error:
        return False


def test_health_endpoint_reports_process_liveness_without_database_dependency() -> None:
    settings = Settings()
    if not _postgres_is_available(settings.database_url):
        pytest.skip("PostgreSQL runtime connection is unavailable.")
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_endpoint_with_real_postgres() -> None:
    settings = Settings()
    if not _postgres_is_available(settings.database_url):
        pytest.skip("PostgreSQL runtime connection is unavailable.")
    with TestClient(create_app(settings)) as client:
        response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok"}
