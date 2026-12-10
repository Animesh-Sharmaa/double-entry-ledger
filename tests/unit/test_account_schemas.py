"""Unit tests for account request schema validation."""

import pytest
from app.api.accounts import AccountCreateRequest
from app.domain.money import BIGINT_MAX
from pydantic import ValidationError


def test_account_request_trims_name_and_defaults_overdraft() -> None:
    request = AccountCreateRequest.model_validate({"name": "  Wallet  ", "currency": "USD"})

    assert request.name == "Wallet"
    assert request.overdraft_limit_minor == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "   ", "currency": "USD"},
        {"name": "Wallet", "currency": "usd"},
        {"name": "Wallet", "currency": "US"},
        {"name": "Wallet", "currency": "USD", "overdraft_limit_minor": -1},
        {"name": "Wallet", "currency": "USD", "overdraft_limit_minor": True},
        {"name": "Wallet", "currency": "USD", "overdraft_limit_minor": BIGINT_MAX + 1},
    ],
)
def test_account_request_rejects_invalid_fields(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AccountCreateRequest.model_validate(payload)
