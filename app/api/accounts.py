"""HTTP endpoints and schemas for ledger accounts."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.config import get_settings
from app.db.repositories import AccountBalance
from app.db.transaction import DatabaseUnavailableError
from app.domain.entities import Account, AccountStatus
from app.domain.exceptions import ValidationError as DomainValidationError
from app.domain.money import validate_currency
from app.services.accounts import AccountService

router = APIRouter(prefix="/accounts", tags=["accounts"])

_settings = get_settings()
AccountName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=_settings.max_account_name_length
    ),
]


class AccountCreateRequest(BaseModel):
    """Validated public fields used to create a customer account."""

    name: AccountName
    currency: str
    overdraft_limit_minor: int = Field(
        default=0, strict=True, ge=0, le=_settings.max_transaction_amount_minor
    )

    @field_validator("currency")
    @classmethod
    def currency_must_be_supported_format(cls, value: str) -> str:
        """Apply the same three-letter currency rule as the domain model."""
        try:
            return validate_currency(value)
        except DomainValidationError as exc:
            raise ValueError(str(exc)) from exc


class AccountResponse(BaseModel):
    """Public account details."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    currency: str
    overdraft_limit_minor: int
    status: AccountStatus
    is_system: bool
    created_at: datetime


class AccountBalanceResponse(BaseModel):
    """Current stored account balance in integer minor units."""

    account_id: UUID
    currency: str
    balance_minor: int


def get_account_service(request: Request) -> AccountService:
    """Resolve the application pool and account use cases for the current request."""
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        raise DatabaseUnavailableError("The database connection pool is not available.")
    return AccountService(pool=pool)


def _account_response(account: Account) -> AccountResponse:
    return AccountResponse.model_validate(account)


def _balance_response(account: Account, balance: AccountBalance) -> AccountBalanceResponse:
    return AccountBalanceResponse(
        account_id=account.id,
        currency=account.currency,
        balance_minor=balance.balance_minor,
    )


@router.post("", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
def create_account(
    payload: AccountCreateRequest,
    service: Annotated[AccountService, Depends(get_account_service)],
) -> AccountResponse:
    """Create an account with its initial zero balance."""
    account = service.create_account(
        name=payload.name,
        currency=payload.currency,
        overdraft_limit_minor=payload.overdraft_limit_minor,
    )
    return _account_response(account)


@router.get("/{account_id}", response_model=AccountResponse)
def get_account(
    account_id: UUID,
    service: Annotated[AccountService, Depends(get_account_service)],
) -> AccountResponse:
    """Retrieve account details by UUID."""
    return _account_response(service.get_account(account_id))


@router.get("/{account_id}/balance", response_model=AccountBalanceResponse)
def get_account_balance(
    account_id: UUID,
    service: Annotated[AccountService, Depends(get_account_service)],
) -> AccountBalanceResponse:
    """Return the stored balance snapshot for an account."""
    account, balance = service.get_balance(account_id)
    return _balance_response(account, balance)
