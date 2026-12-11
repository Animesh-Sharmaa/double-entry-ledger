"""Prometheus exposition endpoint."""

import logging
from typing import cast

import psycopg
from fastapi import APIRouter, Request, Response
from psycopg_pool import ConnectionPool

from app.observability.metrics import metrics

logger = logging.getLogger(__name__)
router = APIRouter(tags=["observability"])


@router.get("/metrics", include_in_schema=False)
def metrics_endpoint(request: Request) -> Response:
    """Expose process metrics in the Prometheus text exposition format."""
    pool = cast(
        ConnectionPool[psycopg.Connection] | None, getattr(request.app.state, "db_pool", None)
    )
    try:
        metrics.update_pool(None if pool is None else pool.get_stats())
    except Exception as exc:
        logger.warning(
            "Unable to collect pool metrics",
            extra={"event_name": "pool_metrics_unavailable", "exception_type": type(exc).__name__},
        )
    return Response(metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8")
