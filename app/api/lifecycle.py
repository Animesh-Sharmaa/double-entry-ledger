"""Request draining used during graceful application shutdown."""

import asyncio

from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.errors import make_error_response


class RequestLifecycle:
    """Track active HTTP requests and refuse new work after shutdown begins."""

    def __init__(self) -> None:
        self._draining = False
        self._active_requests = 0
        self._idle = asyncio.Event()
        self._idle.set()

    def begin_startup(self) -> None:
        """Reset per-run state when an ASGI app instance is restarted."""
        self._draining = False
        self._active_requests = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def is_draining(self) -> bool:
        return self._draining

    def try_start_request(self) -> bool:
        """Atomically accept a request unless shutdown has started."""
        if self._draining:
            return False
        self._active_requests += 1
        self._idle.clear()
        return True

    def finish_request(self) -> None:
        """Mark an accepted request complete and wake a waiting shutdown."""
        self._active_requests -= 1
        if self._active_requests <= 0:
            self._active_requests = 0
            self._idle.set()

    def begin_shutdown(self) -> None:
        self._draining = True

    async def wait_for_idle(self, timeout: float) -> bool:
        """Wait no longer than timeout for accepted requests to finish."""
        try:
            await asyncio.wait_for(self._idle.wait(), timeout=max(0.0, timeout))
        except TimeoutError:
            return False
        return True


class RequestDrainMiddleware:
    """Reject new HTTP work during shutdown while tracking in-flight responses."""

    def __init__(self, app: ASGIApp, *, lifecycle: RequestLifecycle) -> None:
        self.app = app
        self.lifecycle = lifecycle

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if not self.lifecycle.try_start_request():
            response = make_error_response(
                503,
                "service_shutting_down",
                "The service is shutting down; retry the request later.",
                headers={"Retry-After": "1"},
            )
            await response(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        finally:
            self.lifecycle.finish_request()
