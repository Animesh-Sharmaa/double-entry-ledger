"""Safe JSON logging configuration for the API process."""

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from app.observability.context import request_id_context, transaction_id_context

_SAFE_FIELDS = {
    "event_name",
    "request_id",
    "transaction_id",
    "operation",
    "status_code",
    "request_method",
    "route",
    "duration_seconds",
    "error_code",
    "exception_type",
    "sqlstate",
    "lock_type",
    "pool_size",
    "pool_available",
    "requests_waiting",
}
_SECRET_PATTERNS = (
    re.compile(r"(?i)(postgres(?:ql)?://[^:/\s]+:)[^@/\s]+@"),
    re.compile(r"""(?i)(["']?(?:password|api[_-]?key)["']?\s*[:=]\s*["']?)[^"'\s,;}]+"""),
    re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s,;]+"),
)


def redact(value: str) -> str:
    """Redact common secret forms before writing a message to a log sink."""
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(
            r"\1[REDACTED]" if "@" not in pattern.pattern else r"\1[REDACTED]@", value
        )
    return value


class JsonLogFormatter(logging.Formatter):
    """Serialize a deliberately small, non-sensitive set of log fields."""

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "event_name", None)
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "event": str(event or record.name),
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        request_id = getattr(record, "request_id", None) or request_id_context.get()
        transaction_id = getattr(record, "transaction_id", None) or transaction_id_context.get()
        if request_id:
            payload["request_id"] = str(request_id)
        if transaction_id:
            payload["transaction_id"] = str(transaction_id)
        for key in _SAFE_FIELDS - {"event_name", "request_id", "transaction_id"}:
            value = getattr(record, key, None)
            if value is not None and isinstance(value, str | int | float | bool):
                payload[key] = value if not isinstance(value, str) else redact(value)
        if record.exc_info:
            payload["exception_type"] = (
                record.exc_info[0].__name__ if record.exc_info[0] else "Exception"
            )
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


def configure_json_logging(level: str = "INFO") -> None:
    """Apply JSON formatting to current Python logging handlers."""
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    formatter = JsonLogFormatter()
    for handler in root.handlers:
        handler.setFormatter(formatter)
