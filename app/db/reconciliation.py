"""Set-based PostgreSQL queries for reporting ledger integrity discrepancies."""

from collections.abc import Sequence
from typing import cast

import psycopg
from psycopg.rows import dict_row

Row = dict[str, object]


def _fetch_issues(connection: psycopg.Connection, query: str) -> tuple[Row, ...]:
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query)
        return tuple(cast(Sequence[Row], cursor.fetchall()))


class ReconciliationRepository:
    """Read-only set-based integrity checks over the ledger tables."""

    @staticmethod
    def global_currency_imbalances(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT a.currency, SUM(e.amount_minor)::numeric AS total_minor
            FROM entries AS e
            JOIN accounts AS a ON a.id = e.account_id
            GROUP BY a.currency
            HAVING SUM(e.amount_minor) <> 0
            ORDER BY a.currency
            """,
        )

    @staticmethod
    def transaction_imbalances(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT t.id AS transaction_id, t.type,
                   COUNT(e.id)::bigint AS entry_count,
                   COUNT(DISTINCT a.currency)::bigint AS currency_count,
                   COALESCE(SUM(e.amount_minor), 0)::numeric AS total_minor
            FROM transactions AS t
            LEFT JOIN entries AS e ON e.transaction_id = t.id
            LEFT JOIN accounts AS a ON a.id = e.account_id
            GROUP BY t.id, t.type
            HAVING COUNT(e.id) < 2
                OR COUNT(DISTINCT a.currency) > 1
                OR COALESCE(SUM(e.amount_minor), 0) <> 0
            ORDER BY t.id
            """,
        )

    @staticmethod
    def account_balance_imbalances(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT a.id AS account_id, a.currency, b.balance_minor AS stored_minor,
                   COALESCE(SUM(e.amount_minor), 0)::numeric AS calculated_minor
            FROM accounts AS a
            JOIN account_balances AS b ON b.account_id = a.id
            LEFT JOIN entries AS e ON e.account_id = a.id
            GROUP BY a.id, a.currency, b.balance_minor
            HAVING b.balance_minor::numeric <> COALESCE(SUM(e.amount_minor), 0)
            ORDER BY a.id
            """,
        )

    @staticmethod
    def entries_with_missing_references(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT e.id AS entry_id, e.transaction_id, e.account_id,
                   (t.id IS NULL) AS missing_transaction,
                   (a.id IS NULL) AS missing_account
            FROM entries AS e
            LEFT JOIN transactions AS t ON t.id = e.transaction_id
            LEFT JOIN accounts AS a ON a.id = e.account_id
            WHERE t.id IS NULL OR a.id IS NULL
            ORDER BY e.id
            """,
        )

    @staticmethod
    def accounts_missing_balances(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT a.id AS account_id, a.currency
            FROM accounts AS a
            LEFT JOIN account_balances AS b ON b.account_id = a.id
            WHERE b.account_id IS NULL
            ORDER BY a.id
            """,
        )

    @staticmethod
    def orphan_balances(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT b.account_id, b.balance_minor AS stored_minor
            FROM account_balances AS b
            LEFT JOIN accounts AS a ON a.id = b.account_id
            WHERE a.id IS NULL
            ORDER BY b.account_id
            """,
        )

    @staticmethod
    def invalid_reversal_references(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT t.id AS transaction_id, t.type,
                   t.reverses_transaction_id AS original_transaction_id,
                   original.type AS original_type
            FROM transactions AS t
            LEFT JOIN transactions AS original ON original.id = t.reverses_transaction_id
            WHERE (t.type = 'reversal' AND (
                       t.reverses_transaction_id IS NULL
                       OR original.id IS NULL
                       OR original.type = 'reversal'
                   ))
               OR (t.type <> 'reversal' AND t.reverses_transaction_id IS NOT NULL)
            ORDER BY t.id
            """,
        )

    @staticmethod
    def duplicate_reversals(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            SELECT reverses_transaction_id AS original_transaction_id,
                   COUNT(*)::bigint AS reversal_count,
                   ARRAY_AGG(id ORDER BY id) AS reversal_ids
            FROM transactions
            WHERE reverses_transaction_id IS NOT NULL
            GROUP BY reverses_transaction_id
            HAVING COUNT(*) > 1
            ORDER BY reverses_transaction_id
            """,
        )

    @staticmethod
    def reversal_entry_mismatches(connection: psycopg.Connection) -> tuple[Row, ...]:
        return _fetch_issues(
            connection,
            """
            WITH expected AS (
                SELECT reversal.id AS reversal_id,
                       reversal.reverses_transaction_id AS original_transaction_id,
                       original_entry.account_id,
                       -original_entry.amount_minor::numeric AS amount_minor,
                       COUNT(*)::bigint AS entry_count
                FROM transactions AS reversal
                JOIN entries AS original_entry
                  ON original_entry.transaction_id = reversal.reverses_transaction_id
                WHERE reversal.type = 'reversal'
                GROUP BY reversal.id, reversal.reverses_transaction_id,
                         original_entry.account_id, -original_entry.amount_minor::numeric
            ), actual AS (
                SELECT reversal.id AS reversal_id,
                       reversal.reverses_transaction_id AS original_transaction_id,
                       reversal_entry.account_id,
                       reversal_entry.amount_minor::numeric AS amount_minor,
                       COUNT(*)::bigint AS entry_count
                FROM transactions AS reversal
                JOIN entries AS reversal_entry ON reversal_entry.transaction_id = reversal.id
                WHERE reversal.type = 'reversal'
                GROUP BY reversal.id, reversal.reverses_transaction_id,
                         reversal_entry.account_id, reversal_entry.amount_minor::numeric
            )
            SELECT COALESCE(expected.reversal_id, actual.reversal_id) AS reversal_id,
                   COALESCE(
                       expected.original_transaction_id, actual.original_transaction_id
                   ) AS original_transaction_id,
                   COUNT(*)::bigint AS mismatched_entry_groups
            FROM expected
            FULL OUTER JOIN actual
              ON expected.reversal_id = actual.reversal_id
             AND expected.account_id = actual.account_id
             AND expected.amount_minor = actual.amount_minor
            WHERE expected.entry_count IS DISTINCT FROM actual.entry_count
            GROUP BY COALESCE(expected.reversal_id, actual.reversal_id),
                     COALESCE(
                         expected.original_transaction_id, actual.original_transaction_id
                     )
            ORDER BY reversal_id
            """,
        )
