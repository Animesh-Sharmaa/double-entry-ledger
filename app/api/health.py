"""Process liveness and database readiness endpoints."""

from typing import Literal, cast

import psycopg
from fastapi import APIRouter, Request, Response, status
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from app.db.pool import check_db_connection

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Safe process-health response."""

    status: Literal["ok"] = "ok"


class ReadinessResponse(BaseModel):
    """Safe database-readiness response."""

    status: Literal["ready", "not_ready"]
    database: Literal["ok", "unreachable"]


@router.get("/health", response_model=HealthResponse)
def health_check() -> HealthResponse:
    """Report process liveness without depending on downstream services."""
    return HealthResponse()


@router.get("/ready", response_model=ReadinessResponse)
def readiness_check(request: Request, response: Response) -> ReadinessResponse:
    """Report whether PostgreSQL is available to serve application requests."""
    pool = cast(
        ConnectionPool[psycopg.Connection] | None, getattr(request.app.state, "db_pool", None)
    )
    if pool is None or not check_db_connection(pool):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return ReadinessResponse(status="not_ready", database="unreachable")
    return ReadinessResponse(status="ready", database="ok")
