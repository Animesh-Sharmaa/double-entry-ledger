"""Unit tests for transfer request schema validation."""

import uuid

import pytest
from app.api.transfers import TransferCreateRequest
from app.domain.money import BIGINT_MAX
from pydantic import ValidationError


def test_transfer_schema_accepts_valid_request_and_optional_description() -> None:
    source_id = uuid.uuid4()
    destination_id = uuid.uuid4()

    request = TransferCreateRequest.model_validate(
        {
            "source_account_id": str(source_id),
            "destination_account_id": str(destination_id),
            "amount_minor": 125,
            "description": "  invoice 42  ",
        }
    )

    assert request.source_account_id == source_id
    assert request.destination_account_id == destination_id
    assert request.amount_minor == 125
    assert request.description == "invoice 42"


@pytest.mark.parametrize("amount_minor", [0, -1, True, 1.5, BIGINT_MAX + 1])
def test_transfer_schema_rejects_invalid_amount(amount_minor: object) -> None:
    with pytest.raises(ValidationError):
        TransferCreateRequest.model_validate(
            {
                "source_account_id": str(uuid.uuid4()),
                "destination_account_id": str(uuid.uuid4()),
                "amount_minor": amount_minor,
            }
        )
