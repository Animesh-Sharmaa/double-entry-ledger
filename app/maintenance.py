"""Scheduled database maintenance entry points."""

import psycopg
from psycopg_pool import ConnectionPool

from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.db.repositories import IdempotencyKeyRepository
from app.db.transaction import transaction_scope
from app.services.idempotency import IDEMPOTENCY_RETENTION_SECONDS

IDEMPOTENCY_CLEANUP_BATCH_SIZE = 500


def cleanup_expired_idempotency_keys(
    pool: ConnectionPool[psycopg.Connection], *, batch_size: int = IDEMPOTENCY_CLEANUP_BATCH_SIZE
) -> int:
    """Delete expired response keys in bounded, independently committed batches."""
    deleted_total = 0
    while True:
        with transaction_scope(pool) as connection:
            deleted = IdempotencyKeyRepository.delete_expired(
                connection,
                retention_seconds=IDEMPOTENCY_RETENTION_SECONDS,
                batch_size=batch_size,
            )
        deleted_total += deleted
        if deleted < batch_size:
            return deleted_total


def main() -> None:
    """Run one cleanup pass using the configured database connection."""
    pool = create_pool(Settings())
    try:
        pool.open(wait=True, timeout=5.0)
        deleted = cleanup_expired_idempotency_keys(pool)
        print(f"Deleted {deleted} expired idempotency key records.")
    finally:
        close_pool(pool)


if __name__ == "__main__":
    main()
