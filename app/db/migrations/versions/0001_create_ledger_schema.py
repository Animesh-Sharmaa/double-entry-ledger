"""Create core double-entry ledger schema.

Revision ID: 0001_create_ledger_schema
Revises:
Create Date: 2026-12-07 15:35:00
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_create_ledger_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create accounts, account_balances, transactions, entries, and idempotency_keys."""
    op.execute(
        """
        CREATE TABLE accounts (
            id UUID PRIMARY KEY,
            name TEXT NOT NULL,
            currency CHAR(3) NOT NULL,
            overdraft_limit_minor BIGINT NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            is_system BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT chk_accounts_name_non_empty CHECK (length(trim(name)) > 0),
            CONSTRAINT chk_accounts_currency_iso CHECK (currency ~ '^[A-Z]{3}$'),
            CONSTRAINT chk_accounts_overdraft_limit_non_negative CHECK (overdraft_limit_minor >= 0),
            CONSTRAINT chk_accounts_status CHECK (status IN ('active', 'frozen', 'closed')),
            CONSTRAINT uq_accounts_id_overdraft UNIQUE (id, overdraft_limit_minor)
        );

        CREATE UNIQUE INDEX uq_accounts_system_name_currency
            ON accounts (name, currency)
            WHERE is_system = TRUE;

        CREATE INDEX idx_accounts_status
            ON accounts (status);
        """
    )

    op.execute(
        """
        CREATE TABLE account_balances (
            account_id UUID PRIMARY KEY,
            balance_minor BIGINT NOT NULL DEFAULT 0,
            overdraft_limit_minor BIGINT NOT NULL DEFAULT 0,
            version BIGINT NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT fk_account_balances_account
                FOREIGN KEY (account_id, overdraft_limit_minor)
                REFERENCES accounts (id, overdraft_limit_minor)
                ON DELETE RESTRICT,
            CONSTRAINT chk_account_balances_overdraft_limit_non_negative
                CHECK (overdraft_limit_minor >= 0),
            CONSTRAINT chk_account_balances_no_overdraft
                CHECK (balance_minor >= -overdraft_limit_minor),
            CONSTRAINT chk_account_balances_version_non_negative
                CHECK (version >= 0)
        );
        """
    )

    op.execute(
        """
        CREATE TABLE transactions (
            id UUID PRIMARY KEY,
            type TEXT NOT NULL,
            client_id TEXT,
            idempotency_key TEXT,
            reverses_transaction_id UUID REFERENCES transactions (id) ON DELETE RESTRICT,
            description TEXT,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT chk_transactions_type
                CHECK (type IN ('deposit', 'withdrawal', 'transfer', 'reversal')),
            CONSTRAINT chk_transactions_no_self_reversal
                CHECK (reverses_transaction_id IS NULL OR reverses_transaction_id <> id)
        );

        CREATE UNIQUE INDEX uq_transactions_client_idempotency_key
            ON transactions (client_id, idempotency_key)
            WHERE client_id IS NOT NULL AND idempotency_key IS NOT NULL;

        CREATE UNIQUE INDEX uq_transactions_reverses_once
            ON transactions (reverses_transaction_id)
            WHERE reverses_transaction_id IS NOT NULL;

        CREATE INDEX idx_transactions_created_at
            ON transactions (created_at);
        """
    )

    op.execute(
        """
        CREATE TABLE entries (
            id BIGSERIAL PRIMARY KEY,
            transaction_id UUID NOT NULL REFERENCES transactions (id) ON DELETE RESTRICT,
            account_id UUID NOT NULL REFERENCES accounts (id) ON DELETE RESTRICT,
            amount_minor BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT chk_entries_amount_non_zero CHECK (amount_minor <> 0)
        );

        CREATE INDEX idx_entries_account_created_id
            ON entries (account_id, created_at, id);

        CREATE INDEX idx_entries_transaction_id
            ON entries (transaction_id);
        """
    )

    op.execute(
        """
        CREATE TABLE idempotency_keys (
            id BIGSERIAL PRIMARY KEY,
            client_id TEXT NOT NULL,
            key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            response_status INTEGER,
            response_body JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_idempotency_keys_client_key UNIQUE (client_id, key)
        );
        """
    )


def downgrade() -> None:
    """Drop core double-entry ledger tables."""
    op.execute("DROP TABLE IF EXISTS idempotency_keys;")
    op.execute("DROP TABLE IF EXISTS entries;")
    op.execute("DROP TABLE IF EXISTS transactions;")
    op.execute("DROP TABLE IF EXISTS account_balances;")
    op.execute("DROP TABLE IF EXISTS accounts;")
