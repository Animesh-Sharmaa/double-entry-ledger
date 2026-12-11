"""Application policy for deterministic requests and replayable HTTP responses."""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Generic, TypeVar

import psycopg

from app.db.repositories import IdempotencyKeyRepository

IDEMPOTENCY_CLIENT_SCOPE = "service-wide"
IDEMPOTENCY_RETENTION_SECONDS = 24 * 60 * 60

T = TypeVar("T")


class IdempotencyConflictError(RuntimeError):
    """Raised when a live key is reused for a different validated request."""


class IncompleteIdempotencyRecordError(RuntimeError):
    """Raised when a committed key has no complete response to replay."""


@dataclass(frozen=True, slots=True)
class StoredHttpResponse:
    """HTTP status and JSON body saved for a successful operation."""

    status_code: int
    body: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class IdempotencyContext(Generic[T]):
    """A request key/hash and API-layer response serializer for one use case."""

    key: str
    request_hash: str
    response_factory: Callable[[T], Mapping[str, object]]
    response_status: int = 201
    client_id: str = IDEMPOTENCY_CLIENT_SCOPE


def hash_request(operation: str, payload: Mapping[str, object]) -> str:
    """Hash a canonical JSON representation of the validated operation and business fields."""
    canonical = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def claim_idempotency_response(
    connection: psycopg.Connection, context: IdempotencyContext[T]
) -> StoredHttpResponse | None:
    """Claim a new or expired key, or return the response stored by a prior request."""
    claim = IdempotencyKeyRepository.claim(
        connection,
        client_id=context.client_id,
        key=context.key,
        request_hash=context.request_hash,
        retention_seconds=IDEMPOTENCY_RETENTION_SECONDS,
    )
    if claim.is_new:
        return None
    record = claim.record
    if record.request_hash != context.request_hash:
        raise IdempotencyConflictError(
            "This Idempotency-Key was already used with a different request."
        )
    if record.response_status is None or record.response_body is None:
        raise IncompleteIdempotencyRecordError("The stored Idempotency-Key response is incomplete.")
    return StoredHttpResponse(status_code=record.response_status, body=record.response_body)


def store_idempotency_response(
    connection: psycopg.Connection,
    context: IdempotencyContext[T],
    response: Mapping[str, object],
) -> StoredHttpResponse:
    """Persist the successful HTTP result before the financial transaction commits."""
    record = IdempotencyKeyRepository.save_response(
        connection,
        client_id=context.client_id,
        key=context.key,
        response_status=context.response_status,
        response_body=response,
    )
    if record is None:
        raise IncompleteIdempotencyRecordError("The Idempotency-Key claim disappeared.")
    if record.response_status is None or record.response_body is None:
        raise IncompleteIdempotencyRecordError("The stored Idempotency-Key response is incomplete.")
    return StoredHttpResponse(status_code=record.response_status, body=record.response_body)
