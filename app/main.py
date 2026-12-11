"""FastAPI application entry point, error mapping, and graceful lifecycle management."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.accounts import router as accounts_router
from app.api.admin import router as admin_router
from app.api.errors import (
    handle_application_exception,
    handle_http_exception,
    handle_validation_error,
)
from app.api.health import router as health_router
from app.api.ledger import router as ledger_router
from app.api.lifecycle import RequestDrainMiddleware, RequestLifecycle
from app.api.metrics import router as metrics_router
from app.api.security import SecurityMiddleware
from app.api.transfers import router as transfers_router
from app.config import Settings, get_settings
from app.db.pool import close_pool, create_pool
from app.observability.logging import configure_json_logging
from app.observability.middleware import ObservabilityMiddleware

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the API and its bounded request-draining lifecycle."""
    resolved_settings = settings or get_settings()
    configure_json_logging(resolved_settings.log_level)
    lifecycle = RequestLifecycle()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        pool = None
        lifecycle.begin_startup()
        application.state.request_lifecycle = lifecycle
        try:
            pool = create_pool(resolved_settings)
            application.state.db_pool = pool
            pool.open(wait=False)
            yield
        finally:
            lifecycle.begin_shutdown()
            shutdown_started = asyncio.get_running_loop().time()
            drained = await lifecycle.wait_for_idle(resolved_settings.app_shutdown_timeout_seconds)
            if not drained:
                logger.warning(
                    "Request drain reached its shutdown deadline with active requests remaining."
                )

            if pool is not None:
                elapsed = asyncio.get_running_loop().time() - shutdown_started
                remaining = max(0.0, resolved_settings.app_shutdown_timeout_seconds - elapsed)
                try:
                    await asyncio.to_thread(close_pool, pool, timeout=remaining)
                except Exception as exc:
                    logger.warning(
                        "Database pool shutdown failed (error_type=%s).", type(exc).__name__
                    )
                finally:
                    if hasattr(application.state, "db_pool"):
                        del application.state.db_pool
            if hasattr(application.state, "request_lifecycle"):
                del application.state.request_lifecycle

    application = FastAPI(
        title=resolved_settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.request_lifecycle = lifecycle
    application.add_middleware(SecurityMiddleware, settings=resolved_settings)
    application.add_middleware(RequestDrainMiddleware, lifecycle=lifecycle)
    application.add_middleware(ObservabilityMiddleware)
    application.add_exception_handler(RequestValidationError, handle_validation_error)
    application.add_exception_handler(StarletteHTTPException, handle_http_exception)
    application.add_exception_handler(Exception, handle_application_exception)

    application.include_router(accounts_router)
    application.include_router(transfers_router)
    application.include_router(ledger_router)
    application.include_router(admin_router)
    application.include_router(health_router)
    application.include_router(metrics_router)

    return application


app = create_app()
