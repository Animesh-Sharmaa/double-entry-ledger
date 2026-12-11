"""Request-local correlation context shared by API and service logs."""

from contextvars import ContextVar

request_id_context: ContextVar[str | None] = ContextVar("request_id", default=None)
transaction_id_context: ContextVar[str | None] = ContextVar("transaction_id", default=None)
