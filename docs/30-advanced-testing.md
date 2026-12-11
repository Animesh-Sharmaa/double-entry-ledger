# Step 30 — Advanced Testing

**Run verified:** 2026-12-11
**Scope:** randomized financial invariants, persistence failure injection, interruption/restart,
and negative-proof experiments. These tests do not change application financial behavior.

## Test environment and repeatability

`tests/integration/test_advanced_testing.py` runs each advanced scenario against a uniquely named
PostgreSQL database created from the configured migration server. The fixture migrates through
`0003_idempotency_retention`, applies only the database-local grants from `0004`, and reuses the
already-provisioned cluster roles. It does not execute the role-password migration. Each database
is dropped after its test, including the schemas used for the mutation experiments. The persistent
development database and its volumes are not reset or changed by these tests.

The configured migration role must have `CREATEDB`, and the cluster must already contain
`ledger_app` and `ledger_runtime` with the runtime role assigned to `ledger_app`. The fixture checks
these prerequisites before creating anything and fails instead of attempting to provision or
alter cluster-wide roles.

The Hypothesis sequence test is deterministic (`derandomize=True`, no example database), runs 15
examples, and generates 1–12 valid operations per example. It exercises deposits, withdrawals,
transfers, and eligible reversals; each example also attempts an over-limit withdrawal and compares
financial state before and after the expected failure. This is a bounded runtime trade-off rather
than exhaustive state-space exploration. The complete test suite took 41.18 seconds with coverage
enabled in the verified run.

## Requirement-to-test traceability

| Requirement / invariant | Passing test evidence |
| --- | --- |
| Each financial transaction has at least two entries whose sum is zero | `test_random_valid_financial_sequences_preserve_ledger_invariants`; `test_unbalanced_transaction_rejected_on_commit`; `test_transaction_without_entries_rejected_on_commit` |
| Stored customer and system balances equal their ledger-entry totals | `_database_invariants` invoked by the property and restart tests; `test_one_hundred_parallel_overlapping_transfers_conserve_money` |
| Balance snapshots stay within configured overdraft limits | Property sequence model and `_database_invariants`; `test_overdraft_limit_enforced` |
| Deposits, withdrawals, transfers, and eligible reversals preserve the model state | `test_random_valid_financial_sequences_preserve_ledger_invariants`; reversal API and domain tests |
| Rejected operations leave no financial writes | Property test's rejected withdrawal snapshot; `test_failure_injection_rolls_back_every_transfer_stage`; existing transfer and idempotency rollback tests |
| Transfer rollback covers the idempotency claim, transaction insert, entries, both balance updates, transaction reload, response construction, and response storage | `test_failure_injection_rolls_back_every_transfer_stage` |
| An interrupted transaction does not leave partial financial state; a later connection recovers | `test_backend_termination_rolls_back_inflight_transfer_and_restart_recovers` |
| A committed transfer remains readable after a new application lifespan starts | `test_backend_termination_rolls_back_inflight_transfer_and_restart_recovers` |
| Disabling row locks causes the concurrency invariant check to fail | `test_disabling_balance_locks_makes_concurrency_invariant_fail` deliberately replaces the lock method only in the disposable test and observes stored balance 40 versus ledger total -20 after two concurrent withdrawals |
| Removing the overdraft check causes the existing integrity assertion to fail | `test_removing_overdraft_constraint_makes_integrity_assertion_fail` drops the check only in its disposable database and confirms the assertion used by `test_overdraft_limit_enforced` fails |

Existing API tests also cover exact idempotency replay, reversal uniqueness, lock ordering,
deadlock/timeout rollback, immutable entries, foreign keys, balance/account-limit agreement, and
database zero-sum triggers.

## Coverage review

Coverage was collected for the full suite with `coverage run --source=app -m pytest` against the
disposable PostgreSQL database. The result was **93% for `app/` (1,767 of 1,891 statements; 124
missed)**. Module coverage ranged from 72% in `app/maintenance.py` to 100% in the database
transaction scope and reconciliation service. Financial-path modules measured 90% for ledger,
91% for reversals, 92% for transfers, and 96% for repositories. Domain validation was 100%; domain
entities measured 89% and money 92%.

The remaining uncovered statements are mostly exceptional configuration/maintenance paths and
alternate API/error branches. Financial coverage is strong but not exhaustive: the generated
sequences use USD and three customer accounts, and cover a bounded range of operation lengths and
amounts. The restart test terminates the PostgreSQL backend immediately before commit; it does not
simulate a host power loss or a PostgreSQL container restart. The suite does not inject a lost HTTP
response after a successful commit. These are documented limits of this verification, not claims
that those failure modes were exhaustively proven.

## Verified results

- Full pytest suite on PostgreSQL: **202 passed, 0 skipped**.
- Warning: one third-party Starlette `BlockingPortal` deprecation warning from
  `starlette.testclient`; no application warnings were reported.
- Ruff lint, Ruff format check, Mypy, and `git diff --check`: passed.
- Disposable Step 30 database count after teardown: **0 remaining**.
- No migration files, production schema, persistent development database, or Docker volume were
  changed.
