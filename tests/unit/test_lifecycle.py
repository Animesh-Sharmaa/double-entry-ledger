"""Tests for bounded in-flight request draining and graceful pool cleanup."""

import asyncio
import json

import pytest
from app.api.lifecycle import RequestDrainMiddleware, RequestLifecycle
from app.config import Settings
from app.main import create_app
from starlette.types import Message, Receive, Scope, Send


def test_request_lifecycle_rejects_new_work_and_drains_in_flight_requests() -> None:
    async def scenario() -> None:
        lifecycle = RequestLifecycle()
        assert lifecycle.try_start_request()
        lifecycle.begin_shutdown()
        assert not lifecycle.try_start_request()

        async def finish_request() -> None:
            await asyncio.sleep(0.01)
            lifecycle.finish_request()

        finisher = asyncio.create_task(finish_request())
        assert await lifecycle.wait_for_idle(0.5)
        await finisher

    asyncio.run(scenario())


def test_request_lifecycle_can_start_again_after_shutdown() -> None:
    lifecycle = RequestLifecycle()
    lifecycle.begin_shutdown()

    lifecycle.begin_startup()

    assert not lifecycle.is_draining
    assert lifecycle.try_start_request()
    lifecycle.finish_request()


def test_request_drain_wait_is_bounded() -> None:
    async def scenario() -> None:
        lifecycle = RequestLifecycle()
        assert lifecycle.try_start_request()
        lifecycle.begin_shutdown()

        assert not await lifecycle.wait_for_idle(0.01)
        lifecycle.finish_request()
        assert await lifecycle.wait_for_idle(0.01)

    asyncio.run(scenario())


def test_drain_middleware_rejects_requests_with_standard_error_envelope() -> None:
    async def scenario() -> None:
        async def app(_scope: Scope, _receive: Receive, _send: Send) -> None:
            pytest.fail("A draining lifecycle must not call the downstream app")

        lifecycle = RequestLifecycle()
        lifecycle.begin_shutdown()
        middleware = RequestDrainMiddleware(app, lifecycle=lifecycle)
        messages: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            messages.append(message)

        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/accounts",
            "raw_path": b"/accounts",
            "query_string": b"",
            "headers": [],
            "client": ("test", 1),
            "server": ("test", 80),
        }
        await middleware(scope, receive, send)

        assert messages[0]["status"] == 503
        body_value = messages[1]["body"]
        assert isinstance(body_value, bytes)
        body = json.loads(body_value)
        assert body["error"]["code"] == "service_shutting_down"

    asyncio.run(scenario())


def test_lifespan_waits_for_active_requests_before_closing_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePool:
        def open(self, *, wait: bool) -> None:
            assert wait is False

    pool = FakePool()
    closed: list[float] = []
    monkeypatch.setattr("app.main.create_pool", lambda _settings: pool)
    monkeypatch.setattr(
        "app.main.close_pool",
        lambda actual, *, timeout: closed.append(timeout) if actual is pool else None,
    )

    async def scenario() -> None:
        application = create_app(Settings(app_shutdown_timeout_seconds=0.5))
        context = application.router.lifespan_context(application)
        await context.__aenter__()
        lifecycle = application.state.request_lifecycle
        assert lifecycle.try_start_request()

        shutdown = asyncio.create_task(context.__aexit__(None, None, None))
        await asyncio.sleep(0.01)
        assert lifecycle.is_draining
        assert closed == []
        assert not lifecycle.try_start_request()

        lifecycle.finish_request()
        await shutdown
        assert closed and closed[0] > 0
        assert not hasattr(application.state, "db_pool")
        assert not hasattr(application.state, "request_lifecycle")

    asyncio.run(scenario())


def test_lifespan_closes_pool_when_startup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenPool:
        def open(self, *, wait: bool) -> None:
            del wait
            raise RuntimeError("startup failure")

    pool = BrokenPool()
    closed: list[object] = []
    monkeypatch.setattr("app.main.create_pool", lambda _settings: pool)
    monkeypatch.setattr("app.main.close_pool", lambda actual, *, timeout: closed.append(actual))

    async def scenario() -> None:
        application = create_app(Settings(app_shutdown_timeout_seconds=0.01))
        context = application.router.lifespan_context(application)
        with pytest.raises(RuntimeError, match="startup failure"):
            await context.__aenter__()
        assert closed == [pool]
        assert not hasattr(application.state, "db_pool")

    asyncio.run(scenario())
