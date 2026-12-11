"""API-key authentication, per-client throttling, and request size limits."""

import hashlib
import math
import re
import secrets
import threading
import time
from collections import deque

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import make_error_response
from app.config import Settings

_CLIENT_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_API_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def parse_api_keys(value: str, *, minimum: int, maximum: int) -> dict[str, bytes]:
    """Validate `client-id=key;...` configuration and retain only key digests."""
    if not value.strip():
        return {}
    parsed: dict[str, bytes] = {}
    fingerprints: set[bytes] = set()
    for item in value.split(";"):
        if item.count("=") != 1:
            raise ValueError("API_KEYS entries must use client-id=key format.")
        client_id, key = item.split("=", 1)
        fingerprint = hashlib.sha256(key.encode()).digest()
        if (
            not _CLIENT_ID.fullmatch(client_id)
            or not minimum <= len(key) <= maximum
            or not _API_KEY.fullmatch(key)
            or key.lower().startswith("replace_with_")
            or client_id in parsed
            or fingerprint in fingerprints
        ):
            raise ValueError("API_KEYS contains an invalid or duplicate entry.")
        parsed[client_id] = fingerprint
        fingerprints.add(fingerprint)
    return parsed


class _SlidingWindowLimiter:
    """A process-local sliding window keyed only by configured client ID."""

    def __init__(self, limit: int, window_seconds: int) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def consume(self, client_id: str) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            events = self._events.setdefault(client_id, deque())
            while events and now - events[0] >= self.window_seconds:
                events.popleft()
            if len(events) >= self.limit:
                return False, max(1, math.ceil(self.window_seconds - (now - events[0])))
            events.append(now)
            return True, 0


class SecurityMiddleware:
    """Authenticate protected routes before reading bodies or invoking handlers."""

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self.app = app
        self.settings = settings
        try:
            self._key_digests = parse_api_keys(
                settings.api_keys,
                minimum=settings.api_key_min_length,
                maximum=settings.api_key_max_length,
            )
            self._configuration_invalid = False
        except ValueError:
            self._key_digests = {}
            self._configuration_invalid = True
        self.limiter = _SlidingWindowLimiter(
            settings.rate_limit_requests, settings.rate_limit_window_seconds
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in {"/health", "/ready"}:
            await self.app(scope, receive, send)
            return

        if self._configuration_invalid:
            await make_error_response(
                503,
                "api_key_configuration_error",
                "API authentication is not configured correctly.",
            )(scope, receive, send)
            return
        if not self._key_digests:
            await make_error_response(
                503,
                "api_key_configuration_error",
                "API authentication is not configured.",
            )(scope, receive, send)
            return

        header_values = [value for name, value in scope.get("headers", []) if name == b"x-api-key"]
        client_id = self._authenticate(header_values, self._key_digests)
        if client_id is None:
            await make_error_response(
                401,
                "invalid_api_key",
                "A valid X-API-Key header is required.",
                headers={"WWW-Authenticate": "ApiKey"},
            )(scope, receive, send)
            return

        allowed, retry_after = self.limiter.consume(client_id)
        if not allowed:
            await make_error_response(
                429,
                "rate_limit_exceeded",
                "The request rate limit has been exceeded.",
                headers={"Retry-After": str(retry_after)},
            )(scope, receive, send)
            return

        content_length = next(
            (value for name, value in scope.get("headers", []) if name == b"content-length"),
            None,
        )
        if content_length is not None:
            try:
                if int(content_length) > self.settings.max_request_body_bytes:
                    await self._too_large(scope, receive, send)
                    return
            except ValueError:
                response = make_error_response(
                    400, "invalid_content_length", "Content-Length is invalid."
                )
                await response(scope, receive, send)
                return

        chunks: list[bytes] = []
        size = 0
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.settings.max_request_body_bytes:
                await self._too_large(scope, receive, send)
                return
            chunks.append(chunk)
            more_body = message.get("more_body", False)

        body = b"".join(chunks)
        delivered = False

        async def replay_body() -> Message:
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        scope.setdefault("state", {})["client_id"] = client_id
        # Existing keys were service-wide before API clients existed. Preserve that
        # namespace only for an explicitly configured client named `legacy`.
        scope["state"]["idempotency_client_id"] = (
            "service-wide" if client_id == "legacy" else client_id
        )
        await self.app(scope, replay_body, send)

    @staticmethod
    def _authenticate(values: list[bytes], configured: dict[str, bytes]) -> str | None:
        if len(values) != 1:
            return None
        try:
            supplied = values[0].decode("ascii")
        except UnicodeDecodeError:
            return None
        if not 32 <= len(supplied) <= 128 or not _API_KEY.fullmatch(supplied):
            supplied = ""
        digest = hashlib.sha256(supplied.encode()).digest()
        matched: str | None = None
        for client_id, expected in configured.items():
            equal = secrets.compare_digest(digest, expected)
            if equal:
                matched = client_id
        return matched

    async def _too_large(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = make_error_response(
            413,
            "request_body_too_large",
            "The request body exceeds the configured size limit.",
        )
        await response(scope, receive, send)
