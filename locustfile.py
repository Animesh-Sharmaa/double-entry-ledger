"""Repeatable Locust scenarios for the ledger API (run by scripts/run_performance.py)."""

import json
import os
import random
import uuid

from locust import HttpUser, between, task


def _load_scenario() -> dict[str, object]:
    raw = os.environ.get("LEDGER_PERFORMANCE_SCENARIO", "{}")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise RuntimeError("LEDGER_PERFORMANCE_SCENARIO must contain a JSON object.")
    return value


class LedgerUser(HttpUser):
    """Shared API configuration and financially valid transfer helper."""

    abstract = True
    wait_time = between(0.01, 0.05)

    def on_start(self) -> None:
        scenario = _load_scenario()
        self.account_ids = [str(value) for value in scenario["account_ids"]]
        self.transaction_ids = [str(value) for value in scenario["transaction_ids"]]
        self.hot_account_id = str(scenario.get("hot_account_id", self.account_ids[0]))
        self.api_key = os.environ["LEDGER_PERFORMANCE_API_KEY"]

    def transfer(self, source_id: str, destination_id: str) -> None:
        with self.client.post(
            "/transfers",
            name="/transfers",
            headers={
                "X-API-Key": self.api_key,
                "Idempotency-Key": f"perf-{uuid.uuid4().hex}",
            },
            json={
                "source_account_id": source_id,
                "destination_account_id": destination_id,
                "amount_minor": 1,
            },
            catch_response=True,
        ) as response:
            if response.status_code != 201:
                response.failure(f"unexpected HTTP {response.status_code}")


class UniformTransferUser(LedgerUser):
    """Transfer across randomly selected account pairs."""

    @task
    def transfer_between_random_accounts(self) -> None:
        source, destination = random.sample(self.account_ids, 2)
        self.transfer(source, destination)


class HotAccountUser(LedgerUser):
    """Stress one source balance row with concurrent transfers."""

    @task
    def transfer_from_hot_account(self) -> None:
        destination = random.choice(
            [account_id for account_id in self.account_ids if account_id != self.hot_account_id]
        )
        self.transfer(self.hot_account_id, destination)


class MixedReadWriteUser(LedgerUser):
    """Run a 1:5 transfer/read mix over balances, history, and transactions."""

    @task(1)
    def transfer(self) -> None:
        source, destination = random.sample(self.account_ids, 2)
        super().transfer(source, destination)

    @task(3)
    def read_balance(self) -> None:
        account_id = random.choice(self.account_ids)
        self.client.get(
            f"/accounts/{account_id}/balance",
            name="/accounts/{account_id}/balance",
            headers={"X-API-Key": self.api_key},
        )

    @task(1)
    def read_account_history(self) -> None:
        account_id = random.choice(self.account_ids)
        self.client.get(
            f"/accounts/{account_id}/entries?limit=20",
            name="/accounts/{account_id}/entries",
            headers={"X-API-Key": self.api_key},
        )

    @task(1)
    def read_transaction(self) -> None:
        transaction_id = random.choice(self.transaction_ids)
        self.client.get(
            f"/transactions/{transaction_id}",
            name="/transactions/{transaction_id}",
            headers={"X-API-Key": self.api_key},
        )
