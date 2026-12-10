"""Read-only reconciliation use case and structured integrity report."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

import psycopg
from psycopg_pool import ConnectionPool

from app.db.reconciliation import ReconciliationRepository, Row
from app.db.transaction import transaction_scope


@dataclass(frozen=True, slots=True)
class ReconciliationDiscrepancy:
    """A minimal diagnostic record with stable identifiers and observed values."""

    entity_type: str
    entity_id: str
    account_id: uuid.UUID | None = None
    transaction_id: uuid.UUID | None = None
    related_transaction_id: uuid.UUID | None = None
    currency: str | None = None
    details: Mapping[str, str | int | bool | None] | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationCheck:
    """Outcome and findings for one integrity check."""

    name: str
    passed: bool
    affected_count: int
    discrepancies: tuple[ReconciliationDiscrepancy, ...]


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Point-in-time status and findings for the complete ledger audit."""

    checked_at: datetime
    consistent: bool
    checks: tuple[ReconciliationCheck, ...]
    discrepancy_count: int
    affected_account_count: int
    affected_transaction_count: int

    @property
    def status(self) -> Literal["consistent", "inconsistent"]:
        """Return a concise machine-readable overall status."""
        return "consistent" if self.consistent else "inconsistent"


def _uuid(row: Row, key: str) -> uuid.UUID | None:
    value = row.get(key)
    return None if value is None else cast(uuid.UUID, value)


def _int(row: Row, key: str) -> int:
    value = row[key]
    return int(cast(int, value))


def _str(row: Row, key: str) -> str:
    return cast(str, row[key])


def _check(name: str, findings: tuple[ReconciliationDiscrepancy, ...]) -> ReconciliationCheck:
    return ReconciliationCheck(
        name=name,
        passed=not findings,
        affected_count=len(findings),
        discrepancies=findings,
    )


class ReconciliationService:
    """Coordinate a consistent, read-only snapshot of ledger integrity checks."""

    def __init__(self, pool: ConnectionPool[psycopg.Connection]) -> None:
        self._pool = pool

    def reconcile(self) -> ReconciliationReport:
        """Run every check in one PostgreSQL repeatable-read, read-only transaction."""
        with transaction_scope(self._pool) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return self.reconcile_connection(connection)

    @staticmethod
    def reconcile_connection(connection: psycopg.Connection) -> ReconciliationReport:
        """Build a report using only SELECT statements on a caller-managed transaction."""
        checks = (
            _check(
                "global_currency_balance",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="currency",
                        entity_id=_str(row, "currency"),
                        currency=_str(row, "currency"),
                        details={"total_minor": _int(row, "total_minor")},
                    )
                    for row in ReconciliationRepository.global_currency_imbalances(connection)
                ),
            ),
            _check(
                "transaction_balances",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="transaction",
                        entity_id=str(row["transaction_id"]),
                        transaction_id=_uuid(row, "transaction_id"),
                        details={
                            "type": _str(row, "type"),
                            "entry_count": _int(row, "entry_count"),
                            "currency_count": _int(row, "currency_count"),
                            "total_minor": _int(row, "total_minor"),
                        },
                    )
                    for row in ReconciliationRepository.transaction_imbalances(connection)
                ),
            ),
            _check(
                "account_balance_consistency",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="account",
                        entity_id=str(row["account_id"]),
                        account_id=_uuid(row, "account_id"),
                        currency=_str(row, "currency"),
                        details={
                            "stored_minor": _int(row, "stored_minor"),
                            "calculated_minor": _int(row, "calculated_minor"),
                        },
                    )
                    for row in ReconciliationRepository.account_balance_imbalances(connection)
                ),
            ),
            _check(
                "entry_references",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="entry",
                        entity_id=str(row["entry_id"]),
                        account_id=_uuid(row, "account_id"),
                        transaction_id=_uuid(row, "transaction_id"),
                        details={
                            "missing_account": cast(bool, row["missing_account"]),
                            "missing_transaction": cast(bool, row["missing_transaction"]),
                        },
                    )
                    for row in ReconciliationRepository.entries_with_missing_references(connection)
                ),
            ),
            _check(
                "account_balance_records",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="account",
                        entity_id=str(row["account_id"]),
                        account_id=_uuid(row, "account_id"),
                        currency=_str(row, "currency"),
                        details={"missing_balance_record": True},
                    )
                    for row in ReconciliationRepository.accounts_missing_balances(connection)
                ),
            ),
            _check(
                "orphan_balance_records",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="balance",
                        entity_id=str(row["account_id"]),
                        account_id=_uuid(row, "account_id"),
                        details={"stored_minor": _int(row, "stored_minor")},
                    )
                    for row in ReconciliationRepository.orphan_balances(connection)
                ),
            ),
            _check(
                "reversal_references",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="transaction",
                        entity_id=str(row["transaction_id"]),
                        transaction_id=_uuid(row, "transaction_id"),
                        related_transaction_id=_uuid(row, "original_transaction_id"),
                        details={
                            "type": _str(row, "type"),
                            "original_type": (
                                None if row["original_type"] is None else _str(row, "original_type")
                            ),
                        },
                    )
                    for row in ReconciliationRepository.invalid_reversal_references(connection)
                ),
            ),
            _check(
                "reversal_at_most_once",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="transaction",
                        entity_id=str(row["original_transaction_id"]),
                        transaction_id=_uuid(row, "original_transaction_id"),
                        details={
                            "reversal_count": _int(row, "reversal_count"),
                            "reversal_ids": ",".join(
                                str(value) for value in cast(list[uuid.UUID], row["reversal_ids"])
                            ),
                        },
                    )
                    for row in ReconciliationRepository.duplicate_reversals(connection)
                ),
            ),
            _check(
                "reversal_entries_match_original",
                tuple(
                    ReconciliationDiscrepancy(
                        entity_type="transaction",
                        entity_id=str(row["reversal_id"]),
                        transaction_id=_uuid(row, "reversal_id"),
                        related_transaction_id=_uuid(row, "original_transaction_id"),
                        details={"mismatched_entry_groups": _int(row, "mismatched_entry_groups")},
                    )
                    for row in ReconciliationRepository.reversal_entry_mismatches(connection)
                ),
            ),
        )
        discrepancies = tuple(issue for check in checks for issue in check.discrepancies)
        accounts = {issue.account_id for issue in discrepancies if issue.account_id is not None}
        transactions = {
            transaction_id
            for issue in discrepancies
            for transaction_id in (issue.transaction_id, issue.related_transaction_id)
            if transaction_id is not None
        }
        return ReconciliationReport(
            checked_at=datetime.now(UTC),
            consistent=all(check.passed for check in checks),
            checks=checks,
            discrepancy_count=len(discrepancies),
            affected_account_count=len(accounts),
            affected_transaction_count=len(transactions),
        )
