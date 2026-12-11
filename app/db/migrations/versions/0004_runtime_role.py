"""Create the restricted PostgreSQL login used by the application runtime.

Revision ID: 0004_runtime_role
Revises: 0003_idempotency_retention
Create Date: 2026-12-11
"""

from collections.abc import Sequence

from alembic import op
from app.config import get_settings
from sqlalchemy.engine import make_url
from sqlalchemy.sql import text

revision: str = "0004_runtime_role"
down_revision: str | None = "0003_idempotency_retention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Provision ledger_runtime with the password in its runtime DSN."""
    runtime_url = get_settings().database_url
    if not runtime_url:
        raise RuntimeError("DATABASE_URL must be configured before applying this migration.")
    parsed_url = make_url(runtime_url)
    password = parsed_url.password
    if (
        parsed_url.username != "ledger_runtime"
        or password is None
        or len(password) < 32
        or password.lower().startswith("replace_with_")
    ):
        raise RuntimeError(
            "DATABASE_URL must use ledger_runtime and a non-placeholder password "
            "of at least 32 characters."
        )

    connection = op.get_bind()
    connection.execute(
        text("SELECT set_config('app.ledger_runtime_password', :password, true)"),
        {"password": password},
    )
    connection.exec_driver_sql(
        """
        DO $role$
        DECLARE runtime_password text := current_setting('app.ledger_runtime_password');
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_runtime') THEN
                EXECUTE format(
                    'ALTER ROLE ledger_runtime LOGIN PASSWORD %%L ' ||
                    'NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION',
                    runtime_password
                );
            ELSE
                EXECUTE format(
                    'CREATE ROLE ledger_runtime LOGIN PASSWORD %%L ' ||
                    'NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION',
                    runtime_password
                );
            END IF;
        END
        $role$;
        """
    )
    op.execute("GRANT ledger_app TO ledger_runtime")
    op.execute("GRANT DELETE ON idempotency_keys TO ledger_app")
    op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")


def downgrade() -> None:
    """Disable runtime login and remove the extra maintenance privilege."""
    op.execute("REVOKE DELETE ON idempotency_keys FROM ledger_app")
    op.execute("REVOKE ledger_app FROM ledger_runtime")
    op.execute("ALTER ROLE ledger_runtime NOLOGIN")
