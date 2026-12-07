"""Create integrity triggers, restricted application role, and seed system accounts.

Revision ID: 0002_triggers_roles_seed
Revises: 0001_create_ledger_schema
Create Date: 2026-12-07 15:36:00
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002_triggers_roles_seed"
down_revision: str | None = "0001_create_ledger_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add zero-sum and immutability triggers, restricted role, and system accounts."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_transaction_zero_sum()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_tx_id UUID;
            v_sum BIGINT;
            v_count BIGINT;
        BEGIN
            IF TG_TABLE_NAME = 'transactions' THEN
                v_tx_id := NEW.id;
            ELSE
                v_tx_id := NEW.transaction_id;
            END IF;

            SELECT COALESCE(SUM(amount_minor), 0), COUNT(*)
              INTO v_sum, v_count
              FROM entries
             WHERE transaction_id = v_tx_id;

            IF v_count < 2 OR v_sum <> 0 THEN
                RAISE EXCEPTION
                    'Transaction % must have at least 2 entries summing to zero (count=%, sum=%)',
                    v_tx_id, v_count, v_sum
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_transactions_zero_sum
            AFTER INSERT ON transactions
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            EXECUTE FUNCTION enforce_transaction_zero_sum();

        CREATE CONSTRAINT TRIGGER trg_entries_zero_sum
            AFTER INSERT ON entries
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            EXECUTE FUNCTION enforce_transaction_zero_sum();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_ledger_mutation()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION
                '% rows are immutable and cannot be %d',
                TG_TABLE_NAME, lower(TG_OP)
                USING ERRCODE = 'restrict_violation';
        END;
        $$;

        CREATE TRIGGER trg_transactions_immutable
            BEFORE UPDATE OR DELETE ON transactions
            FOR EACH ROW
            EXECUTE FUNCTION prevent_ledger_mutation();

        CREATE TRIGGER trg_entries_immutable
            BEFORE UPDATE OR DELETE ON entries
            FOR EACH ROW
            EXECUTE FUNCTION prevent_ledger_mutation();
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_app') THEN
                CREATE ROLE ledger_app NOLOGIN;
            END IF;
        END
        $$;

        GRANT USAGE ON SCHEMA public TO ledger_app;
        GRANT SELECT, INSERT, UPDATE ON accounts, account_balances, idempotency_keys TO ledger_app;
        REVOKE DELETE, TRUNCATE ON accounts, account_balances, idempotency_keys FROM ledger_app;

        GRANT SELECT, INSERT ON transactions, entries TO ledger_app;
        REVOKE UPDATE, DELETE, TRUNCATE ON transactions, entries FROM ledger_app;

        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO ledger_app;
        """
    )

    op.execute(
        """
        INSERT INTO accounts (id, name, currency, overdraft_limit_minor, status, is_system)
        VALUES
            (
                '00000000-0000-0000-0000-000000000001',
                'cash-in/out',
                'USD',
                100000000000000,
                'active',
                TRUE
            ),
            (
                '00000000-0000-0000-0000-000000000002',
                'fees',
                'USD',
                0,
                'active',
                TRUE
            )
        ON CONFLICT (id) DO NOTHING;

        INSERT INTO account_balances (account_id, balance_minor, overdraft_limit_minor, version)
        VALUES
            ('00000000-0000-0000-0000-000000000001', 0, 100000000000000, 0),
            ('00000000-0000-0000-0000-000000000002', 0, 0, 0)
        ON CONFLICT (account_id) DO NOTHING;
        """
    )


def downgrade() -> None:
    """Revert seeded system accounts, role privileges, and triggers."""
    op.execute(
        """
        DELETE FROM account_balances
         WHERE account_id IN (
            '00000000-0000-0000-0000-000000000001',
            '00000000-0000-0000-0000-000000000002'
         );

        DELETE FROM accounts
         WHERE id IN (
            '00000000-0000-0000-0000-000000000001',
            '00000000-0000-0000-0000-000000000002'
         );
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_app') THEN
                REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM ledger_app;
                REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM ledger_app;
                REVOKE USAGE ON SCHEMA public FROM ledger_app;
            END IF;
        END
        $$;
        """
    )

    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_entries_immutable ON entries;
        DROP TRIGGER IF EXISTS trg_transactions_immutable ON transactions;
        DROP FUNCTION IF EXISTS prevent_ledger_mutation();

        DROP TRIGGER IF EXISTS trg_entries_zero_sum ON entries;
        DROP TRIGGER IF EXISTS trg_transactions_zero_sum ON transactions;
        DROP FUNCTION IF EXISTS enforce_transaction_zero_sum();
        """
    )
