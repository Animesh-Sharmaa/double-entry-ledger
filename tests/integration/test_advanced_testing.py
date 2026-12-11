"""Property, failure, restart, and mutation tests on a disposable PostgreSQL database."""

import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from typing import Any

import psycopg
import pytest
from app.db.pool import close_pool, create_pool
from app.db.repositories import (
    AccountBalance,
    AccountBalanceRepository,
    AccountRepository,
    EntryRepository,
    TransactionRepository,
)
from app.db.transaction import DatabaseUnavailableError, transaction_scope
from app.domain.entities import Account, Entry, Transaction
from app.domain.exceptions import InsufficientFundsError
from app.main import create_app
from app.services.idempotency import IdempotencyContext
from app.services.ledger import LedgerMovementService
from app.services.reversals import ReversalService
from app.services.transfers import TransferResult, TransferService
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from psycopg_pool import ConnectionPool

from tests.security_helpers import AUTH_HEADERS
from tests.step30_fixtures import IsolatedLedger, create_isolated_ledger


@pytest.fixture()
def isolated_ledger() -> Iterator[IsolatedLedger]:
    """Give each advanced test a fresh, migrated, disposable PostgreSQL database."""
    with create_isolated_ledger() as database:
        yield database


Action = tuple[str, int, int, int]


@st.composite
def _valid_action_sequences(draw: st.DrawFn) -> list[Action]:
    """Generate only valid customer movements and balance-safe original reversals."""
    overdrafts = [250, 250, 250, 100_000_000_000_000]
    balances = [250, 250, 250, -750]
    reversible: list[dict[int, int]] = []
    actions: list[Action] = []

    for _ in range(draw(st.integers(min_value=1, max_value=12))):
        kind = draw(st.sampled_from(("deposit", "withdrawal", "transfer", "reversal")))
        if kind == "deposit":
            account = draw(st.integers(min_value=0, max_value=2))
            amount = draw(st.integers(min_value=1, max_value=100))
            delta = {account: amount, 3: -amount}
            actions.append((kind, account, 0, amount))
        elif kind == "withdrawal":
            eligible = [index for index in range(3) if balances[index] + overdrafts[index] > 0]
            if not eligible:
                account = draw(st.integers(min_value=0, max_value=2))
                amount = draw(st.integers(min_value=1, max_value=100))
                delta = {account: amount, 3: -amount}
                actions.append(("deposit", account, 0, amount))
            else:
                account = draw(st.sampled_from(eligible))
                amount = draw(
                    st.integers(
                        min_value=1, max_value=min(100, balances[account] + overdrafts[account])
                    )
                )
                delta = {account: -amount, 3: amount}
                actions.append((kind, account, 0, amount))
        elif kind == "transfer":
            pairs = [
                (source, destination)
                for source in range(3)
                for destination in range(3)
                if source != destination and balances[source] + overdrafts[source] > 0
            ]
            if not pairs:
                account = draw(st.integers(min_value=0, max_value=2))
                amount = draw(st.integers(min_value=1, max_value=100))
                delta = {account: amount, 3: -amount}
                actions.append(("deposit", account, 0, amount))
            else:
                source, destination = draw(st.sampled_from(pairs))
                amount = draw(
                    st.integers(
                        min_value=1, max_value=min(100, balances[source] + overdrafts[source])
                    )
                )
                delta = {source: -amount, destination: amount}
                actions.append((kind, source, destination, amount))
        else:
            reversal_choices = [
                (index, original)
                for index, original in enumerate(reversible)
                if all(
                    balances[account] - change >= -overdrafts[account]
                    for account, change in original.items()
                )
            ]
            if reversal_choices:
                reversible_index, original = draw(st.sampled_from(reversal_choices))
                delta = {account: -change for account, change in original.items()}
                actions.append((kind, reversible_index, 0, 0))
                reversible.pop(reversible_index)
            else:
                account = draw(st.integers(min_value=0, max_value=2))
                amount = draw(st.integers(min_value=1, max_value=100))
                delta = {account: amount, 3: -amount}
                actions.append(("deposit", account, 0, amount))

        for account, change in delta.items():
            balances[account] += change
        if actions[-1][0] != "reversal":
            reversible.append(delta)

    return actions


