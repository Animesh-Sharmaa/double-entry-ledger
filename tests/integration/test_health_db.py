"""Integration tests verifying FastAPI health check against real PostgreSQL."""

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


def test_health_endpoint_with_real_postgres() -> None:
    """Verify GET /health succeeds against a live PostgreSQL instance."""
    settings = Settings()
    if not _postgres_is_available(settings.database_url):
        pytest.skip(f"PostgreSQL is not reachable at {settings.database_url}")

    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
