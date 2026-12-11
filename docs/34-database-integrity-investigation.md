# Step 34 — Database Integrity Investigation

**Investigation date:** 2026-12-11

**Database:** configured `DATABASE_URL` target `ledger`, accessed as `ledger_runtime` on the project's PostgreSQL 16.16 container

**Result:** read-only reconciliation found 340 account balance snapshot mismatches. The current evidence attributes them to committed historical test setup, not a database target mismatch or a demonstrated production service-path defect.

## Methodology and safety

- Read the configured target through `app.config.Settings` and connected only to the configured runtime URL. The investigation did not print or store credentials.
- Set the PostgreSQL connection's `default_transaction_read_only=on`, then started a `REPEATABLE READ READ ONLY` transaction. PostgreSQL reported `transaction_read_only=on`.
- Ran the same `ReconciliationService.reconcile_connection` used by the application, and independently selected account UUID, name, creation time, stored snapshot, sum of signed entries, entry count, and entry time bounds using the query shape in `ReconciliationRepository.account_balance_imbalances`.
- Grouped the discrepancies by test fixture name, inspected the associated transaction type/description/history, and compared those records with the historical test helper source before the Step 26 fix (`f0da282^`) and the Step 26 changes (`f0da282`).
- Made no SQL changes. No migration, cleanup task, test suite, or application write was run during this investigation. The database and Docker volumes were not reset, deleted, or modified.

The current project configuration resolves to `ledger_runtime@localhost:5433/ledger`; PostgreSQL reports the container-side address and port `172.18.0.2:5432` on version 16.16. This is the expected project database target, not a connection to a different database. The applied schema is at the previously verified Alembic head, `0004_runtime_role`. The findings therefore do not arise from accidentally reconciling another database or schema.

## Read-only reconciliation result

The final read-only run reported:

**Run time:** 2026-12-11 12:53:13 UTC.

- Overall status: **inconsistent**.
- Checks passed: **8 of 9**.
- Discrepancies: **340**, all in `account_balance_consistency`.
- Global per-currency totals, transaction entry count/sum/currency, entry references, balance-row existence, orphan balances, reversal references, reversal uniqueness, and reversal-entry matching all passed.
- All 340 affected accounts are non-system, active USD test accounts. Their account creation timestamps range from `2026-12-10 06:51:36 UTC` to `2026-12-10 10:49:49 UTC` (12:21–16:19 local time on December 10), before the Step 26 fixture correction commit at `2026-12-10 16:53:01 +05:30`.
- The arithmetic sum of `stored_minor - calculated_minor` over these rows is **252,735 minor units**. This is only the sum of snapshot differences across the affected test accounts; it is not a customer-loss estimate.

Reconciliation calculates each account's expected snapshot as the sum of its signed `entries.amount_minor` values. It does not use account opening balance fields or silently discount named test accounts. The exact affected IDs, snapshot values, ledger totals, creation timestamps, and entry counts are listed in the appendix below.

## Root cause and evidence

The current 340 records reproduce the earlier Step 26 split exactly:

| Stored test-data category | Affected accounts | Evidence in this database |
| --- | ---: | --- |
| Step 21 transfer helpers (`step21-*`) | 40 | Names use the Step 21 fixture prefix; created before the Step 26 fix |
| Step 22 ledger helpers (`step22-*`) | 18 | Names use the Step 22 fixture prefix; created before the Step 26 fix |
| Step 23 concurrency helpers (`step23-*`) | 78 | Names use the Step 23 fixture prefix; created before the Step 26 fix |
| Step 24 idempotency helpers (`step24-*`) | 96 | Names use the Step 24 fixture prefix; created before the Step 26 fix |
| Step 25 reversal helpers (`step25-*`) | 64 | Names use the Step 25 fixture prefix; created before the Step 26 fix |
| **Historical direct-balance helper total** | **296** | **40 + 18 + 78 + 96 + 64** |
| Schema-constraint fixture, `Alice` / `Bob` | 44 | 22 pairs, each linked to a `transfer` named `balanced commit test` |
| **Total** | **340** | **296 + 44** |

Transaction history attached to the affected accounts was also grouped from the same database snapshot. **302 accounts have at least one entry; 38 have none.** The histories contain only ledger operations associated with the named tests:

| Test category | Affected accounts with this history | Observed transaction history |
| --- | ---: | --- |
| Step 21 | 40 | 20 test transfers (`step21-success-*` descriptions), 40 entry rows |
| Step 22 | 18 | 18 deposits and 18 withdrawals, 36 entry rows |
| Step 23 | 52 with entries; 26 without entries | 1,326 transfer transactions and 130 withdrawals; 1,482 entry rows across the affected accounts |
| Step 24 | 84 with entries; 12 without entries | 12 deposits, 48 transfers, and 12 withdrawals; 84 entry rows |
| Step 25 | 64 | 40 reversals, 48 transfers, and 8 withdrawals; 112 entry rows |
| `Alice` / `Bob` schema fixture | 44 | 22 balanced transfers named `balanced commit test`, 44 entry rows |

The entry count in the appendix is per affected account. Transfer and reversal rows therefore appear once for each affected side, while the transaction counts above count each transaction header once within that category.

The old Step 21–25 helpers created rows in `accounts` and `account_balances`, then seeded an opening balance by directly calling `AccountBalanceRepository.update_balance` without a matching opening ledger transaction. The affected account names, stored-versus-ledger differences, pre-fix timestamps, and old source code align with that setup. In the historical Step 26 parent tree, these direct writes are visible in `tests/integration/test_transfers_api.py`, `test_ledger_api.py`, `test_idempotency_api.py`, `test_reversals_api.py`, and `tests/concurrency/test_concurrent_operations.py` (`git show f0da282^:<path>`). The affected categories correspond to those fixture prefixes.

The remaining 44 rows are exactly 22 `Alice` accounts and 22 `Bob` accounts. Their entry history consists of 22 balanced transfers with description `balanced commit test`; each pair had snapshots initialized to 1000 and 0, then committed entries of -500 and +500 without updating those snapshots. The historical `tests/integration/test_schema_constraints.py` implementation explicitly called `conn.commit()` for this test. The Step 26 patch changed it to use the rollback fixture and changed its purpose to checking the deferred constraint without persisting test rows.

The Step 26 correction (`f0da282`, `feat(reconciliation): implement ledger integrity checks`) replaced test opening-balance snapshot writes with `LedgerMovementService` deposits/withdrawals in `tests/financial_fixtures.py` and updated the affected Step 21–25 helper callers. It also changed the schema-constraint test to roll back. That correction prevents these setup patterns from creating new unexplained balances; it did not and could not remove already committed immutable history. The timestamps show the 340 affected account rows predate that correction.

The current `tests/financial_fixtures.py` represents non-zero opening values through real deposit/withdrawal ledger transactions. The current schema-constraint fixture rolls back. This is evidence the corresponding setup defect was corrected in source. The persistent records remain because previous runs committed them. Financial test helpers still connect to the configured project database, however; the current helper can leave **ledger-valid** test accounts and entries there. Isolated databases are used by the Step 30 advanced tests and Step 31 performance runner, but the ordinary Step 21–25 API/concurrency integration fixtures are not globally isolated from the configured database.

## Classification

- **Historical test-fixture contamination:** confirmed. The 296+44 categories, test names, transaction description, values, timestamps, and historical source match the earlier Step 26 investigation.
- **Genuine data-integrity discrepancy:** confirmed in the current database. The 340 stored balance snapshots do not equal their associated ledger-entry totals. Reconciliation correctly reports this; the rows are not harmless simply because they are test records.
- **Database/environment mismatch:** not indicated. The configured URL reached the intended project `ledger` database on PostgreSQL 16.16, and the applied revision was the expected head.
- **Production application write defect:** not demonstrated. The affected rows identify themselves as historical test data; the direct setup writes were in test helpers and predate the Step 26 fix. Financial service paths write entries and snapshots in one transaction. Database transaction-level integrity checks also passed. This investigation cannot prove the absence of every possible application defect, and the database has no statement-audit history to identify the exact process/user for each old insert/update.

## Risk assessment

The 340 rows violate the account snapshot invariant. Any API balance read for one of these test accounts can return a value different from the ledger-derived total, and a later write could make eligibility decisions from the stored snapshot. The account names and historical source strongly identify test artifacts, but the discrepancy must remain visible until the owner decides how to handle this development database. No evidence in this investigation indicates that customer-named or system accounts are among these 340 rows; no inference is made about data outside this affected set.

The reconciliation result is useful here: it isolates the problem to balance snapshots. Transaction entries remain balanced, and no missing references or reversal defects were found by the other eight checks. That narrows the cause but does not make snapshot divergence acceptable.

## Recommended remediation plan (not executed)

