"""Unit tests for opaque account-entry keyset cursors."""

from datetime import UTC, datetime

import pytest
from app.services.ledger import (
    InvalidEntryCursorError,
    decode_entry_cursor,
    encode_entry_cursor,
)


def test_entry_cursor_round_trips_timestamp_and_id() -> None:
    created_at = datetime(2026, 12, 10, 10, 30, 15, 123456, tzinfo=UTC)

    cursor = decode_entry_cursor(encode_entry_cursor(created_at, 42))

    assert cursor.created_at == created_at
    assert cursor.entry_id == 42


@pytest.mark.parametrize("cursor", ["!invalid", "", "e30", "eyJpZCI6dHJ1ZX0"])
def test_entry_cursor_rejects_malformed_values(cursor: str) -> None:
    with pytest.raises(InvalidEntryCursorError):
        decode_entry_cursor(cursor)


def test_entry_cursor_rejects_naive_timestamp() -> None:
    with pytest.raises(InvalidEntryCursorError):
        encode_entry_cursor(datetime(2026, 12, 10), 1)
