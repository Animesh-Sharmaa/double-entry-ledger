"""Unit tests for canonical request hashes and idempotency key validation."""

import uuid

from app.api.transfers import TransferCreateRequest
from app.services.idempotency import hash_request


def test_validated_requests_hash_equally_across_key_order_and_omitted_null_fields() -> None:
    source_id = uuid.uuid4()
    destination_id = uuid.uuid4()
    first = TransferCreateRequest(
        source_account_id=source_id,
        destination_account_id=destination_id,
        amount_minor=125,
    )
    second = TransferCreateRequest.model_validate(
        {
            "amount_minor": 125,
            "description": None,
            "destination_account_id": str(destination_id),
            "source_account_id": str(source_id),
        }
    )

    first_hash = hash_request("transfer", first.model_dump(mode="json", exclude_none=True))
    second_hash = hash_request("transfer", second.model_dump(mode="json", exclude_none=True))

    assert first_hash == second_hash


def test_hash_changes_for_different_operation_or_financial_payload() -> None:
    payload = {"account_id": str(uuid.uuid4()), "amount_minor": 25}

    baseline = hash_request("deposit", payload)
    assert baseline != hash_request("withdrawal", payload)
    assert baseline != hash_request("deposit", {**payload, "amount_minor": 26})
