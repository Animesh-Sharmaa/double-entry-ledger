"""Health check endpoint verifying API and PostgreSQL readiness."""

from typing import Literal, cast

import psycopg
from fastapi import APIRouter, Request, Response, status
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from app.db.pool import check_db_connection

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Response payload for the service health check."""

    status: Literal["ok", "degraded"]
    database: Literal["ok", "unreachable"]


@router.get("/health", response_model=HealthResponse)
def health_check(request: Request, response: Response) -> HealthResponse:
    """Report whether the API is running and PostgreSQL is reachable."""
    pool = cast(
        ConnectionPool[psycopg.Connection] | None, getattr(request.app.state, "db_pool", None)
    )
    if pool is None or not check_db_connection(pool):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="degraded", database="unreachable")

    return HealthResponse(status="ok", database="ok")
