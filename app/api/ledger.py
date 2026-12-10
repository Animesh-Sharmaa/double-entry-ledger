"""HTTP schemas and routes for cash movements and ledger reads."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints

from app.db.transaction import DatabaseUnavailableError
from app.domain.entities import Entry, Transaction, TransactionType
from app.domain.money import BIGINT_MAX
from app.services.idempotency import IdempotencyContext, StoredHttpResponse, hash_request
from app.services.ledger import (
    EntryPage,
    LedgerMovementService,
    LedgerReadService,
    MovementResult,
)
from app.services.reversals import ReversalService

router = APIRouter(tags=["ledger"])

MovementAmount = Annotated[int, Field(strict=True, gt=0, le=BIGINT_MAX)]
MovementDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
IdempotencyKeyHeader = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9._:-]+$",
    ),
]


class MovementCreateRequest(BaseModel):
    """Positive amount and customer account details for a deposit or withdrawal."""

    account_id: UUID
    amount_minor: MovementAmount
    description: MovementDescription | None = None


class ReversalCreateRequest(BaseModel):
    """Optional description for a full reversal of a posted transaction."""

    description: MovementDescription | None = None


class LedgerEntryResponse(BaseModel):
    """One persisted, signed posting line."""

    id: int
    transaction_id: UUID
    account_id: UUID
    amount_minor: int
    currency: str
    created_at: datetime


class MovementResponse(BaseModel):
    """Committed cash movement and both balanced ledger entries."""

    id: UUID
    type: TransactionType
    account_id: UUID
    amount_minor: int
    currency: str
    description: str | None
    created_at: datetime
    entries: tuple[LedgerEntryResponse, LedgerEntryResponse]


class TransactionResponse(BaseModel):
    """Transaction header and all associated ledger entries."""

    id: UUID
    type: TransactionType
    reverses_transaction_id: UUID | None
    description: str | None
    created_at: datetime
    entries: tuple[LedgerEntryResponse, ...]


class AccountEntryResponse(LedgerEntryResponse):
    """Account history entry including its transaction category."""

    type: TransactionType


class AccountEntryPageResponse(BaseModel):
    """Page of account history and optional next-page cursor."""

    entries: tuple[AccountEntryResponse, ...]
    next_cursor: str | None


def get_movement_service(request: Request) -> LedgerMovementService:
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        raise DatabaseUnavailableError("The database connection pool is not available.")
    return LedgerMovementService(pool)


def get_read_service(request: Request) -> LedgerReadService:
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        raise DatabaseUnavailableError("The database connection pool is not available.")
    return LedgerReadService(pool)


def get_reversal_service(request: Request) -> ReversalService:
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        raise DatabaseUnavailableError("The database connection pool is not available.")
    return ReversalService(pool)


def _entry_response(entry: Entry) -> LedgerEntryResponse:
    if entry.id is None or entry.created_at is None:
        raise RuntimeError("The persisted ledger entry response is incomplete.")
    return LedgerEntryResponse(
        id=entry.id,
        transaction_id=entry.transaction_id,
        account_id=entry.account_id,
        amount_minor=entry.amount.amount_minor,
        currency=entry.amount.currency,
        created_at=entry.created_at,
    )


def _movement_response(result: MovementResult) -> MovementResponse:
    transaction = result.transaction
    if transaction.created_at is None or len(transaction.entries) != 2:
        raise RuntimeError("The persisted movement response is incomplete.")
    return MovementResponse(
        id=transaction.id,
        type=transaction.type,
        account_id=result.account_id,
        amount_minor=result.amount.amount_minor,
        currency=result.amount.currency,
        description=transaction.description,
        created_at=transaction.created_at,
        entries=(_entry_response(transaction.entries[0]), _entry_response(transaction.entries[1])),
    )


def _movement_response_body(result: MovementResult) -> dict[str, object]:
    """Serialize the API response while the financial transaction is still open."""
    return _movement_response(result).model_dump(mode="json")


def _stored_response(response: StoredHttpResponse) -> JSONResponse:
    return JSONResponse(status_code=response.status_code, content=dict(response.body))


def _transaction_response(transaction: Transaction) -> TransactionResponse:
    if transaction.created_at is None:
        raise RuntimeError("The persisted transaction response is incomplete.")
    return TransactionResponse(
        id=transaction.id,
        type=transaction.type,
        reverses_transaction_id=transaction.reverses_transaction_id,
        description=transaction.description,
        created_at=transaction.created_at,
        entries=tuple(_entry_response(entry) for entry in transaction.entries),
    )


def _transaction_response_body(transaction: Transaction) -> dict[str, object]:
    """Serialize a transaction for replay storage before its transaction commits."""
    return _transaction_response(transaction).model_dump(mode="json")


@router.post("/deposits", response_model=MovementResponse, status_code=status.HTTP_201_CREATED)
def create_deposit(
    payload: MovementCreateRequest,
    idempotency_key: IdempotencyKeyHeader,
    service: Annotated[LedgerMovementService, Depends(get_movement_service)],
) -> JSONResponse:
    result = service.deposit_idempotent(
        account_id=payload.account_id,
        amount_minor=payload.amount_minor,
        description=payload.description,
        idempotency=IdempotencyContext(
            key=idempotency_key,
            request_hash=hash_request(
                "deposit", payload.model_dump(mode="json", exclude_none=True)
            ),
            response_factory=_movement_response_body,
        ),
    )
    return _stored_response(result)


@router.post("/withdrawals", response_model=MovementResponse, status_code=status.HTTP_201_CREATED)
def create_withdrawal(
    payload: MovementCreateRequest,
    idempotency_key: IdempotencyKeyHeader,
    service: Annotated[LedgerMovementService, Depends(get_movement_service)],
) -> JSONResponse:
    result = service.withdraw_idempotent(
        account_id=payload.account_id,
        amount_minor=payload.amount_minor,
        description=payload.description,
        idempotency=IdempotencyContext(
            key=idempotency_key,
            request_hash=hash_request(
                "withdrawal", payload.model_dump(mode="json", exclude_none=True)
            ),
            response_factory=_movement_response_body,
        ),
    )
    return _stored_response(result)


@router.get("/transactions/{transaction_id}", response_model=TransactionResponse)
def get_transaction(
    transaction_id: UUID,
    service: Annotated[LedgerReadService, Depends(get_read_service)],
) -> TransactionResponse:
    return _transaction_response(service.get_transaction(transaction_id))


@router.post(
    "/transactions/{transaction_id}/reverse",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
)
def reverse_transaction(
    transaction_id: UUID,
    idempotency_key: IdempotencyKeyHeader,
    service: Annotated[ReversalService, Depends(get_reversal_service)],
    payload: ReversalCreateRequest | None = None,
) -> JSONResponse:
    """Create one full reversal, replaying its saved response for duplicate keys."""
    description = None if payload is None else payload.description
    response = service.reverse_idempotent(
        transaction_id=transaction_id,
        description=description,
        idempotency=IdempotencyContext(
            key=idempotency_key,
            request_hash=hash_request(
                "reverse",
                {
                    "transaction_id": str(transaction_id),
                    "description": description,
                },
            ),
            response_factory=_transaction_response_body,
        ),
    )
    return _stored_response(response)


@router.get("/accounts/{account_id}/entries", response_model=AccountEntryPageResponse)
def list_account_entries(
    account_id: UUID,
    service: Annotated[LedgerReadService, Depends(get_read_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    transaction_type: TransactionType | None = None,
) -> AccountEntryPageResponse:
    if from_date is not None and (from_date.tzinfo is None or from_date.utcoffset() is None):
        raise HTTPException(status_code=422, detail="from_date must include a timezone.")
    if to_date is not None and (to_date.tzinfo is None or to_date.utcoffset() is None):
        raise HTTPException(status_code=422, detail="to_date must include a timezone.")
    if from_date is not None and to_date is not None and from_date >= to_date:
        raise HTTPException(status_code=422, detail="from_date must be earlier than to_date.")
    page: EntryPage = service.list_account_entries(
        account_id,
        limit=limit,
        cursor=cursor,
        from_date=from_date,
        to_date=to_date,
        transaction_type=transaction_type,
    )
    return AccountEntryPageResponse(
        entries=tuple(
            AccountEntryResponse(**_entry_response(entry).model_dump(), type=entry_type)
            for entry, entry_type in page.items
        ),
        next_cursor=page.next_cursor,
    )
