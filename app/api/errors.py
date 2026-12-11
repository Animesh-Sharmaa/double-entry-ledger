"""Centralized, safe HTTP error mapping for application and framework failures."""

import logging
import traceback
from dataclasses import dataclass
from typing import Any

import psycopg
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolClosed, PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db.transaction import (
    DatabaseConcurrencyError,
    DatabaseDeadlockError,
    DatabaseLockTimeoutError,
    DatabaseStatementTimeoutError,
    DatabaseUnavailableError,
)
from app.domain.exceptions import (
    CurrencyMismatchError,
    DomainError,
    InsufficientFundsError,
    InvalidAccountStateError,
    InvalidAmountError,
    InvalidDomainOperationError,
    InvalidTransactionError,
)
from app.domain.exceptions import (
    ValidationError as DomainValidationError,
)
from app.services.accounts import (
    AccountConflictError,
    AccountConsistencyError,
    AccountDataError,
    AccountNotFoundError,
)
from app.services.idempotency import IdempotencyConflictError, IncompleteIdempotencyRecordError
from app.services.ledger import (
    InvalidEntryCursorError,
    InvalidEntryFilterError,
    LedgerIntegrityError,
    TransactionNotFoundError,
    UnsupportedSystemCurrencyError,
)
from app.services.reversals import (
    ReversalIntegrityError,
    ReversalNotFoundError,
    TransactionAlreadyReversedError,
)
from app.services.transfers import TransferConflictError, TransferIntegrityError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """Stable public status, code, and safe message for an expected failure."""

    status_code: int
    code: str
    message: str


_ERROR_SPECS: tuple[tuple[type[Exception], ErrorSpec], ...] = (
    (AccountNotFoundError, ErrorSpec(404, "account_not_found", "Account was not found.")),
    (
        TransactionNotFoundError,
        ErrorSpec(404, "transaction_not_found", "Transaction was not found."),
    ),
    (
        ReversalNotFoundError,
        ErrorSpec(404, "transaction_not_found", "Transaction was not found."),
    ),
    (
        AccountConflictError,
        ErrorSpec(409, "account_conflict", "Account conflicts with existing data."),
    ),
    (
        TransferConflictError,
        ErrorSpec(409, "transfer_conflict", "Transfer conflicts with existing data."),
    ),
    (
        IdempotencyConflictError,
        ErrorSpec(
            409,
            "idempotency_conflict",
            "Idempotency key was used for a different request.",
        ),
    ),
    (
        TransactionAlreadyReversedError,
        ErrorSpec(409, "transaction_already_reversed", "Transaction has already been reversed."),
    ),
    (AccountDataError, ErrorSpec(422, "invalid_account_data", "Account data is invalid.")),
    (
        UnsupportedSystemCurrencyError,
        ErrorSpec(422, "unsupported_currency", "Currency is not configured for ledger movements."),
    ),
    (
        InvalidEntryCursorError,
        ErrorSpec(422, "invalid_cursor", "Pagination cursor is invalid."),
    ),
    (
        InvalidEntryFilterError,
        ErrorSpec(422, "invalid_entry_filter", "Entry history filters are invalid."),
    ),
    (InvalidAmountError, ErrorSpec(422, "invalid_amount", "Amount is invalid.")),
    (
        InsufficientFundsError,
        ErrorSpec(422, "insufficient_funds", "The account has insufficient available funds."),
    ),
    (
        InvalidAccountStateError,
        ErrorSpec(422, "invalid_account_state", "Account is not eligible for this operation."),
    ),
    (
        CurrencyMismatchError,
        ErrorSpec(422, "currency_mismatch", "Currencies do not match."),
    ),
    (
        InvalidTransactionError,
        ErrorSpec(422, "invalid_transaction", "Transaction does not satisfy ledger rules."),
    ),
    (
        InvalidDomainOperationError,
        ErrorSpec(422, "invalid_operation", "The requested operation is not permitted."),
    ),
    (
        DomainValidationError,
        ErrorSpec(422, "domain_validation_error", "The request violates a domain rule."),
    ),
    (
        AccountConsistencyError,
        ErrorSpec(500, "account_integrity_error", "Account data is inconsistent."),
    ),
    (
        TransferIntegrityError,
        ErrorSpec(
            500,
            "ledger_integrity_error",
            "Transfer could not satisfy ledger integrity rules.",
        ),
    ),
    (
        LedgerIntegrityError,
        ErrorSpec(500, "ledger_integrity_error", "Ledger integrity check failed."),
    ),
    (
        ReversalIntegrityError,
        ErrorSpec(
            500,
            "ledger_integrity_error",
            "Reversal could not satisfy ledger integrity rules.",
        ),
    ),
    (
        IncompleteIdempotencyRecordError,
        ErrorSpec(500, "idempotency_integrity_error", "Stored request result is unavailable."),
    ),
)