def _create_account(
    pool: ConnectionPool[psycopg.Connection], *, name: str, overdraft: int = 250
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        name=f"{name}-{uuid.uuid4()}",
        currency="USD",
        overdraft_limit_minor=overdraft,
    )
    with transaction_scope(pool) as connection:
        AccountRepository.create(connection, account)
        assert AccountBalanceRepository.create_for_account(connection, account.id) is not None
    return account


def _database_invariants(pool: ConnectionPool[psycopg.Connection]) -> None:
    with transaction_scope(pool) as connection:
        balances = connection.execute(
            """
            SELECT balance.account_id, balance.balance_minor, balance.overdraft_limit_minor,
                   COALESCE(SUM(entry.amount_minor), 0)
            FROM account_balances AS balance
            LEFT JOIN entries AS entry ON entry.account_id = balance.account_id
            GROUP BY balance.account_id, balance.balance_minor, balance.overdraft_limit_minor
            """
        ).fetchall()
        transactions = connection.execute(
            """
            SELECT tx.id, COUNT(entry.id), COALESCE(SUM(entry.amount_minor), 0)
            FROM transactions AS tx
            LEFT JOIN entries AS entry ON entry.transaction_id = tx.id
            GROUP BY tx.id
            """
        ).fetchall()
    assert all(stored == total for _, stored, _, total in balances)
    assert all(stored >= -limit for _, stored, limit, _ in balances)
    assert all(count >= 2 and total == 0 for _, count, total in transactions)


def _financial_snapshot(
    isolated: IsolatedLedger,
    account_ids: tuple[uuid.UUID, ...],
    key: str,
) -> tuple[object, ...]:
    with psycopg.connect(isolated.admin_dsn) as connection:
        balances = connection.execute(
            "SELECT account_id, balance_minor FROM account_balances "
            "WHERE account_id = ANY(%s) OR account_id IN "
            "(SELECT id FROM accounts WHERE is_system = TRUE) ORDER BY account_id",
            (list(account_ids),),
        ).fetchall()
        totals = connection.execute(
            "SELECT (SELECT COUNT(*) FROM transactions), (SELECT COUNT(*) FROM entries), "
            "(SELECT COUNT(*) FROM idempotency_keys WHERE client_id = %s AND key = %s)",
            ("step30", key),
        ).fetchone()
    return tuple(balances), totals


@hypothesis_settings(
    max_examples=15,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=(HealthCheck.too_slow, HealthCheck.function_scoped_fixture),
)
@given(actions=_valid_action_sequences())
def test_random_valid_financial_sequences_preserve_ledger_invariants(
    isolated_ledger: IsolatedLedger, actions: list[Action]
) -> None:
    """Real PostgreSQL sequences preserve zero-sum, balances, and overdraft limits."""
    pool = isolated_ledger.pool
    customers = tuple(_create_account(pool, name=f"step30-property-{i}") for i in range(3))
    movement_service = LedgerMovementService(pool)
    transfer_service = TransferService(pool)
    reversal_service = ReversalService(pool)
    balances = [250, 250, 250]
    reversible: list[tuple[uuid.UUID, dict[int, int]]] = []

    for account in customers:
        movement_service.deposit(account_id=account.id, amount_minor=250)

    for kind, first, second, amount in actions:
        if kind == "deposit":
            movement_result = movement_service.deposit(
                account_id=customers[first].id, amount_minor=amount
            )
            balances[first] += amount
            reversible.append((movement_result.transaction.id, {first: amount}))
        elif kind == "withdrawal":
            movement_result = movement_service.withdraw(
                account_id=customers[first].id, amount_minor=amount
            )
            balances[first] -= amount
            reversible.append((movement_result.transaction.id, {first: -amount}))
        elif kind == "transfer":
            transfer_result = transfer_service.transfer(
                source_account_id=customers[first].id,
                destination_account_id=customers[second].id,
                amount_minor=amount,
            )
            balances[first] -= amount
            balances[second] += amount
            reversible.append((transfer_result.transaction.id, {first: -amount, second: amount}))
        else:
            transaction_id, original_delta = reversible.pop(first)
            reversal = reversal_service.reverse(transaction_id=transaction_id)
            assert reversal.reverses_transaction_id == transaction_id
            for account_index, change in original_delta.items():
                balances[account_index] -= change
        assert all(value >= -250 for value in balances)

    with transaction_scope(pool) as connection:
        stored_balances = connection.execute(
            "SELECT account_id, balance_minor FROM account_balances " "WHERE account_id = ANY(%s)",
            ([account.id for account in customers],),
        ).fetchall()
    assert {account_id: value for account_id, value in stored_balances} == {
        account.id: balances[index] for index, account in enumerate(customers)
    }
    _database_invariants(pool)

    failed_account = customers[0]
    invalid_amount = balances[0] + 250 + 1
    before = _financial_snapshot(isolated_ledger, (failed_account.id,), "no-partial-write")
    with pytest.raises(InsufficientFundsError):
        movement_service.withdraw(account_id=failed_account.id, amount_minor=invalid_amount)
    after = _financial_snapshot(isolated_ledger, (failed_account.id,), "no-partial-write")
    assert after == before


