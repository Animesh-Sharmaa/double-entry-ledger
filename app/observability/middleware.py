"""Request ID propagation, HTTP metrics, and safe completion logs."""

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability.context import request_id_context, transaction_id_context
from app.observability.metrics import metrics

logger = logging.getLogger("app.http")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class ObservabilityMiddleware:
    """Generate safe request IDs, attach them to responses, logs, and metrics."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        supplied = [
            v.decode("ascii", "ignore") for k, v in scope.get("headers", []) if k == b"x-request-id"
        ]
        request_id = (
            supplied[0]
            if len(supplied) == 1 and _REQUEST_ID.fullmatch(supplied[0])
            else str(uuid.uuid4())
        )
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        token = request_id_context.set(request_id)
        start = time.perf_counter()
        status_code = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            status_code = 500
            raise
        finally:
            duration = time.perf_counter() - start
            route_obj = scope.get("route")
            route = getattr(route_obj, "path", "unmatched")
            method = scope.get("method", "GET")
            metrics.record_http(method, route, status_code, duration)
            transaction_id = state.get("transaction_id")
            logger.info(
                "HTTP request completed",
                extra={
                    "event_name": "http_request_completed",
                    "request_id": request_id,
                    "transaction_id": str(transaction_id) if transaction_id else None,
                    "request_method": method,
                    "route": route,
                    "status_code": status_code,
                    "duration_seconds": duration,
                },
            )
            transaction_id_context.set(None)
            request_id_context.reset(token)