1. Preserve the existing volume and take a separately stored backup before any future remediation. Confirm the database's purpose and whether any test-like data is intended to be retained.
2. Stop directing ordinary integration tests at the persistent development database. Prefer a unique disposable PostgreSQL database per run or transaction/schema-isolated fixtures, with safeguards that validate the database name before any teardown.
3. Keep all non-zero test opening balances represented by normal balanced ledger operations. Do not reintroduce direct `account_balances.balance_minor` seeding.
4. For the existing 340 rows, prepare a reviewed per-account plan from the appendix and the original test intent. Because entries and transactions are immutable and the schema carries no audit history for the old snapshot updates, do not blindly rewrite balances or delete ledger rows. If the database is to be retained, any correction needs an explicitly approved, auditable remediation design that preserves ledger meaning; test-only values may require a dedicated, approved test-database retirement/recreation plan instead.
5. Re-run reconciliation only after an authorized remediation in an explicitly selected target, and retain the before/after reports. Do not change reconciliation to ignore fixture names or discrepancies.

## Exact affected accounts

`stored` is `account_balances.balance_minor`; `ledger_total` is `SUM(entries.amount_minor)` (zero when an account has no entries); `delta` is stored minus ledger total. All timestamps below are UTC. This list was generated from the same read-only repeatable-read snapshot as the reconciliation result.

