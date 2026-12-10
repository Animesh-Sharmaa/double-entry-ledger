"""Administrative read-only integrity reporting endpoints."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.db.transaction import DatabaseUnavailableError
from app.services.reconciliation import ReconciliationService

router = APIRouter(prefix="/admin", tags=["admin"])


class ReconciliationDiscrepancyResponse(BaseModel):
    """A concise diagnostic with identifiers and relevant observed values."""

    entity_type: str
    entity_id: str
    account_id: UUID | None
    transaction_id: UUID | None
    related_transaction_id: UUID | None
    currency: str | None
    details: dict[str, str | int | bool | None] | None


class ReconciliationCheckResponse(BaseModel):
    """Result and findings for one reconciliation check."""

    name: str
    passed: bool
    affected_count: int
    discrepancies: tuple[ReconciliationDiscrepancyResponse, ...]


class ReconciliationResponse(BaseModel):
    """Point-in-time ledger integrity report."""

    checked_at: datetime
    status: Literal["consistent", "inconsistent"]
    consistent: bool
    discrepancy_count: int
    affected_account_count: int
    affected_transaction_count: int
    checks: tuple[ReconciliationCheckResponse, ...]


def get_reconciliation_service(request: Request) -> ReconciliationService:
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        raise DatabaseUnavailableError("The database connection pool is not available.")
    return ReconciliationService(pool)


@router.get("/reconciliation", response_model=ReconciliationResponse)
def get_reconciliation(
    service: Annotated[ReconciliationService, Depends(get_reconciliation_service)],
) -> ReconciliationResponse:
    """Check the ledger using one repeatable-read, read-only PostgreSQL snapshot."""
    report = service.reconcile()
    return ReconciliationResponse(
        checked_at=report.checked_at,
        status=report.status,
        consistent=report.consistent,
        discrepancy_count=report.discrepancy_count,
        affected_account_count=report.affected_account_count,
        affected_transaction_count=report.affected_transaction_count,
        checks=tuple(
            ReconciliationCheckResponse(
                name=check.name,
                passed=check.passed,
                affected_count=check.affected_count,
                discrepancies=tuple(
                    ReconciliationDiscrepancyResponse(
                        entity_type=issue.entity_type,
                        entity_id=issue.entity_id,
                        account_id=issue.account_id,
                        transaction_id=issue.transaction_id,
                        related_transaction_id=issue.related_transaction_id,
                        currency=issue.currency,
                        details=None if issue.details is None else dict(issue.details),
                    )
                    for issue in check.discrepancies
                ),
            )
            for check in report.checks
        ),
    )
