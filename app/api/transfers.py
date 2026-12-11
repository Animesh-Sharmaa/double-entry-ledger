"""HTTP endpoint and schemas for single-threaded ledger transfers."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints

from app.config import get_settings
from app.db.transaction import DatabaseUnavailableError
from app.domain.entities import TransactionType
from app.services.idempotency import IdempotencyContext, StoredHttpResponse, hash_request
from app.services.transfers import TransferResult, TransferService

router = APIRouter(tags=["transfers"])

_settings = get_settings()
TransferAmount = Annotated[int, Field(strict=True, gt=0, le=_settings.max_transaction_amount_minor)]
TransferDescription = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=_settings.max_description_length)
]
IdempotencyKeyHeader = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9._:-]+$",
    ),
]


class TransferCreateRequest(BaseModel):
    """Validated fields for a transfer between two existing accounts."""

    source_account_id: UUID
    destination_account_id: UUID
    amount_minor: TransferAmount
    description: TransferDescription | None = None


class TransferEntryResponse(BaseModel):
    """One signed ledger posting line in the transfer response."""

    account_id: UUID
    amount_minor: int
    currency: str


class TransferResponse(BaseModel):
    """Committed transfer and its two ledger entries."""

    id: UUID
    type: TransactionType
    source_account_id: UUID
    destination_account_id: UUID
    amount_minor: int
    currency: str
    description: str | None
    created_at: datetime
    entries: tuple[TransferEntryResponse, TransferEntryResponse]


def get_transfer_service(request: Request) -> TransferService:
    """Resolve the application pool and transfer use case for this request."""
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        raise DatabaseUnavailableError("The database connection pool is not available.")
    return TransferService(pool=pool)


def _response(result: TransferResult) -> TransferResponse:
    transaction = result.transaction
    if transaction.created_at is None or len(transaction.entries) != 2:
        raise RuntimeError("The persisted transfer response is incomplete.")
    entries = tuple(
        TransferEntryResponse(
            account_id=entry.account_id,
            amount_minor=entry.amount.amount_minor,
            currency=entry.amount.currency,
        )
        for entry in transaction.entries
    )
    return TransferResponse(
        id=transaction.id,
        type=transaction.type,
        source_account_id=result.source_account_id,
        destination_account_id=result.destination_account_id,
        amount_minor=result.amount.amount_minor,
        currency=result.amount.currency,
        description=transaction.description,
        created_at=transaction.created_at,
        entries=(entries[0], entries[1]),
    )


def _response_body(result: TransferResult) -> dict[str, object]:
    """Serialize the API response while the financial transaction is still open."""
    return _response(result).model_dump(mode="json")


def _stored_response(response: StoredHttpResponse) -> JSONResponse:
    return JSONResponse(status_code=response.status_code, content=dict(response.body))


@router.post("/transfers", response_model=TransferResponse, status_code=status.HTTP_201_CREATED)
def create_transfer(
    payload: TransferCreateRequest,
    idempotency_key: IdempotencyKeyHeader,
    service: Annotated[TransferService, Depends(get_transfer_service)],
    request: Request,
) -> JSONResponse:
    """Execute once per Idempotency-Key and replay the stored transfer response."""
    result = service.transfer_idempotent(
        source_account_id=payload.source_account_id,
        destination_account_id=payload.destination_account_id,
        amount_minor=payload.amount_minor,
        description=payload.description,
        idempotency=IdempotencyContext(
            key=idempotency_key,
            request_hash=hash_request(
                "transfer", payload.model_dump(mode="json", exclude_none=True)
            ),
            response_factory=_response_body,
            client_id=request.state.idempotency_client_id,
        ),
    )
    request.state.transaction_id = result.body.get("id")
    return _stored_response(result)
