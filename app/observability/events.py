"""Structured financial-operation events without request or account payloads."""

import logging
import uuid

from app.observability.context import request_id_context

logger = logging.getLogger("app.services.financial_operations")


def log_financial_operation(operation: str, transaction_id: uuid.UUID) -> None:
    """Log operation identity and correlation IDs after a committed result."""
    logger.info(
        "Financial operation committed",
        extra={
            "event_name": "financial_operation_committed",
            "operation": operation,
            "transaction_id": str(transaction_id),
            "request_id": request_id_context.get(),
        },
    )