def _idempotency_context(key: str) -> IdempotencyContext[TransferResult]:
    return IdempotencyContext(
        key=key,
        request_hash="step30-advanced-failure-injection",
        client_id="step30",
        response_factory=lambda result: {"id": str(result.transaction.id)},
    )


def _inject_transfer_failure(
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if stage == "claim":
        from app.services.idempotency import claim_idempotency_response

        def fail_claim(
            connection: psycopg.Connection, context: IdempotencyContext[TransferResult]
        ) -> Any:
            claim_idempotency_response(connection, context)
            raise RuntimeError("injected failure after idempotency claim")

        monkeypatch.setattr("app.services.transfers.claim_idempotency_response", fail_claim)
    elif stage == "transaction":
        original_create_transaction = TransactionRepository.create

        def fail_transaction(
            connection: psycopg.Connection, transaction: Transaction
        ) -> Transaction:
            original_create_transaction(connection, transaction)
            raise RuntimeError("injected failure after transaction insert")

        monkeypatch.setattr(TransactionRepository, "create", staticmethod(fail_transaction))
    elif stage == "entries":
        original_create_entries = EntryRepository.create_many

        def fail_entries(connection: psycopg.Connection, entries: Any) -> tuple[Entry, ...]:
            original_create_entries(connection, entries)
            raise RuntimeError("injected failure after entry inserts")

        monkeypatch.setattr(EntryRepository, "create_many", staticmethod(fail_entries))
    elif stage in {"balance_first", "balance_second"}:
        original_update_balance = AccountBalanceRepository.update_balance
        calls = 0
        failure_call = 1 if stage == "balance_first" else 2

        def fail_balance_update(
            connection: psycopg.Connection, account_id: uuid.UUID, amount: int
        ) -> AccountBalance | None:
            nonlocal calls
            value = original_update_balance(connection, account_id, amount)
            calls += 1
            if calls == failure_call:
                raise RuntimeError(f"injected failure after {stage} update")
            return value

        monkeypatch.setattr(
            AccountBalanceRepository, "update_balance", staticmethod(fail_balance_update)
        )
    elif stage == "response_factory":
        return
    elif stage == "stored_response":
        from app.services.idempotency import store_idempotency_response

        def fail_store_response(
            connection: psycopg.Connection,
            context: IdempotencyContext[TransferResult],
            response: Any,
        ) -> Any:
            store_idempotency_response(connection, context, response)
            raise RuntimeError("injected failure after response storage")

        monkeypatch.setattr(
            "app.services.transfers.store_idempotency_response", fail_store_response
        )
    elif stage == "transaction_reload":
        original_get_transaction = TransactionRepository.get_by_id

        def fail_transaction_reload(
            connection: psycopg.Connection, transaction_id: uuid.UUID
        ) -> Transaction | None:
            original_get_transaction(connection, transaction_id)
            raise RuntimeError("injected failure after transaction reload")

        monkeypatch.setattr(
            TransactionRepository, "get_by_id", staticmethod(fail_transaction_reload)
        )
    else:
        raise AssertionError(f"Unknown failure stage: {stage}")


def test_failure_injection_rolls_back_every_transfer_stage(
    isolated_ledger: IsolatedLedger,
) -> None:
    """A failure after each persistence stage leaves no financial or idempotency writes."""
    stages = (
        "claim",
        "transaction",
        "entries",
        "balance_first",
        "balance_second",
        "transaction_reload",
        "response_factory",
        "stored_response",
    )
    service = TransferService(isolated_ledger.pool)
    for stage in stages:
        source = _create_account(isolated_ledger.pool, name=f"failure-source-{stage}")
        destination = _create_account(isolated_ledger.pool, name=f"failure-destination-{stage}")
        LedgerMovementService(isolated_ledger.pool).deposit(account_id=source.id, amount_minor=100)
        key = f"{stage}-{uuid.uuid4()}"
        before = _financial_snapshot(isolated_ledger, (source.id, destination.id), key)
        context = _idempotency_context(key)
        if stage == "response_factory":
            context = IdempotencyContext(
                key=key,
                request_hash=context.request_hash,
                client_id=context.client_id,
                response_factory=lambda _result: (_ for _ in ()).throw(
                    RuntimeError("injected response serialization failure")
                ),
            )
        with pytest.MonkeyPatch.context() as patch:
            _inject_transfer_failure(stage, patch)
            with pytest.raises(RuntimeError, match="injected"):
                service.transfer_idempotent(
                    source_account_id=source.id,
                    destination_account_id=destination.id,
                    amount_minor=40,
                    description=f"failure-{stage}",
                    idempotency=context,
                )
        after = _financial_snapshot(isolated_ledger, (source.id, destination.id), key)
        assert after == before


def test_backend_termination_rolls_back_inflight_transfer_and_restart_recovers(
    isolated_ledger: IsolatedLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kill the DB backend just before commit, then reconnect and read a committed transfer."""
    pool = isolated_ledger.pool
    source = _create_account(pool, name="crash-source")
    destination = _create_account(pool, name="crash-destination")
    LedgerMovementService(pool).deposit(account_id=source.id, amount_minor=200)
    before = _financial_snapshot(isolated_ledger, (source.id, destination.id), "no-key")
    reloaded = Event()
    resume = Event()
    backend_pid: list[int] = []
    original_get_transaction = TransactionRepository.get_by_id

    def pause_before_commit(
        connection: psycopg.Connection, transaction_id: uuid.UUID
    ) -> Transaction | None:
        transaction = original_get_transaction(connection, transaction_id)
        backend_pid.append(connection.info.backend_pid)
        reloaded.set()
        if not resume.wait(timeout=10.0):
            raise TimeoutError("test did not release the transaction before timeout")
        return transaction

    monkeypatch.setattr(TransactionRepository, "get_by_id", staticmethod(pause_before_commit))

    def interrupted_transfer() -> BaseException | None:
        try:
            TransferService(pool).transfer(
                source_account_id=source.id,
                destination_account_id=destination.id,
                amount_minor=75,
            )
        except BaseException as exc:
            return exc
        return None

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(interrupted_transfer)
        assert reloaded.wait(timeout=10.0)
        assert backend_pid
        with psycopg.connect(isolated_ledger.admin_dsn, autocommit=True) as admin:
            terminated = admin.execute(
                "SELECT pg_terminate_backend(%s)", (backend_pid[0],)
            ).fetchone()
        assert terminated == (True,)
        resume.set()
        failure = future.result(timeout=10.0)
    assert isinstance(failure, DatabaseUnavailableError)
    monkeypatch.setattr(TransactionRepository, "get_by_id", staticmethod(original_get_transaction))
    assert _financial_snapshot(isolated_ledger, (source.id, destination.id), "no-key") == before

    close_pool(pool)
    recovered_pool = create_pool(isolated_ledger.settings)
    recovered_pool.open(wait=True, timeout=10.0)
    try:
        committed = TransferService(recovered_pool).transfer(
            source_account_id=source.id,
            destination_account_id=destination.id,
            amount_minor=20,
        )
        committed_id = committed.transaction.id
    finally:
        close_pool(recovered_pool)

    with TestClient(create_app(isolated_ledger.settings), headers=AUTH_HEADERS) as restarted:
        response = restarted.get(f"/transactions/{committed_id}")
    assert response.status_code == 200
    assert response.json()["id"] == str(committed_id)
    verify_pool = create_pool(isolated_ledger.settings)
    verify_pool.open(wait=True, timeout=10.0)
    try:
        _database_invariants(verify_pool)
    finally:
        close_pool(verify_pool)


def test_disabling_balance_locks_makes_concurrency_invariant_fail(
    isolated_ledger: IsolatedLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two stale unlocked withdrawals reproduce a lost update detected by the ledger check."""
    from tests.concurrency.test_concurrent_operations import _assert_ledger_consistency

    pool = isolated_ledger.pool
    account = _create_account(pool, name="unlocked-negative-proof", overdraft=0)
    LedgerMovementService(pool).deposit(account_id=account.id, amount_minor=100)
    both_read = Barrier(2)

    def unlocked_read(
        connection: psycopg.Connection, account_ids: Any
    ) -> tuple[AccountBalance, ...]:
        rows = tuple(
            balance
            for account_id in sorted(set(account_ids), key=lambda value: value.int)
            if (balance := AccountBalanceRepository.get_by_account_id(connection, account_id))
            is not None
        )
        both_read.wait(timeout=10.0)
        return rows

    monkeypatch.setattr(
        AccountBalanceRepository, "lock_by_account_ids", staticmethod(unlocked_read)
    )

    def withdraw() -> uuid.UUID:
        return (
            LedgerMovementService(pool)
            .withdraw(account_id=account.id, amount_minor=60)
            .transaction.id
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        transaction_ids = tuple(executor.map(lambda _: withdraw(), range(2)))
    assert len(set(transaction_ids)) == 2
    with transaction_scope(pool) as connection:
        result = connection.execute(
            """
            SELECT balance.balance_minor, COALESCE(SUM(entry.amount_minor), 0)
            FROM account_balances AS balance
            LEFT JOIN entries AS entry ON entry.account_id = balance.account_id
            WHERE balance.account_id = %s
            GROUP BY balance.balance_minor
            """,
            (account.id,),
        ).fetchone()
    assert result == (40, -20)
    with pytest.raises(AssertionError):
        _assert_ledger_consistency(pool, (account.id,))


def test_removing_overdraft_constraint_makes_integrity_assertion_fail(
    isolated_ledger: IsolatedLedger,
) -> None:
    """The existing overdraft assertion fails if its CHECK is absent in this disposable DB."""
    from tests.integration.test_schema_constraints import _balance_update_is_rejected

    account = _create_account(isolated_ledger.pool, name="constraint-negative-proof", overdraft=0)
    with psycopg.connect(isolated_ledger.admin_dsn, autocommit=True) as admin:
        admin.execute(
            "ALTER TABLE account_balances DROP CONSTRAINT chk_account_balances_no_overdraft"
        )

    with psycopg.connect(isolated_ledger.settings.database_url) as runtime:
        assert not _balance_update_is_rejected(runtime, account.id, -1)
        with pytest.raises(AssertionError):
            assert _balance_update_is_rejected(runtime, account.id, -1)
    with transaction_scope(isolated_ledger.pool) as connection:
        row = AccountBalanceRepository.get_by_account_id(connection, account.id)
    assert row is not None and row.balance_minor == -1
