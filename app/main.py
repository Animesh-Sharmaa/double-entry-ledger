"""FastAPI application entry point and lifespan management."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.accounts import router as accounts_router
from app.api.admin import router as admin_router
from app.api.health import router as health_router
from app.api.ledger import router as ledger_router
from app.api.transfers import router as transfers_router
from app.config import Settings, get_settings
from app.db.pool import close_pool, create_pool
from app.db.transaction import DatabaseConcurrencyError, DatabaseUnavailableError
from app.domain.exceptions import DomainError
from app.services.accounts import (
    AccountConflictError,
    AccountConsistencyError,
    AccountDataError,
    AccountNotFoundError,
)
from app.services.idempotency import IdempotencyConflictError, IncompleteIdempotencyRecordError
from app.services.ledger import (
    InvalidEntryCursorError,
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


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        pool = create_pool(resolved_settings)
        application.state.db_pool = pool
        try:
            pool.open(wait=False)
            yield
        finally:
            try:
                close_pool(pool)
            finally:
                del application.state.db_pool

    application = FastAPI(
        title=resolved_settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    application.include_router(accounts_router)
    application.include_router(transfers_router)
    application.include_router(ledger_router)
    application.include_router(admin_router)
    application.include_router(health_router)

    @application.exception_handler(AccountNotFoundError)
    async def account_not_found_handler(
        _request: Request, exc: AccountNotFoundError
    ) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @application.exception_handler(AccountConflictError)
    async def account_conflict_handler(
        _request: Request, exc: AccountConflictError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @application.exception_handler(AccountDataError)
    async def account_data_error_handler(_request: Request, exc: AccountDataError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @application.exception_handler(DomainError)
    async def domain_error_handler(_request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @application.exception_handler(DatabaseUnavailableError)
    async def database_unavailable_handler(
        _request: Request, _exc: DatabaseUnavailableError
    ) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "Database is unavailable."})

    @application.exception_handler(DatabaseConcurrencyError)
    async def database_concurrency_handler(
        _request: Request, _exc: DatabaseConcurrencyError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "The database is busy; the operation was rolled back."},
            headers={"Retry-After": "1"},
        )

    @application.exception_handler(AccountConsistencyError)
    async def account_consistency_handler(
        _request: Request, _exc: AccountConsistencyError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={"detail": "Account storage is in an inconsistent state."},
        )

    @application.exception_handler(TransferConflictError)
    async def transfer_conflict_handler(
        _request: Request, exc: TransferConflictError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @application.exception_handler(TransferIntegrityError)
    async def transfer_integrity_handler(
        _request: Request, _exc: TransferIntegrityError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={"detail": "Transfer could not satisfy ledger integrity constraints."},
        )

    @application.exception_handler(IdempotencyConflictError)
    async def idempotency_conflict_handler(
        _request: Request, exc: IdempotencyConflictError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @application.exception_handler(IncompleteIdempotencyRecordError)
    async def idempotency_record_error_handler(
        _request: Request, _exc: IncompleteIdempotencyRecordError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={"detail": "The stored idempotency response is unavailable."},
        )

    @application.exception_handler(TransactionNotFoundError)
    async def transaction_not_found_handler(
        _request: Request, exc: TransactionNotFoundError
    ) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @application.exception_handler(UnsupportedSystemCurrencyError)
    async def unsupported_system_currency_handler(
        _request: Request, exc: UnsupportedSystemCurrencyError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @application.exception_handler(InvalidEntryCursorError)
    async def invalid_entry_cursor_handler(
        _request: Request, exc: InvalidEntryCursorError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @application.exception_handler(LedgerIntegrityError)
    async def ledger_integrity_handler(
        _request: Request, _exc: LedgerIntegrityError
    ) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Ledger integrity check failed."})

    @application.exception_handler(ReversalNotFoundError)
    async def reversal_not_found_handler(
        _request: Request, exc: ReversalNotFoundError
    ) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @application.exception_handler(TransactionAlreadyReversedError)
    async def transaction_already_reversed_handler(
        _request: Request, exc: TransactionAlreadyReversedError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @application.exception_handler(ReversalIntegrityError)
    async def reversal_integrity_handler(
        _request: Request, _exc: ReversalIntegrityError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={"detail": "The reversal could not satisfy ledger integrity constraints."},
        )

    return application


app = create_app()
