"""Support atomic idempotency responses and efficient key expiration cleanup.

Revision ID: 0003_idempotency_retention
Revises: 0002_triggers_roles_seed
Create Date: 2026-12-10 00:00:00
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_idempotency_retention"
down_revision: str | None = "0002_triggers_roles_seed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Require completed stored responses and permit bounded expiration cleanup."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM idempotency_keys
                WHERE response_status IS NULL OR response_body IS NULL
            ) THEN
                RAISE EXCEPTION
                    'Cannot enable idempotency response validation while incomplete records exist';
            END IF;
        END
        $$;

        CREATE INDEX idx_idempotency_keys_created_at
            ON idempotency_keys (created_at);

        CREATE OR REPLACE FUNCTION enforce_idempotency_response_complete()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_response_status INTEGER;
            v_response_body JSONB;
        BEGIN
            SELECT response_status, response_body
              INTO v_response_status, v_response_body
              FROM idempotency_keys
             WHERE id = NEW.id;

            IF FOUND AND (v_response_status IS NULL OR v_response_body IS NULL) THEN
                RAISE EXCEPTION
                    'Idempotency key % must store its completed response before commit', NEW.key
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_idempotency_response_complete
            AFTER INSERT OR UPDATE ON idempotency_keys
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            EXECUTE FUNCTION enforce_idempotency_response_complete();

        GRANT DELETE ON idempotency_keys TO ledger_app;
        """
    )


def downgrade() -> None:
    """Remove idempotency response validation and retention support."""
    op.execute(
        """
        REVOKE DELETE ON idempotency_keys FROM ledger_app;
        DROP TRIGGER IF EXISTS trg_idempotency_response_complete ON idempotency_keys;
        DROP FUNCTION IF EXISTS enforce_idempotency_response_complete();
        DROP INDEX IF EXISTS idx_idempotency_keys_created_at;
        """
    )
