"""Run the read-only ledger reconciliation from the command line."""

import sys
from typing import TextIO

import psycopg
from psycopg_pool import PoolTimeout

from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.db.transaction import DatabaseConcurrencyError, DatabaseUnavailableError
from app.services.reconciliation import ReconciliationReport, ReconciliationService


def print_report(report: ReconciliationReport, output: TextIO) -> int:
    """Print a human-readable report and return 0 for consistent, 1 for discrepancies."""
    passed_count = sum(check.passed for check in report.checks)
    print(f"Overall status: {report.status}", file=output)
    print(
        f"Checks passed: {passed_count}/{len(report.checks)}; "
        f"discrepancy findings: {report.discrepancy_count}",
        file=output,
    )
    print(
        f"Affected accounts: {report.affected_account_count}; "
        f"affected transactions: {report.affected_transaction_count}",
        file=output,
    )
    for check in report.checks:
        state = "PASS" if check.passed else "FAIL"
        print(f"[{state}] {check.name}: {check.affected_count} affected", file=output)
        for issue in check.discrepancies:
            context = f"{issue.entity_type}={issue.entity_id}"
            if issue.currency is not None:
                context += f" currency={issue.currency}"
            if issue.details:
                values = ", ".join(f"{key}={value}" for key, value in issue.details.items())
                context += f" ({values})"
            print(f"  {context}", file=output)
    return 0 if report.consistent else 1


def main() -> int:
    """Run reconciliation using the project's configured PostgreSQL connection."""
    settings = Settings()
    pool = create_pool(settings)
    try:
        pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
        report = ReconciliationService(pool).reconcile()
        return print_report(report, sys.stdout)
    except (DatabaseUnavailableError, DatabaseConcurrencyError, psycopg.Error, PoolTimeout) as exc:
        print(
            "Reconciliation could not complete "
            f"(error_type={type(exc).__name__}, sqlstate={getattr(exc, 'sqlstate', None)}).",
            file=sys.stderr,
        )
        return 2
    finally:
        close_pool(pool)


if __name__ == "__main__":
    raise SystemExit(main())
