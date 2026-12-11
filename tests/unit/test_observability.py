"""Observability format, middleware, and Prometheus exposition tests."""

import json
import logging

from app.api.metrics import router as metrics_router
from app.observability.logging import JsonLogFormatter
from app.observability.metrics import Metrics, metrics
from app.observability.middleware import ObservabilityMiddleware
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_json_formatter_includes_correlation_fields_and_redacts_secrets() -> None:
    record = logging.LogRecord(
        "app.test",
        logging.INFO,
        __file__,
        1,
        "request failed password=very-secret api_key=private-key postgresql://user:db-secret@host/db",
        (),
        None,
    )
    record.event_name = "request_failed"
    record.request_id = "req-123"
    record.transaction_id = "tx-456"
    rendered = JsonLogFormatter().format(record)
    data = json.loads(rendered)
    assert data["timestamp"]
    assert data["level"] == "INFO"
    assert data["event"] == "request_failed"
    assert data["request_id"] == "req-123"
    assert data["transaction_id"] == "tx-456"
    assert "very-secret" not in rendered
    assert "private-key" not in rendered
    assert "db-secret" not in rendered

    record.msg = 'credentials {"password":"json-secret","api_key":"json-key"}'
    rendered = JsonLogFormatter().format(record)
    assert "json-secret" not in rendered
    assert "json-key" not in rendered


def test_request_id_is_generated_or_safely_propagated_and_returned() -> None:
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)

    @app.get("/resource")
    def resource() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    accepted = client.get("/resource", headers={"X-Request-ID": "client-request:1"})
    generated = client.get("/resource", headers={"X-Request-ID": "bad\r\nvalue"})
    assert accepted.headers["x-request-id"] == "client-request:1"
    assert generated.headers["x-request-id"] != "bad\r\nvalue"
    assert len(generated.headers["x-request-id"]) == 36


def test_metrics_registry_tracks_http_pool_lock_and_transfer_metrics() -> None:
    registry = Metrics()
    registry.record_http("POST", "/transfers", 201, 0.12)
    registry.record_http("POST", "/transfers", 503, 0.5)
    registry.observe("ledger_db_lock_wait_seconds", 0.03, lock_type="account_balance")
    registry.update_pool({"pool_size": 4, "pool_available": 2, "requests_waiting": 1})
    output = registry.render()
    assert 'http_requests_total{method="POST",route="/transfers",status_code="201"} 1' in output
    assert 'ledger_transfers_total{result="success"} 1' in output
    assert 'ledger_transfers_total{result="failure"} 1' in output
    assert "http_request_duration_seconds_bucket" in output
    assert "ledger_db_lock_wait_seconds_count" in output
    assert 'ledger_db_pool_connections{state="used"} 2' in output
    assert 'ledger_db_pool_connections{state="idle"} 2' in output
    assert "ledger_db_pool_requests_waiting 1" in output


def test_metrics_endpoint_exposes_prometheus_content_type_and_metrics() -> None:
    app = FastAPI()
    app.include_router(metrics_router)
    app.add_middleware(ObservabilityMiddleware)
    response = TestClient(app).get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "http_requests_total" in response.text
    assert "ledger_db_pool_connections" in response.text
    assert metrics.render()


def test_error_response_keeps_request_id_and_failure_metric() -> None:
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware)

    @app.get("/failure")
    def failure() -> None:
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="unavailable")

    response = TestClient(app).get("/failure", headers={"X-Request-ID": "trace-503"})
    assert response.status_code == 503
    assert response.headers["x-request-id"] == "trace-503"
    assert 'http_requests_failure_total{method="GET",route="/failure"}' in metrics.render()