| Account ID | Test category | Created at (UTC) | Stored | Ledger total | Delta | Entry count |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `01a2d9d7-62a4-4591-837a-d8610b669b47` | step24 | 2026-12-10T10:19:37.170318+00:00 | 75 | -25 | 100 | 1 |
| `02f509be-b7fd-4e84-89a9-544167b3293d` | step25 | 2026-12-10T10:17:04.535679+00:00 | 100 | 0 | 100 | 2 |
| `03282088-b2fd-430b-a927-35d57503dbad` | step23 | 2026-12-10T10:18:40.202172+00:00 | 10 | 0 | 10 | 0 |
| `0449c8c4-25f7-492f-9096-76d6348a66a0` | step21 | 2026-12-10T10:18:51.161906+00:00 | 170 | 150 | 20 | 1 |
| `04ad58ee-fbd1-4b2d-9268-7fbcf9b3471c` | step23 | 2026-12-10T10:17:12.893029+00:00 | 10 | 0 | 10 | 0 |
| `05a474d2-ddb5-436b-86ba-d9e773392dbd` | step24 | 2026-12-10T10:16:59.047507+00:00 | 350 | 100 | 250 | 1 |
| `09fb2c85-2bb0-4c38-92d5-c0604ee47a7f` | step25 | 2026-12-10T10:17:28.145562+00:00 | 100 | 0 | 100 | 2 |
| `0aba9d01-c504-4d0e-93dc-005480885795` | step24 | 2026-12-10T09:57:29.605115+00:00 | 900 | -100 | 1000 | 1 |
| `0cc0902c-4163-4faf-81bf-b5ae6978c27f` | step24 | 2026-12-10T09:59:29.084446+00:00 | 350 | 100 | 250 | 1 |
| `0cc3d88f-22bf-47cd-abe9-ce35ef59de73` | step24 | 2026-12-10T09:57:30.044950+00:00 | 75 | -25 | 100 | 1 |
| `0cf266f2-d950-4596-a332-a1ba40344e94` | step24 | 2026-12-10T10:01:40.728226+00:00 | 75 | -25 | 100 | 1 |
| `0cf5040e-db22-43a0-9b17-cf43bcda25bf` | step24 | 2026-12-10T10:01:40.316334+00:00 | 10 | 0 | 10 | 0 |
| `0d3d8fbe-d302-4305-b8c6-071220145eba` | step25 | 2026-12-10T10:17:28.867062+00:00 | 75 | -25 | 100 | 1 |
| `0e99eed3-995c-4215-a366-f9ac6ea03149` | step24 | 2026-12-10T10:48:16.332588+00:00 | 900 | -100 | 1000 | 1 |
| `0eff8393-1d62-4b64-8f4a-a0ce9fdbce34` | step21 | 2026-12-10T09:11:17.040915+00:00 | 170 | 150 | 20 | 1 |
| `0f27f5af-379c-4da5-99b9-23acd84c4bce` | step23 | 2026-12-10T10:48:30.266823+00:00 | 900 | -100 | 1000 | 100 |
| `0fe4c1f6-9934-441e-afb3-b99e6ecbf9cc` | step23 | 2026-12-10T10:48:31.719459+00:00 | 25 | 0 | 25 | 0 |
| `1077c456-a162-41b3-999c-5b19d121c3d4` | step23 | 2026-12-10T10:49:35.808124+00:00 | 5000 | 0 | 5000 | 2 |
| `11c2494a-f753-4b8b-9aec-cdf0aec7f0f4` | step24 | 2026-12-10T10:16:58.967661+00:00 | 900 | -100 | 1000 | 1 |
| `11d0d690-5343-416f-a91f-8d0436dae90b` | step21 | 2026-12-10T09:10:37.385552+00:00 | -50 | -150 | 100 | 1 |
| `12fa1480-c69d-44c4-b069-64e6536e1074` | step24 | 2026-12-10T10:49:40.422389+00:00 | 1100 | 100 | 1000 | 1 |
| `13c20985-776e-49a9-a21d-1d8717c801db` | step22 | 2026-12-10T10:19:39.120614+00:00 | -25 | -125 | 100 | 2 |
| `14dc733e-d81b-4415-8ba2-c717bc6282ea` | step24 | 2026-12-10T10:19:38.004730+00:00 | 800 | -200 | 1000 | 1 |
| `156e3912-19b8-416c-a615-ae307e1f6df6` | step23 | 2026-12-10T09:29:48.314837+00:00 | 25 | 0 | 25 | 0 |
| `1637fff5-d033-400a-acae-2c394540f02b` | step25 | 2026-12-10T10:19:43.045780+00:00 | 75 | -25 | 100 | 1 |
| `1676c846-d117-4aad-a6d7-b928bc5dcb1b` | step23 | 2026-12-10T09:29:46.589213+00:00 | 0 | -1000 | 1000 | 10 |
| `17433b9d-a766-4658-b970-8eefe35a234f` | step24 | 2026-12-10T10:18:42.822964+00:00 | 350 | 100 | 250 | 1 |
| `1777ed23-0889-410f-9967-e1b64d3f9367` | step24 | 2026-12-10T10:18:44.385366+00:00 | 75 | -25 | 100 | 1 |
| `177c2fd0-9436-4ba2-a777-59329fc8ec94` | step25 | 2026-12-10T10:16:24.803650+00:00 | 75 | -25 | 100 | 1 |
| `17d4d9ab-abe3-4d56-9791-1d1b9a865b83` | step24 | 2026-12-10T10:00:58.990096+00:00 | 10 | 0 | 10 | 0 |
| `17ebf484-d49b-491d-b266-f89dae4734b1` | step22 | 2026-12-10T10:48:19.624251+00:00 | -25 | -125 | 100 | 2 |
| `184068b3-4959-4d52-9c7d-a6834466e376` | step21 | 2026-12-10T07:58:02.204283+00:00 | -50 | -150 | 100 | 1 |
| `19970680-9c15-48c3-9feb-da860f91b14b` | Alice | 2026-12-10T10:49:49.149824+00:00 | 1000 | -500 | 1500 | 1 |
| `1a0771e1-eb0e-4cd0-a329-b560d8787f06` | Alice | 2026-12-10T10:01:44.471432+00:00 | 1000 | -500 | 1500 | 1 |
| `1a52531d-3469-4309-8f9b-d4ba941ad365` | step24 | 2026-12-10T10:17:22.567906+00:00 | 10 | 0 | 10 | 0 |
| `1b1d2dce-9575-4ff6-affe-152d9468b4c5` | Bob | 2026-12-10T09:10:36.878402+00:00 | 0 | 500 | -500 | 1 |
| `1c3a8b06-a2f5-4fd6-8944-0dfa08e3b16b` | Bob | 2026-12-10T10:49:49.149824+00:00 | 0 | 500 | -500 | 1 |
| `1c5572a7-cf2c-4167-969a-00ae2d3d0163` | step24 | 2026-12-10T10:48:18.563957+00:00 | 800 | -200 | 1000 | 1 |
| `1c968f45-9e9b-434d-b0da-ef866d7f8939` | step23 | 2026-12-10T10:19:31.698530+00:00 | 900 | -100 | 1000 | 100 |
| `1cf4da79-585c-4bfc-995a-8493548d481a` | step21 | 2026-12-10T09:59:25.806595+00:00 | 170 | 150 | 20 | 1 |
| `1dd6e546-fd06-4394-a48d-e7645b21d9f3` | step25 | 2026-12-10T10:16:24.141147+00:00 | 100 | 0 | 100 | 2 |
| `1e3e10ea-03c7-4370-91ed-e1b7f8ff534e` | step25 | 2026-12-10T10:17:05.961867+00:00 | 100 | 0 | 100 | 2 |
| `1f14ae06-caf8-4e5f-91f6-1b89ff0e2e9d` | step22 | 2026-12-10T10:17:24.814440+00:00 | -25 | -125 | 100 | 2 |
| `1f3afa7b-e711-4ff1-9c09-c2b8dc5b9242` | step21 | 2026-12-10T07:58:02.245008+00:00 | 170 | 150 | 20 | 1 |
| `22155ca9-037c-4d30-9804-f680abcb4421` | step25 | 2026-12-10T10:16:22.773317+00:00 | 100 | 0 | 100 | 2 |
| `221770fd-fcb4-4f35-8291-01f5cd258f96` | step22 | 2026-12-10T09:29:35.473070+00:00 | -25 | -125 | 100 | 2 |
| `22daadd4-39dc-4410-8040-3ad4bb4752d1` | step21 | 2026-12-10T10:48:49.427063+00:00 | -50 | -150 | 100 | 1 |
| `23dfea97-01bd-4302-8923-ac1bf4401fb8` | step21 | 2026-12-10T09:30:23.550124+00:00 | -50 | -150 | 100 | 1 |
| `23e307e6-66b4-4f9e-966b-e8ffe74d3c3a` | Alice | 2026-12-10T10:48:48.915329+00:00 | 1000 | -500 | 1500 | 1 |
| `25c6e7c0-03aa-4275-8df8-e38fc0cf2102` | step25 | 2026-12-10T10:49:46.865615+00:00 | 100 | 0 | 100 | 2 |
| `2672f187-8d26-4536-8e67-a70d1d00af49` | step24 | 2026-12-10T10:48:17.068532+00:00 | 900 | -100 | 1000 | 1 |
| `2755e38e-af67-4343-8e06-aa911162e3a5` | step24 | 2026-12-10T10:17:23.352720+00:00 | 990 | -10 | 1000 | 1 |
| `27628a53-e57f-4b9a-9754-07b4f9ac8e2b` | step24 | 2026-12-10T10:01:41.174356+00:00 | 990 | -10 | 1000 | 1 |
| `2789fa87-3dc5-4820-9b2a-d541c768033e` | Alice | 2026-12-10T10:18:50.627561+00:00 | 1000 | -500 | 1500 | 1 |
| `27dfe736-befc-455e-a831-18017d21820f` | step25 | 2026-12-10T10:48:23.244921+00:00 | 100 | 0 | 100 | 2 |
| `282bf21a-8a18-492a-8e15-aae10d568562` | step23 | 2026-12-10T10:49:35.594445+00:00 | 0 | -1000 | 1000 | 10 |
| `28f63011-e2a4-4390-9837-08928a323eb4` | step24 | 2026-12-10T10:17:00.221540+00:00 | 10 | 0 | 10 | 0 |
| `2915a6b2-ae07-4d08-ad86-6a7a917d4051` | step23 | 2026-12-10T10:17:17.508319+00:00 | 5000 | 0 | 5000 | 2 |
| `29fb1da6-04ad-4f4f-9cd5-95daa1280ab0` | step24 | 2026-12-10T10:48:39.670321+00:00 | 900 | -100 | 1000 | 1 |
| `2bc668cd-7a0b-4d64-aee3-230006b0b4e0` | step24 | 2026-12-10T10:48:39.712116+00:00 | 350 | 100 | 250 | 1 |
| `2c13d30e-aff3-49c8-988f-98741032e6d4` | step22 | 2026-12-10T10:17:02.544880+00:00 | -25 | -125 | 100 | 2 |
| `2c38cdc1-cde9-4e2c-946c-d458a6db0c11` | step25 | 2026-12-10T10:48:24.230633+00:00 | 100 | 0 | 100 | 2 |
| `2c49e897-9d53-442f-97f1-267f1f093b61` | step24 | 2026-12-10T09:59:29.539901+00:00 | 1100 | 100 | 1000 | 1 |
| `2d11ec47-a8c2-4890-a9dc-4d48f9a0070c` | step21 | 2026-12-10T09:29:52.644360+00:00 | 170 | 150 | 20 | 1 |
| `2dcd38d9-2f34-4162-bfdd-ccabea68f14b` | step23 | 2026-12-10T10:19:31.252494+00:00 | 0 | -1000 | 1000 | 10 |
| `2e345721-f74d-4d52-a491-b673d2350e3d` | step23 | 2026-12-10T10:17:11.901749+00:00 | 900 | -100 | 1000 | 100 |
| `2e5a7fda-3de1-418a-9536-d104cc16bdbe` | step21 | 2026-12-10T10:18:51.112918+00:00 | -50 | -150 | 100 | 1 |
| `2ecabc73-9f0c-4ddb-a3a1-0185496024ae` | Bob | 2026-12-10T07:59:39.845673+00:00 | 0 | 500 | -500 | 1 |
| `2f5b5245-d4b1-4fd8-b2a8-9c0f12488b93` | step22 | 2026-12-10T09:10:06.525245+00:00 | -25 | -125 | 100 | 2 |
| `30c28ab3-bde9-483f-8fda-bb53f401cb0d` | Bob | 2026-12-10T07:24:17.548006+00:00 | 0 | 500 | -500 | 1 |
| `318f8e73-412d-4ac5-9a07-17dc9924db5c` | step24 | 2026-12-10T10:02:02.462119+00:00 | 10 | 0 | 10 | 0 |
| `31934ba8-02b4-4415-98a3-17852668c2b9` | step21 | 2026-12-10T07:58:40.064741+00:00 | 170 | 150 | 20 | 1 |
| `31a24513-37f6-4803-ade0-cdd877b96889` | Bob | 2026-12-10T10:19:43.505296+00:00 | 0 | 500 | -500 | 1 |
| `32723104-662a-4bef-9392-be9069cbd79d` | Alice | 2026-12-10T09:30:23.051179+00:00 | 1000 | -500 | 1500 | 1 |
| `33077d5e-0c5e-4305-b510-18996725a3b3` | step24 | 2026-12-10T10:48:40.091477+00:00 | 1100 | 100 | 1000 | 1 |
| `337c36b6-0b81-4a1a-bd0b-22b58325c2c5` | step21 | 2026-12-10T09:29:52.606689+00:00 | -50 | -150 | 100 | 1 |
| `34aa3a31-31e6-4e64-b732-2f93533496ac` | step25 | 2026-12-10T10:48:46.469900+00:00 | 100 | 0 | 100 | 2 |
| `35551ac3-26b7-40dd-8817-834f0478ccba` | step22 | 2026-12-10T10:48:43.166188+00:00 | -25 | -125 | 100 | 2 |
| `35755494-c257-45db-943c-46a209ea7e62` | Alice | 2026-12-10T09:10:36.878402+00:00 | 1000 | -500 | 1500 | 1 |
| `365cdbc1-f76d-4c9e-aa05-cb11a47d7a88` | step22 | 2026-12-10T09:29:50.466169+00:00 | -25 | -125 | 100 | 2 |
| `37680088-221a-4c2c-8609-6eb616ff876a` | Alice | 2026-12-10T10:17:07.090678+00:00 | 1000 | -500 | 1500 | 1 |
| `3937970a-c67a-43b1-b702-fdefa183d7a4` | step24 | 2026-12-10T10:01:00.284744+00:00 | 800 | -200 | 1000 | 1 |
| `3d1b3ea1-ea32-4aee-8753-ccb9aa025e5b` | step21 | 2026-12-10T10:01:44.997562+00:00 | 170 | 150 | 20 | 1 |
| `3dc7e59d-a885-48fe-b49c-86681f113c79` | step23 | 2026-12-10T09:30:17.474678+00:00 | 0 | -1000 | 1000 | 10 |
| `3ddb3f37-b51e-4eb8-b1ad-a49328f6d05d` | step21 | 2026-12-10T09:12:02.151762+00:00 | 170 | 150 | 20 | 1 |
| `3e4dd100-8ad5-4e6b-9db1-ac4d53364921` | step24 | 2026-12-10T10:49:41.886806+00:00 | 990 | -10 | 1000 | 1 |
| `3e4f1fca-3bd9-4098-a2bf-9a2036c7ead1` | step25 | 2026-12-10T10:49:48.157372+00:00 | 40 | -60 | 100 | 1 |
| `3e8ee6db-91b2-432f-8720-56e09d31acb3` | step23 | 2026-12-10T10:17:17.712348+00:00 | 900 | -100 | 1000 | 100 |
| `3ee94ca7-10a2-46fa-a48e-de9586c8a30d` | Bob | 2026-12-10T06:51:53.915677+00:00 | 0 | 500 | -500 | 1 |
| `3f3250c6-dcf8-4faa-bb7f-7914259329e8` | step24 | 2026-12-10T10:01:39.438286+00:00 | 1100 | 100 | 1000 | 1 |
| `3fd1db57-5277-4ea4-a49e-4f69a9d1a9e3` | Alice | 2026-12-10T07:24:17.548006+00:00 | 1000 | -500 | 1500 | 1 |
| `402ad0b3-66dc-4e3e-a044-5f7b78b88d44` | step25 | 2026-12-10T10:18:49.202578+00:00 | 100 | 0 | 100 | 2 |
| `417ea1da-2615-4371-a992-80bbba10ff97` | step24 | 2026-12-10T09:59:31.519279+00:00 | 800 | -200 | 1000 | 1 |
| `41ff23e3-34a3-451d-b131-b3c8e8fad84d` | step23 | 2026-12-10T10:48:36.113213+00:00 | 900 | -100 | 1000 | 100 |
| `425bf14f-fa09-4050-a135-a6858b8da3c0` | Alice | 2026-12-10T10:48:25.338747+00:00 | 1000 | -500 | 1500 | 1 |
| `43255178-56a9-4118-abec-c1ef4ef1419a` | step24 | 2026-12-10T10:49:40.006577+00:00 | 350 | 100 | 250 | 1 |
| `4330a3d7-075c-44bd-8780-bc486ca96e77` | step24 | 2026-12-10T10:48:17.446178+00:00 | 10 | 0 | 10 | 0 |
| `44105e84-0aef-453c-b2e8-d2802961e4ed` | step23 | 2026-12-10T10:17:18.703090+00:00 | 10 | 0 | 10 | 0 |
| `4412f88d-1c5b-49bd-8cc6-78b1b7a60370` | step25 | 2026-12-10T10:17:04.832920+00:00 | 100 | 0 | 100 | 2 |
| `45b3285a-423c-42c1-91a4-bcbaa4a2feb8` | step21 | 2026-12-10T09:57:25.925076+00:00 | -50 | -150 | 100 | 1 |
| `45e2600d-ed9a-426f-aafe-3180420e54b4` | step23 | 2026-12-10T09:30:18.817368+00:00 | 10 | 0 | 10 | 0 |
| `462361c6-131b-481a-a698-e9eb59e239f6` | step21 | 2026-12-10T10:17:29.934313+00:00 | 170 | 150 | 20 | 1 |
| `46f91ea7-0a7b-4414-a03b-85730d0e9854` | step25 | 2026-12-10T10:49:47.961039+00:00 | 100 | 0 | 100 | 2 |
| `470ae6f6-ae37-4c55-a67a-fd9c053b7bab` | step23 | 2026-12-10T09:27:32.769495+00:00 | 5000 | 0 | 5000 | 2 |
| `486bc246-4935-4a8f-9c10-fa7bcdab54c4` | step24 | 2026-12-10T09:57:29.439863+00:00 | 1100 | 100 | 1000 | 1 |
| `497b42aa-67c3-4ff0-95d1-c40c4abc9bb6` | step23 | 2026-12-10T10:17:11.671598+00:00 | 5000 | 0 | 5000 | 2 |
| `49de11c9-a211-4f88-88fc-a1f4a886bbec` | step24 | 2026-12-10T10:18:44.832057+00:00 | 990 | -10 | 1000 | 1 |
| `4c432de6-81ea-40a7-828b-48a3aa95029c` | step24 | 2026-12-10T10:48:41.228462+00:00 | 75 | -25 | 100 | 1 |
| `4ce95e47-f457-4bba-b99e-329f59acdb5c` | step23 | 2026-12-10T09:30:17.697420+00:00 | 5000 | 0 | 5000 | 2 |
| `4d1ada82-bcae-49f9-84f3-d03840afa2ab` | Alice | 2026-12-10T06:51:53.915677+00:00 | 1000 | -500 | 1500 | 1 |
| `4d4dac3a-9dd9-4317-b3ae-7f4ab41e7448` | step24 | 2026-12-10T10:19:37.649316+00:00 | 990 | -10 | 1000 | 1 |
| `4ea6d951-f930-47d7-a9b6-24f394b1d2ff` | step23 | 2026-12-10T10:17:11.680082+00:00 | 5000 | 0 | 5000 | 2 |
| `532b6c85-bb96-43ec-8358-ea0ec77359d1` | step22 | 2026-12-10T10:18:46.269965+00:00 | -25 | -125 | 100 | 2 |
| `5433a039-92b6-4d64-b6d1-1ab96c2362b0` | step23 | 2026-12-10T10:19:33.333658+00:00 | 25 | 0 | 25 | 0 |
| `55f8ba9b-4166-4211-baef-01cdeb4e59b7` | step25 | 2026-12-10T10:19:41.346243+00:00 | 100 | 0 | 100 | 2 |
| `5646761f-4292-43d4-8ccb-9c99b9681777` | step21 | 2026-12-10T09:29:37.570669+00:00 | -50 | -150 | 100 | 1 |
| `56c7df7d-6c63-43c9-b4eb-485255d18269` | step23 | 2026-12-10T10:48:35.712135+00:00 | 0 | -1000 | 1000 | 10 |
| `5827e22f-4496-4c0f-8ce0-6ead6b3bf07a` | Alice | 2026-12-10T07:58:39.482154+00:00 | 1000 | -500 | 1500 | 1 |
| `5875119f-0655-48b5-ad4b-0baabbd8d50e` | Alice | 2026-12-10T07:59:39.845673+00:00 | 1000 | -500 | 1500 | 1 |
| `58c6f976-b384-4bc9-9540-4725c0801d88` | step25 | 2026-12-10T10:17:27.054001+00:00 | 100 | 0 | 100 | 2 |
| `59178603-73ea-453f-ac1c-5645a30a09ef` | step24 | 2026-12-10T10:02:01.041966+00:00 | 900 | -100 | 1000 | 1 |
| `59ccc3be-7d32-4606-b2b8-f1dff9f969cd` | step24 | 2026-12-10T10:18:45.190653+00:00 | 900 | -100 | 1000 | 1 |
| `5ad2a014-e81b-4792-b535-e931de1ebf31` | step23 | 2026-12-10T09:28:25.121202+00:00 | 5000 | 0 | 5000 | 2 |
| `5b5e42a2-ca93-4092-9a56-86462e92240e` | step25 | 2026-12-10T10:17:04.868785+00:00 | 20 | 0 | 20 | 2 |
| `5bb01fe6-49e2-486e-b199-598d698ff1c9` | step24 | 2026-12-10T10:17:21.289784+00:00 | 900 | -100 | 1000 | 1 |
| `5cc3412b-e858-43cb-ad4b-0c8f113d94e3` | step25 | 2026-12-10T10:49:48.642301+00:00 | 75 | -25 | 100 | 1 |
| `5cf01577-3983-4605-816a-e3db6e862513` | step25 | 2026-12-10T10:18:50.152619+00:00 | 75 | -25 | 100 | 1 |
| `5d858a5e-a61e-4efb-b824-025d22ebbe35` | step24 | 2026-12-10T10:18:44.013165+00:00 | 10 | 0 | 10 | 0 |
| `5df91ffc-83bd-4c26-917d-ba605dd82ff8` | step23 | 2026-12-10T09:29:46.958335+00:00 | 900 | -100 | 1000 | 100 |
| `5e01826e-30e1-48f8-af9f-87bfe3488462` | step24 | 2026-12-10T10:49:41.475854+00:00 | 75 | -25 | 100 | 1 |
| `5e84dad9-e18b-4946-b4c5-48d8f45f232c` | step25 | 2026-12-10T10:17:06.164340+00:00 | 40 | -60 | 100 | 1 |
| `5e9dc124-a2eb-4021-9c96-951378fbe0a9` | step24 | 2026-12-10T10:18:43.267813+00:00 | 1100 | 100 | 1000 | 1 |
| `5f614343-9018-4a3f-963d-09bbf21197e6` | Alice | 2026-12-10T07:24:30.523890+00:00 | 1000 | -500 | 1500 | 1 |
| `5fc04cad-4ef0-41c8-89b4-bfc6561afb45` | Bob | 2026-12-10T10:48:48.915329+00:00 | 0 | 500 | -500 | 1 |
| `6162c85e-4eaf-495b-9d45-dd84bcbe6845` | step25 | 2026-12-10T10:16:24.357322+00:00 | 40 | -60 | 100 | 1 |
| `61f5e5cc-a09e-45a0-93ff-386f956dafba` | step24 | 2026-12-10T09:59:29.952266+00:00 | 900 | -100 | 1000 | 1 |
| `62f5481d-3081-47bd-a636-b6b9344b4965` | step23 | 2026-12-10T09:29:24.148859+00:00 | 5000 | 0 | 5000 | 2 |
| `63a96b85-f2a8-422e-934a-7a9168d57254` | step23 | 2026-12-10T10:01:57.253583+00:00 | 5000 | 0 | 5000 | 2 |
| `63b9ea63-8f5c-4f58-b133-089d8702c7cb` | step23 | 2026-12-10T10:48:31.277915+00:00 | 10 | 0 | 10 | 0 |
| `63e6e5ad-64da-4ca3-b441-46912d0b75e0` | step24 | 2026-12-10T09:57:30.442173+00:00 | 990 | -10 | 1000 | 1 |
| `64280f47-ebfd-4f18-a2b7-f4849518cd11` | step23 | 2026-12-10T09:29:23.901053+00:00 | 0 | -1000 | 1000 | 10 |
| `64bcf842-7877-41ca-9e96-b99beb516fd3` | step24 | 2026-12-10T09:57:29.156450+00:00 | 350 | 100 | 250 | 1 |
| `66947e6c-5c20-492a-bc84-4212329f2e9b` | Alice | 2026-12-10T10:19:43.505296+00:00 | 1000 | -500 | 1500 | 1 |
| `66b14609-da91-4f52-869f-94c47002b438` | step25 | 2026-12-10T10:19:41.989703+00:00 | 100 | 0 | 100 | 2 |
| `674cc09d-a921-4c1d-b2d2-0068d121d161` | step25 | 2026-12-10T10:19:41.372200+00:00 | 20 | 0 | 20 | 2 |
| `682bfdb2-f639-4191-815b-18b76f1b4cd0` | step23 | 2026-12-10T09:28:26.242211+00:00 | 10 | 0 | 10 | 0 |
| `68b288f5-8788-49b2-be7d-01e3d418b976` | step25 | 2026-12-10T10:18:48.923237+00:00 | 100 | 0 | 100 | 2 |
| `69879298-edc5-4360-b477-8b6a30801204` | step24 | 2026-12-10T10:17:23.745794+00:00 | 900 | -100 | 1000 | 1 |
| `6a63816a-9bae-4e51-97d4-0aad55feb793` | step25 | 2026-12-10T10:16:23.790481+00:00 | 100 | 0 | 100 | 2 |
| `6b2a268c-86e4-4831-827e-d4618b70978d` | step25 | 2026-12-10T10:19:41.698424+00:00 | 100 | 0 | 100 | 2 |
| `6c394b35-578a-4f85-b97f-5fb7b3baf3a6` | step21 | 2026-12-10T10:19:44.071509+00:00 | 170 | 150 | 20 | 1 |
| `6d4a7466-3ab9-4db0-8280-9e3ef0eb696f` | step25 | 2026-12-10T10:48:24.429126+00:00 | 40 | -60 | 100 | 1 |
| `6d898d48-2843-4b8b-8323-0e9b32bf9114` | step21 | 2026-12-10T10:49:49.689489+00:00 | 170 | 150 | 20 | 1 |
| `6f322d5e-a8c8-4619-a21a-42999039ff67` | step23 | 2026-12-10T10:17:11.482622+00:00 | 0 | -1000 | 1000 | 10 |
| `6f81182e-c22f-4423-a07c-6635afa9b5f1` | step23 | 2026-12-10T10:18:40.630826+00:00 | 25 | 0 | 25 | 0 |
| `70318c6a-90f2-4989-8832-6b7c2ae60eb7` | step21 | 2026-12-10T09:30:23.590456+00:00 | 170 | 150 | 20 | 1 |
| `7036131d-eb38-43a5-8034-54ff67e6428a` | Bob | 2026-12-10T06:51:36.592224+00:00 | 0 | 500 | -500 | 1 |
| `703d39c2-05c4-4a0d-9c0e-44f0c168989a` | step22 | 2026-12-10T09:10:35.160435+00:00 | -25 | -125 | 100 | 2 |
| `70f0f372-2f04-45d8-a62a-5287f30970bd` | Bob | 2026-12-10T10:02:06.671794+00:00 | 0 | 500 | -500 | 1 |
| `712d3339-e1b0-43e5-b21f-f8ba7327107f` | step24 | 2026-12-10T09:59:31.088622+00:00 | 990 | -10 | 1000 | 1 |
| `71ad18b5-536b-445b-ab74-58f69c0ac077` | step24 | 2026-12-10T10:01:38.903127+00:00 | 900 | -100 | 1000 | 1 |
| `7241590d-c439-43bd-90e1-4145e664a5c6` | step22 | 2026-12-10T10:49:43.386501+00:00 | -25 | -125 | 100 | 2 |
| `72c51d50-8176-485e-a24b-a60b1f6afcc7` | step23 | 2026-12-10T10:19:31.444902+00:00 | 5000 | 0 | 5000 | 2 |
| `73663e6a-b0d9-4987-b605-c18b90d85ab3` | step24 | 2026-12-10T10:48:40.863444+00:00 | 10 | 0 | 10 | 0 |
| `7398d0e3-31a2-4759-9dd1-64b486174cc2` | step24 | 2026-12-10T10:02:03.744069+00:00 | 800 | -200 | 1000 | 1 |
| `73e259a8-1e4d-419f-8285-e9de2482719e` | step23 | 2026-12-10T10:18:38.770095+00:00 | 0 | -1000 | 1000 | 10 |
| `749b6370-8f42-4875-a253-a17d4f81bc41` | step25 | 2026-12-10T10:17:27.771796+00:00 | 100 | 0 | 100 | 2 |
| `75381926-b1d5-402a-8468-0c9b3f305d89` | step24 | 2026-12-10T10:19:36.755595+00:00 | 10 | 0 | 10 | 0 |
| `774e9567-3f55-4ab2-ba68-fc11536e0488` | step21 | 2026-12-10T09:59:25.753852+00:00 | -50 | -150 | 100 | 1 |
| `7946c6fb-fd85-4d3e-be8a-c999e718990d` | step23 | 2026-12-10T09:30:17.712957+00:00 | 5000 | 0 | 5000 | 2 |
| `79b689c1-3650-40e0-86d4-204312a1ec87` | step22 | 2026-12-10T09:11:59.868277+00:00 | -25 | -125 | 100 | 2 |
| `7b649308-fbb6-468e-ace2-30f41f7cf082` | step21 | 2026-12-10T09:29:37.594996+00:00 | 170 | 150 | 20 | 1 |
| `7b7a1061-72c3-4815-9b32-8e0c2d02162e` | step24 | 2026-12-10T10:02:03.349948+00:00 | 990 | -10 | 1000 | 1 |
| `7c754149-6c27-4735-84e1-0ab5bad16fc4` | step23 | 2026-12-10T09:28:26.634904+00:00 | 25 | 0 | 25 | 0 |
| `7c97cf78-9528-49ff-b562-4c687a541332` | Alice | 2026-12-10T09:29:37.087801+00:00 | 1000 | -500 | 1500 | 1 |
| `7d222de5-cda0-4f23-8ff7-43954050515b` | Bob | 2026-12-10T09:30:23.051179+00:00 | 0 | 500 | -500 | 1 |
| `7d283f3e-de61-4d24-81d6-81214ac232de` | step25 | 2026-12-10T10:49:46.892538+00:00 | 20 | 0 | 20 | 2 |
| `7e5d6f18-50c4-4488-9ae6-22121571d010` | step25 | 2026-12-10T10:49:46.563928+00:00 | 100 | 0 | 100 | 2 |
| `7e6c66d4-1123-4132-a7db-66c70d6e08c6` | step21 | 2026-12-10T09:57:25.961161+00:00 | 170 | 150 | 20 | 1 |
| `806923c3-5791-4099-8949-883d863c5f43` | step24 | 2026-12-10T10:02:02.025944+00:00 | 900 | -100 | 1000 | 1 |
| `80d1bd88-1e4b-4084-895e-61994bcc355e` | Bob | 2026-12-10T09:29:52.121653+00:00 | 0 | 500 | -500 | 1 |
| `8243ab5d-12f4-4b61-80f8-4b7cd8672907` | step24 | 2026-12-10T09:59:30.638014+00:00 | 75 | -25 | 100 | 1 |
| `827f0bda-616c-4329-86c0-a0963a39c13a` | step21 | 2026-12-10T09:12:02.102521+00:00 | -50 | -150 | 100 | 1 |
| `834571f0-863a-4270-bd2c-538fdf93ea01` | step25 | 2026-12-10T10:48:22.971188+00:00 | 100 | 0 | 100 | 2 |
| `84139d73-43ad-445b-9893-180ace1aaf2f` | Alice | 2026-12-10T10:02:06.671794+00:00 | 1000 | -500 | 1500 | 1 |
| `8495a313-41c9-4f8e-8dab-896e9779d846` | step25 | 2026-12-10T10:49:47.586437+00:00 | 100 | 0 | 100 | 2 |
| `84bcf756-bc27-4e14-9112-f32f44b8265b` | step23 | 2026-12-10T09:30:17.916434+00:00 | 900 | -100 | 1000 | 100 |
| `853cc9ab-9182-4345-af7c-2b4d41cc30d2` | step25 | 2026-12-10T10:48:24.899449+00:00 | 75 | -25 | 100 | 1 |
| `8546c61e-dfef-4c75-a06b-3770f3d7d161` | step24 | 2026-12-10T10:00:57.834787+00:00 | 350 | 100 | 250 | 1 |
| `859640b1-9ac2-4e0a-97a5-3218170ef12c` | step24 | 2026-12-10T10:00:59.803909+00:00 | 990 | -10 | 1000 | 1 |
| `85f6568a-17b5-4ba6-8fbb-054335818516` | step24 | 2026-12-10T10:17:01.468565+00:00 | 900 | -100 | 1000 | 1 |
| `862ac2b4-6967-4cc2-a295-928a058f18cc` | step23 | 2026-12-10T10:48:37.478862+00:00 | 25 | 0 | 25 | 0 |
| `87658145-ab57-469a-9ced-b16b6777d8c6` | step21 | 2026-12-10T10:17:07.654862+00:00 | 170 | 150 | 20 | 1 |
| `8767f3af-7c28-48c1-9e8a-4bcb535b70e7` | step25 | 2026-12-10T10:17:26.720535+00:00 | 100 | 0 | 100 | 2 |
| `885cf7dd-c304-4493-8a47-2d226c665bb1` | step25 | 2026-12-10T10:48:23.673538+00:00 | 100 | 0 | 100 | 2 |
| `88ea1cf7-f820-40da-84a1-9d27adc37cc3` | step24 | 2026-12-10T10:17:01.056358+00:00 | 990 | -10 | 1000 | 1 |
| `8aa8d612-fcf5-42c1-a52e-3785954dde15` | Bob | 2026-12-10T10:17:07.090678+00:00 | 0 | 500 | -500 | 1 |
| `8acd73e9-857f-4a77-be2d-3c07c185549f` | step23 | 2026-12-10T10:49:37.256657+00:00 | 10 | 0 | 10 | 0 |
| `8c18865d-0780-4c3c-b1a6-08be3b01bff8` | step23 | 2026-12-10T09:28:25.334888+00:00 | 900 | -100 | 1000 | 100 |
| `8cb980cb-bee7-42a0-b18c-552c78b0ed92` | step23 | 2026-12-10T10:48:35.928039+00:00 | 5000 | 0 | 5000 | 2 |
| `8d09a61c-a344-4c0d-88e0-e5ef95de2938` | step25 | 2026-12-10T10:17:27.456608+00:00 | 100 | 0 | 100 | 2 |
| `8f7841f5-e968-4162-9fbb-c2101f109b9b` | step23 | 2026-12-10T10:17:19.082829+00:00 | 25 | 0 | 25 | 0 |
| `8fdee018-6076-474a-b601-84b69ce32044` | step24 | 2026-12-10T10:00:57.792042+00:00 | 900 | -100 | 1000 | 1 |
| `900a290e-0f46-420a-be7a-3a3fb9e11f4d` | step25 | 2026-12-10T10:48:48.452230+00:00 | 75 | -25 | 100 | 1 |
| `930e2934-4ffa-4425-81e9-ac1b3317d68f` | step24 | 2026-12-10T09:57:30.709402+00:00 | 900 | -100 | 1000 | 1 |
| `93f35b27-121f-4d29-9077-263be6a3560e` | step22 | 2026-12-10T09:57:27.650865+00:00 | -25 | -125 | 100 | 2 |
| `959945d8-3061-4051-8cc4-d9c62fd677f7` | step24 | 2026-12-10T10:48:17.808847+00:00 | 75 | -25 | 100 | 1 |
| `95d1b527-c526-4757-b7ca-0a1f5448d885` | step24 | 2026-12-10T10:19:36.001824+00:00 | 1100 | 100 | 1000 | 1 |
| `98b2a3df-62da-43b4-a16f-ae234b447385` | Bob | 2026-12-10T10:01:44.471432+00:00 | 0 | 500 | -500 | 1 |
| `98b64041-7ad9-4b9e-8179-b83b2a564582` | step24 | 2026-12-10T10:02:01.568614+00:00 | 1100 | 100 | 1000 | 1 |
| `994c46fb-3399-4daf-a44b-c08db8601cce` | step24 | 2026-12-10T10:48:18.147898+00:00 | 990 | -10 | 1000 | 1 |
| `99e975cb-15ae-425a-986e-dc4229cf040a` | step25 | 2026-12-10T10:17:05.588583+00:00 | 100 | 0 | 100 | 2 |
| `9b28661a-2759-4a6d-8549-6582328725cd` | step24 | 2026-12-10T10:48:42.053994+00:00 | 900 | -100 | 1000 | 1 |
| `9c5264d1-e285-48d4-8d53-5ae55b584c99` | step25 | 2026-12-10T10:49:47.270213+00:00 | 100 | 0 | 100 | 2 |
| `9c54d9fa-f51c-47d0-999a-1faea990c2c5` | step23 | 2026-12-10T09:28:24.925415+00:00 | 0 | -1000 | 1000 | 10 |
| `9cfc918d-e70a-440f-bf42-5170ade3de97` | step23 | 2026-12-10T10:19:32.918733+00:00 | 10 | 0 | 10 | 0 |
| `9ed1b3da-8617-47ac-85ce-2afceb508dca` | Bob | 2026-12-10T09:11:16.554907+00:00 | 0 | 500 | -500 | 1 |
| `a160125c-46a5-4cdf-ad4c-1a267cd40981` | step21 | 2026-12-10T09:10:37.452965+00:00 | 170 | 150 | 20 | 1 |
| `a2236ca8-1267-4128-a4a6-a500135a78ed` | step23 | 2026-12-10T10:01:57.482292+00:00 | 900 | -100 | 1000 | 100 |
| `a3281f48-a4ed-49a9-b09b-7cad2c15f124` | step22 | 2026-12-10T09:30:21.356891+00:00 | -25 | -125 | 100 | 2 |
| `a457b37a-47a1-4103-95fc-92423140a48c` | step24 | 2026-12-10T10:48:41.685426+00:00 | 990 | -10 | 1000 | 1 |
| `a4a93856-8a00-406d-9ab2-69767612fbfb` | step24 | 2026-12-10T10:16:59.874987+00:00 | 900 | -100 | 1000 | 1 |
| `a5c04c9d-686f-4bb7-84e7-453572e4dcf4` | Alice | 2026-12-10T10:17:29.360552+00:00 | 1000 | -500 | 1500 | 1 |
| `a6a364b2-da1b-4de4-ba4f-a5f10dbdabd0` | step23 | 2026-12-10T10:01:56.969303+00:00 | 0 | -1000 | 1000 | 10 |
| `a72b16fe-769b-4322-863d-7bcce2f8151d` | step21 | 2026-12-10T07:59:40.444727+00:00 | 170 | 150 | 20 | 1 |
| `a7ea865d-1aea-44f8-be8e-961fdbdfb3b4` | step25 | 2026-12-10T10:17:28.354534+00:00 | 40 | -60 | 100 | 1 |
| `a9134af2-7671-4e11-bcb1-f6331229c76e` | step24 | 2026-12-10T10:48:16.727740+00:00 | 1100 | 100 | 1000 | 1 |
| `a9cf4eae-ae34-478c-a6f7-6b17530439da` | step23 | 2026-12-10T10:18:39.194685+00:00 | 900 | -100 | 1000 | 100 |
| `aa9b2f54-1bd8-447c-8f78-0c50b2b3e7c6` | step21 | 2026-12-10T10:01:44.970538+00:00 | -50 | -150 | 100 | 1 |
| `ab60d129-0426-41f6-94bd-9af1822a45c0` | step24 | 2026-12-10T10:17:00.595000+00:00 | 75 | -25 | 100 | 1 |
| `ab97d816-77d0-4733-8fc4-6fd76f3c1d70` | step24 | 2026-12-10T10:48:16.357512+00:00 | 350 | 100 | 250 | 1 |
| `ac75f364-a0c5-4dd3-967d-0a283aa4f7c9` | Alice | 2026-12-10T09:29:52.121653+00:00 | 1000 | -500 | 1500 | 1 |
| `ad2f2104-c613-459b-a3c2-d3a174a728a8` | step25 | 2026-12-10T10:16:23.522962+00:00 | 100 | 0 | 100 | 2 |
| `ae7833da-bdfa-496f-a36b-c04b6b4af08a` | step24 | 2026-12-10T09:59:29.054715+00:00 | 900 | -100 | 1000 | 1 |
| `b017f723-f49b-45ec-97d8-a960d7421a56` | step23 | 2026-12-10T10:49:35.815751+00:00 | 5000 | 0 | 5000 | 2 |
| `b0ac18d7-4cce-416a-a960-4905c7d25e5f` | step22 | 2026-12-10T10:01:42.746977+00:00 | -25 | -125 | 100 | 2 |
| `b15e2c06-24a1-4797-826d-2702ff8e2c3a` | Bob | 2026-12-10T09:29:37.087801+00:00 | 0 | 500 | -500 | 1 |
| `b65718e4-3273-4739-afa6-ecc92a3d8e17` | step25 | 2026-12-10T10:48:47.749450+00:00 | 100 | 0 | 100 | 2 |
| `b65b886d-605d-43d1-a094-0d746f9a1995` | step23 | 2026-12-10T10:17:17.292392+00:00 | 0 | -1000 | 1000 | 10 |
| `b886c5bc-d9ce-4239-8bec-0ba43fce8c96` | step22 | 2026-12-10T09:59:27.503661+00:00 | -25 | -125 | 100 | 2 |
| `b8e41e47-0868-49cb-8d69-260807748f5a` | step25 | 2026-12-10T10:17:05.297200+00:00 | 100 | 0 | 100 | 2 |
| `ba24e214-4875-4f6b-9740-d4606e610b6a` | Bob | 2026-12-10T07:58:39.482154+00:00 | 0 | 500 | -500 | 1 |
| `ba8be367-a71d-4c2f-a650-0137bfa4c048` | step23 | 2026-12-10T09:29:24.159712+00:00 | 5000 | 0 | 5000 | 2 |
| `bc298cdc-5da3-4470-9f02-56f1a11b7e87` | step23 | 2026-12-10T09:27:32.790487+00:00 | 5000 | 0 | 5000 | 2 |
| `bc8804b5-f8fb-412a-9221-86f8534fac6a` | Alice | 2026-12-10T09:11:16.554907+00:00 | 1000 | -500 | 1500 | 1 |
| `bd371030-8428-4950-9899-60f61b635b45` | step24 | 2026-12-10T10:00:58.223206+00:00 | 1100 | 100 | 1000 | 1 |
| `bd4da70b-aba1-4a3e-8a36-bbb2a356d32f` | step24 | 2026-12-10T10:49:41.164904+00:00 | 10 | 0 | 10 | 0 |
| `bd7f135c-67c0-4077-aa5d-aadd77e254e4` | Alice | 2026-12-10T07:44:00.877954+00:00 | 1000 | -500 | 1500 | 1 |
| `bd85c47b-9a21-4f5e-975a-918990f0584d` | Alice | 2026-12-10T06:51:36.592224+00:00 | 1000 | -500 | 1500 | 1 |
| `bdeba590-b7f7-476c-883f-96c97f3bfb23` | step25 | 2026-12-10T10:48:23.920471+00:00 | 100 | 0 | 100 | 2 |
| `be5ecfba-c70c-4212-b87c-53bdf7878e2a` | step23 | 2026-12-10T10:01:58.873921+00:00 | 25 | 0 | 25 | 0 |
| `c009bf34-6644-43c9-bda4-22f51e5878a3` | step23 | 2026-12-10T10:18:38.958980+00:00 | 5000 | 0 | 5000 | 2 |
| `c041ba2f-0615-4fdd-bfb3-5bab4d888cb5` | step25 | 2026-12-10T10:16:23.112181+00:00 | 20 | 0 | 20 | 2 |
| `c1385b9f-6703-4afd-ad1c-d04247477fb9` | step21 | 2026-12-10T10:49:49.636315+00:00 | -50 | -150 | 100 | 1 |
| `c21f9b1e-9570-4097-b0aa-cd833dcf6567` | step23 | 2026-12-10T10:48:35.919993+00:00 | 5000 | 0 | 5000 | 2 |
| `c2965aa8-39b1-4711-b5a9-1d4c0b8c2ae3` | step24 | 2026-12-10T09:59:30.355833+00:00 | 10 | 0 | 10 | 0 |
| `c29cb81f-6939-43e2-ac74-951f03fc35da` | step23 | 2026-12-10T10:17:13.308440+00:00 | 25 | 0 | 25 | 0 |
| `c35fc053-437a-45da-9261-1aff30ad5f8c` | step24 | 2026-12-10T10:49:40.784729+00:00 | 900 | -100 | 1000 | 1 |
| `c4d48cf8-9655-441c-984b-bfc8a3323c18` | step25 | 2026-12-10T10:18:48.235012+00:00 | 100 | 0 | 100 | 2 |
| `c5fad5be-0935-4761-9df8-35411bf25c19` | step24 | 2026-12-10T10:17:21.754122+00:00 | 1100 | 100 | 1000 | 1 |
| `c67fc13e-c0bf-4332-a251-bbc651f0a759` | step21 | 2026-12-10T10:19:44.021818+00:00 | -50 | -150 | 100 | 1 |
| `c70f4c7d-7160-476f-a902-175fce784fb5` | step24 | 2026-12-10T09:57:29.125031+00:00 | 900 | -100 | 1000 | 1 |
| `c7823438-33b4-499f-886a-152659a4d835` | step24 | 2026-12-10T10:02:02.844967+00:00 | 75 | -25 | 100 | 1 |
| `c7f79c90-b1cc-44e9-abe8-d027ddd260c0` | step23 | 2026-12-10T09:29:25.422166+00:00 | 10 | 0 | 10 | 0 |
| `c818518e-4890-4636-85d1-edb84a04da50` | step25 | 2026-12-10T10:16:23.069245+00:00 | 100 | 0 | 100 | 2 |
| `c9777a14-543a-4b5f-8a55-32b4d40d587d` | step21 | 2026-12-10T07:59:40.396374+00:00 | -50 | -150 | 100 | 1 |
| `c99a1bb7-a1a6-404e-a5a9-1491a29f3607` | Bob | 2026-12-10T09:12:01.628919+00:00 | 0 | 500 | -500 | 1 |
| `ca1206c8-5c6c-423e-8268-acbe8344f63f` | step24 | 2026-12-10T10:49:39.978473+00:00 | 900 | -100 | 1000 | 1 |
| `ca5d8a24-4223-45bb-8c20-50692020f9dd` | step25 | 2026-12-10T10:19:42.545208+00:00 | 40 | -60 | 100 | 1 |
| `ca7b28bd-5027-45ef-9b5e-22e989f36f78` | step23 | 2026-12-10T09:27:38.467047+00:00 | 25 | 0 | 25 | 0 |
| `cafd9ffe-995d-498f-bd26-4c3065f18458` | step24 | 2026-12-10T10:48:40.522178+00:00 | 900 | -100 | 1000 | 1 |
| `cbaf532c-647d-4a68-a8f3-8bce81994bd3` | Bob | 2026-12-10T10:48:25.338747+00:00 | 0 | 500 | -500 | 1 |
| `ccef1e6c-a5ef-409c-b093-9d11f8e2960c` | step21 | 2026-12-10T10:17:07.626248+00:00 | -50 | -150 | 100 | 1 |
| `cd47f14e-b234-44f1-acee-fa7ff7dd987e` | step25 | 2026-12-10T10:19:41.072278+00:00 | 100 | 0 | 100 | 2 |
| `cdb2aeaf-1623-4ac6-b467-4d3896b1b69e` | step24 | 2026-12-10T09:57:29.771358+00:00 | 10 | 0 | 10 | 0 |
| `d076006e-6074-431f-8eff-571aa2891f01` | step21 | 2026-12-10T10:48:25.954701+00:00 | 170 | 150 | 20 | 1 |
| `d0db9bb3-f3b1-40c0-879e-e8857f98078c` | step24 | 2026-12-10T10:17:22.138650+00:00 | 900 | -100 | 1000 | 1 |
| `d1242bb7-6066-4fd2-809e-3afcef2e6d01` | step24 | 2026-12-10T10:16:59.518666+00:00 | 1100 | 100 | 1000 | 1 |
| `d1562c95-e9b4-48b2-b21e-18c295e60ca3` | step23 | 2026-12-10T10:49:37.679553+00:00 | 25 | 0 | 25 | 0 |
| `d1ce6f5e-115f-4511-b7a8-beb773041190` | step24 | 2026-12-10T10:01:41.564548+00:00 | 800 | -200 | 1000 | 1 |
| `d2a1ee10-508e-47ba-88a8-40c69d93fadd` | step25 | 2026-12-10T10:48:47.939635+00:00 | 40 | -60 | 100 | 1 |
| `d2abe95f-bd5b-49ee-893d-ac0b2a947b83` | step23 | 2026-12-10T10:48:30.034684+00:00 | 5000 | 0 | 5000 | 2 |
| `d3cd7841-f97d-4efe-9883-11b912210031` | step23 | 2026-12-10T10:18:38.950969+00:00 | 5000 | 0 | 5000 | 2 |
| `d404b4cd-543a-4c55-960f-4c01b3192505` | step23 | 2026-12-10T10:01:57.262505+00:00 | 5000 | 0 | 5000 | 2 |
| `d659da71-1f6a-46c1-a028-f3a1343485b6` | step23 | 2026-12-10T09:29:24.429149+00:00 | 900 | -100 | 1000 | 100 |
| `d6f95051-a17a-4ce9-acfe-3e2d87932f8e` | step24 | 2026-12-10T10:19:35.519900+00:00 | 350 | 100 | 250 | 1 |
| `d7498392-a1a9-468c-b1e7-65f70edcbea0` | step22 | 2026-12-10T10:02:04.952800+00:00 | -25 | -125 | 100 | 2 |
| `d7bcfeaf-5011-4eae-b940-61dfb8282a9f` | step24 | 2026-12-10T10:19:35.484870+00:00 | 900 | -100 | 1000 | 1 |
| `d800f89f-58ec-4ead-aa3e-0ccce51786fd` | Bob | 2026-12-10T10:18:50.627561+00:00 | 0 | 500 | -500 | 1 |
| `d80c8b33-9d6a-4fe8-86e1-b41fdc4d5521` | step24 | 2026-12-10T10:01:38.941821+00:00 | 350 | 100 | 250 | 1 |
| `da7f774f-14cc-4d60-8d33-6e2d24d2b20e` | step23 | 2026-12-10T10:48:37.079505+00:00 | 10 | 0 | 10 | 0 |
| `db07c0cf-e9b2-4d6c-b79a-f1230c8d8a7e` | step25 | 2026-12-10T10:17:27.087918+00:00 | 20 | 0 | 20 | 2 |
| `db93d806-12cd-445e-9f31-033f1730e4f4` | step23 | 2026-12-10T10:49:36.001139+00:00 | 900 | -100 | 1000 | 100 |
| `dc44169f-3fd1-40ef-8f23-6396415cff71` | step23 | 2026-12-10T09:27:32.454685+00:00 | 0 | -1000 | 1000 | 10 |
| `dc592165-c5e8-4c1e-b87e-7a2351a91afc` | step23 | 2026-12-10T09:29:47.896497+00:00 | 10 | 0 | 10 | 0 |
| `dcb83bb8-bf13-4094-9765-ad7d8bb575cf` | step25 | 2026-12-10T10:18:48.529379+00:00 | 100 | 0 | 100 | 2 |
| `dcb9d9be-290e-41bb-a5f2-4f3dc73439f3` | step23 | 2026-12-10T09:29:46.757327+00:00 | 5000 | 0 | 5000 | 2 |
| `dd3f6d11-0136-437c-b150-34f220d9493c` | step23 | 2026-12-10T09:29:25.852148+00:00 | 25 | 0 | 25 | 0 |
| `de5f0c0b-ac0d-4f00-bbca-6a6f3548bd61` | step25 | 2026-12-10T10:48:46.817351+00:00 | 20 | 0 | 20 | 2 |
| `de73e1ca-2fd3-41be-8424-c0e3bf9da88d` | step24 | 2026-12-10T10:00:58.600904+00:00 | 900 | -100 | 1000 | 1 |
| `deb1fd0a-0fb6-41b1-86b0-72b981484a41` | step25 | 2026-12-10T10:18:48.568698+00:00 | 20 | 0 | 20 | 2 |
| `e1b1176d-b8a5-4a93-bbf0-6bdfea1aef29` | step25 | 2026-12-10T10:17:06.645444+00:00 | 75 | -25 | 100 | 1 |
| `e1b5586a-1e01-43e8-9730-88080438839c` | step25 | 2026-12-10T10:48:47.434858+00:00 | 100 | 0 | 100 | 2 |
| `e3856b88-ba54-458c-a258-112dac10eb02` | step23 | 2026-12-10T10:17:17.515194+00:00 | 5000 | 0 | 5000 | 2 |
| `e38972c7-5d1e-4b00-adb1-8efc66cb524d` | step24 | 2026-12-10T10:18:42.794808+00:00 | 900 | -100 | 1000 | 1 |
| `e4a1d440-2668-402b-8a21-7b7d7e2bf222` | step21 | 2026-12-10T07:58:40.016007+00:00 | -50 | -150 | 100 | 1 |
| `e54868d5-fcc7-4e82-be81-e138bfd43fd0` | step21 | 2026-12-10T10:17:29.885870+00:00 | -50 | -150 | 100 | 1 |
| `e6a40749-03a0-489d-8641-3ce586364835` | step24 | 2026-12-10T10:17:21.319963+00:00 | 350 | 100 | 250 | 1 |
| `e82a4009-6e00-4a4d-bf81-8721d96d812c` | step24 | 2026-12-10T10:02:01.071353+00:00 | 350 | 100 | 250 | 1 |
| `e864589b-315b-4221-818e-7d69302e5078` | step21 | 2026-12-10T10:48:25.919179+00:00 | -50 | -150 | 100 | 1 |
| `e9a4bb78-0942-4220-9d06-6e38f22f44c1` | step24 | 2026-12-10T10:19:36.414282+00:00 | 900 | -100 | 1000 | 1 |
| `e9e92165-de4c-4e21-a65b-55acf7d958ba` | step23 | 2026-12-10T09:27:38.088634+00:00 | 10 | 0 | 10 | 0 |
| `ea491ff4-b855-475c-8c02-064e0da956ce` | step23 | 2026-12-10T10:48:29.822853+00:00 | 0 | -1000 | 1000 | 10 |
| `ea95a989-d16f-40e3-b4ec-227f3ff871c0` | step24 | 2026-12-10T10:01:39.907671+00:00 | 900 | -100 | 1000 | 1 |
| `eac1e002-234a-4888-a009-eaf3c2cd7f5d` | step23 | 2026-12-10T10:01:58.449736+00:00 | 10 | 0 | 10 | 0 |
| `eb62fe4c-e893-43d5-a6e5-de3a290c0301` | step23 | 2026-12-10T09:28:25.114375+00:00 | 5000 | 0 | 5000 | 2 |
| `eb67eb53-cd43-4582-b76d-8ab432cfc389` | step21 | 2026-12-10T09:11:17.015686+00:00 | -50 | -150 | 100 | 1 |
| `ed3c44b4-b526-468e-814c-22eb442a66bb` | step24 | 2026-12-10T10:17:22.887153+00:00 | 75 | -25 | 100 | 1 |
| `ed45a239-78ae-477d-9bc3-ec98b5085c54` | Bob | 2026-12-10T10:17:29.360552+00:00 | 0 | 500 | -500 | 1 |
| `f0914580-dcb0-43a3-9aee-6a8b819afda0` | step23 | 2026-12-10T10:19:31.435639+00:00 | 5000 | 0 | 5000 | 2 |
| `f146d510-0b8d-48af-9b49-369e590277d9` | step21 | 2026-12-10T10:48:49.453112+00:00 | 170 | 150 | 20 | 1 |
| `f1a577e7-771a-4b29-9289-44e526023e2b` | step21 | 2026-12-10T10:02:07.179557+00:00 | -50 | -150 | 100 | 1 |
| `f1f194f6-e37f-4ce0-844c-5912af2e05d0` | step24 | 2026-12-10T10:18:43.635396+00:00 | 900 | -100 | 1000 | 1 |
| `f3d385aa-fa9b-43e7-ba4b-b642dd140885` | Alice | 2026-12-10T09:12:01.628919+00:00 | 1000 | -500 | 1500 | 1 |
| `f40a4c8b-e7e4-472a-85fc-87ede76fcb54` | step22 | 2026-12-10T09:11:14.506344+00:00 | -25 | -125 | 100 | 2 |
| `f6285ff6-95af-44c6-a880-27e7d9c13dd4` | step21 | 2026-12-10T10:02:07.205008+00:00 | 170 | 150 | 20 | 1 |
| `f6df8485-768b-4e7f-ba53-ff9ce1f044bc` | step25 | 2026-12-10T10:48:46.783722+00:00 | 100 | 0 | 100 | 2 |
| `f7f30fba-6e32-4688-8c82-b3e77465dcf2` | step23 | 2026-12-10T09:30:19.228202+00:00 | 25 | 0 | 25 | 0 |
| `f84865cd-c456-4c74-af9e-9220b35c2bc4` | step25 | 2026-12-10T10:18:49.749228+00:00 | 40 | -60 | 100 | 1 |
| `f8998e5d-c302-45d2-8051-e8cfd7dc164c` | step24 | 2026-12-10T10:49:42.296084+00:00 | 900 | -100 | 1000 | 1 |
| `f8a838f3-80df-4b63-afb4-a77f9e5c3c33` | Bob | 2026-12-10T07:24:30.523890+00:00 | 0 | 500 | -500 | 1 |
| `f8fe8866-7b9f-4dd5-b50e-5d1f08235874` | step25 | 2026-12-10T10:48:47.182914+00:00 | 100 | 0 | 100 | 2 |
| `f94ab669-a58f-432f-80ce-99be380c447b` | step23 | 2026-12-10T10:48:30.028015+00:00 | 5000 | 0 | 5000 | 2 |
| `fbc1619c-87f6-4324-a9c3-952f3ea63cb1` | step24 | 2026-12-10T10:00:59.352337+00:00 | 75 | -25 | 100 | 1 |
| `fc1fe3c2-d3ab-4c3a-a4d3-3eea23b768b5` | step25 | 2026-12-10T10:18:49.576306+00:00 | 100 | 0 | 100 | 2 |
| `fc413ac7-4ad9-4d95-8362-5b65861bf239` | step23 | 2026-12-10T09:29:46.763663+00:00 | 5000 | 0 | 5000 | 2 |
| `fcc16483-41ce-4420-9ed5-1f48c135d3b4` | step25 | 2026-12-10T10:19:42.341371+00:00 | 100 | 0 | 100 | 2 |
| `fe1dc57a-9e4a-43c5-952f-2586879cb67b` | step23 | 2026-12-10T09:27:37.197549+00:00 | 900 | -100 | 1000 | 100 |
| `ff8a38ce-0f54-4cbd-bc47-58037f911803` | step25 | 2026-12-10T10:48:23.286105+00:00 | 20 | 0 | 20 | 2 |
| `ffc46036-5a40-45e9-85e4-5c9220ea7645` | Bob | 2026-12-10T07:44:00.877954+00:00 | 0 | 500 | -500 | 1 |