_VALIDATION_MESSAGES = {
    "missing": "Field is required.",
    "json_invalid": "Request body is not valid JSON.",
    "uuid_parsing": "Value must be a valid UUID.",
    "uuid_type": "Value must be a valid UUID.",
    "greater_than": "Value is below the allowed minimum.",
    "greater_than_equal": "Value is below the allowed minimum.",
    "less_than": "Value exceeds the allowed maximum.",
    "less_than_equal": "Value exceeds the allowed maximum.",
    "string_pattern_mismatch": "Value has an invalid format.",
    "string_too_short": "Value is shorter than allowed.",
    "string_too_long": "Value is longer than allowed.",
    "int_parsing": "Value must be an integer.",
    "int_type": "Value must be an integer.",
    "enum": "Value is not an allowed option.",
}


def make_error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Create the single public error envelope used by the API."""
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return JSONResponse(
        status_code=status_code,
        content={"error": error},
        headers=headers,
    )


def _validation_details(exc: RequestValidationError) -> list[dict[str, object]]:
    details: list[dict[str, object]] = []
    for issue in exc.errors():
        error_type = str(issue.get("type", "invalid"))
        location: list[str | int] = []
        for part in issue.get("loc", ()):
            if isinstance(part, str | int):
                location.append(part)
        details.append(
            {
                "location": location,
                "code": error_type,
                "message": _VALIDATION_MESSAGES.get(error_type, "Value is invalid."),
            }
        )
    return details


def _log_server_failure(request: Request, exc: Exception, code: str) -> None:
    extra: dict[str, object] = {
        "error_code": code,
        "request_method": request.method,
        "request_path": request.url.path,
        "exception_type": type(exc).__name__,
        "event_name": "request_failed",
        "request_id": getattr(request.state, "request_id", None),
    }
    if isinstance(exc, DatabaseConcurrencyError | psycopg.Error) and exc.sqlstate is not None:
        extra["sqlstate"] = exc.sqlstate
    stack = "".join(traceback.format_list(traceback.extract_tb(exc.__traceback__)))
    logger.error(
        "Request failed with %s (%s)\n%s",
        code,
        type(exc).__name__,
        stack,
        extra=extra,
    )


async def handle_validation_error(_request: Request, exc: Exception) -> JSONResponse:
    """Return validation locations and rule codes without echoing submitted values."""
    issues = _validation_details(exc) if isinstance(exc, RequestValidationError) else []
    return make_error_response(
        422,
        "request_validation_error",
        "Request validation failed.",
        details={"issues": issues},
    )


async def handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    """Normalize framework HTTP exceptions into the public error envelope."""
    if not isinstance(exc, StarletteHTTPException):
        return make_error_response(500, "internal_error", "An internal error occurred.")
    status_code = exc.status_code
    if status_code == 422:
        code, message = "request_validation_error", "Request validation failed."
    elif status_code == 404:
        code, message = "not_found", "The requested resource was not found."
    elif status_code == 405:
        code, message = "method_not_allowed", "The HTTP method is not allowed for this resource."
    elif status_code == 429:
        code, message = "rate_limited", "Too many requests."
    elif 400 <= status_code < 500:
        code, message = "http_error", "The request could not be completed."
    else:
        code, message = "http_error", "The request could not be completed."
    if status_code >= 500:
        _log_server_failure(request, exc, code)
    return make_error_response(
        status_code,
        code,
        message,
        headers=None if exc.headers is None else dict(exc.headers),
    )


def _exception_spec(exc: Exception) -> ErrorSpec:
    if isinstance(
        exc, DatabaseUnavailableError | PoolTimeout | PoolClosed | psycopg.OperationalError
    ):
        return ErrorSpec(503, "database_unavailable", "Database is temporarily unavailable.")
    if isinstance(exc, DatabaseLockTimeoutError):
        return ErrorSpec(
            503, "database_lock_timeout", "Database lock wait timed out; operation was rolled back."
        )
    if isinstance(exc, DatabaseStatementTimeoutError):
        return ErrorSpec(
            503,
            "database_statement_timeout",
            "Database statement timed out; operation was rolled back.",
        )
    if isinstance(exc, DatabaseDeadlockError):
        return ErrorSpec(
            503, "database_deadlock", "Database detected a deadlock; operation was rolled back."
        )
    if isinstance(exc, DatabaseConcurrencyError):
        return ErrorSpec(503, "database_concurrency_error", "Database operation was rolled back.")
    for exception_type, spec in _ERROR_SPECS:
        if isinstance(exc, exception_type):
            return spec
    if isinstance(exc, psycopg.Error):
        return ErrorSpec(500, "database_error", "The database operation could not be completed.")
    if isinstance(exc, DomainError):
        return ErrorSpec(422, "domain_error", "The request violates a domain rule.")
    return ErrorSpec(500, "internal_error", "An internal error occurred.")


async def handle_application_exception(request: Request, exc: Exception) -> JSONResponse:
    """Map known failures centrally and safely contain unexpected exceptions."""
    spec = _exception_spec(exc)
    if spec.status_code >= 500:
        _log_server_failure(request, exc, spec.code)
    headers = {"Retry-After": "1"} if isinstance(exc, DatabaseConcurrencyError) else {}
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        headers["X-Request-ID"] = request_id
    return make_error_response(spec.status_code, spec.code, spec.message, headers=headers or None)
