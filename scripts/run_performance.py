"""Run repeatable Locust workloads against isolated temporary PostgreSQL databases."""

from __future__ import annotations

import cProfile
import csv
import io
import json
import os
import pstats
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.db.transaction import transaction_scope
from app.services.accounts import AccountService
from app.services.ledger import LedgerMovementService, LedgerReadService
from app.services.transfers import TransferService
from tests.step30_fixtures import create_isolated_ledger

ROOT = Path(__file__).resolve().parents[1]
API_KEY = "Performance_API_Key_0123456789_abcdefghijklmnopqrstuvwxyz"
SCENARIOS = {
    "uniform": "UniformTransferUser",
    "hot": "HotAccountUser",
    "mixed": "MixedReadWriteUser",
}


def _port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _seed(pool: Any) -> tuple[list[str], list[str], str]:
    accounts = [
        AccountService(pool).create_account(
            name=f"step31-perf-{index}", currency="USD", overdraft_limit_minor=0
        )
        for index in range(16)
    ]
    movement_service = LedgerMovementService(pool)
    transaction_ids: list[str] = []
    for account in accounts:
        result = movement_service.deposit(
            account_id=account.id,
            amount_minor=1_000_000_000,
            description="synthetic performance-test opening funds",
        )
        transaction_ids.append(str(result.transaction.id))
    return [str(account.id) for account in accounts], transaction_ids, str(accounts[0].id)


def _wait_ready(host: str, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"API process exited early with status {process.returncode}.")
        try:
            with urllib.request.urlopen(f"{host}/ready", timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.25)
    raise TimeoutError("The isolated performance API did not become ready within 30 seconds.")


def _sample_pool_metrics(host: str, stop: threading.Event, maxima: dict[str, int]) -> None:
    pattern_values = {
        "used": 'ledger_db_pool_connections{state="used"}',
        "waiting": "ledger_db_pool_requests_waiting",
    }
    while not stop.is_set():
        request = urllib.request.Request(
            f"{host}/metrics", headers={"X-API-Key": API_KEY}, method="GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                body = response.read().decode()
            for key, prefix in pattern_values.items():
                for line in body.splitlines():
                    if line.startswith(prefix + " "):
                        maxima[key] = max(maxima.get(key, 0), int(float(line.rsplit(" ", 1)[1])))
        except (OSError, urllib.error.URLError):
            pass
        stop.wait(0.25)


def _seed_environment(
    database_url: str, max_pool: int, scenario: Mapping[str, object]
) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": database_url,
            "API_KEYS": f"performance={API_KEY}",
            "DB_POOL_MIN_SIZE": str(min(2, max_pool)),
            "DB_POOL_MAX_SIZE": str(max_pool),
            "RATE_LIMIT_REQUESTS": "1000000",
            "RATE_LIMIT_WINDOW_SECONDS": "60",
            "LEDGER_PERFORMANCE_API_KEY": API_KEY,
            "LEDGER_PERFORMANCE_SCENARIO": json.dumps(scenario),
        }
    )
    return env


def _locust_stats(path: Path) -> dict[str, float | int]:
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    aggregate = next((row for row in rows if row.get("Name") == "Aggregated"), None)
    if aggregate is None:
        raise RuntimeError(f"Locust did not produce aggregate statistics in {path}.")
    requests = int(aggregate["Request Count"])
    failures = int(aggregate["Failure Count"])
    return {
        "requests": requests,
        "failed_requests": failures,
        "error_rate_percent": (100.0 * failures / requests) if requests else 0.0,
        "requests_per_second": float(aggregate["Requests/s"]),
        "p50_ms": float(aggregate["50%"] or 0),
        "p95_ms": float(aggregate["95%"] or 0),
        "p99_ms": float(aggregate["99%"] or 0),
    }


def _run_workload(name: str, max_pool: int, duration: int, users: int) -> dict[str, object]:
    user_class = SCENARIOS[name]
    with create_isolated_ledger() as isolated:
        account_ids, transaction_ids, hot_account_id = _seed(isolated.pool)
        scenario = {
            "account_ids": account_ids,
            "transaction_ids": transaction_ids,
            "hot_account_id": hot_account_id,
        }
        env = _seed_environment(isolated.settings.database_url, max_pool, scenario)
        port = _port()
        host = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory(prefix="ledger-step31-") as temporary:
            output = Path(temporary) / "locust"
            api = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--no-access-log",
                ],
                cwd=ROOT,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            stop_sampler = threading.Event()
            sampler: threading.Thread | None = None
            try:
                _wait_ready(host, api)
                maxima: dict[str, int] = {}
                sampler = threading.Thread(
                    target=_sample_pool_metrics,
                    args=(host, stop_sampler, maxima),
                    daemon=True,
                )
                sampler.start()
                command = [
                    sys.executable,
                    "-m",
                    "locust",
                    "-f",
                    str(ROOT / "locustfile.py"),
                    "--headless",
                    "--only-summary",
                    "--host",
                    host,
                    "--users",
                    str(users),
                    "--spawn-rate",
                    str(users),
                    "--run-time",
                    f"{duration}s",
                    "--csv",
                    str(output),
                    "--exit-code-on-error",
                    "1",
                    user_class,
                ]
                completed = subprocess.run(
                    command,
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=duration + 90,
                    check=False,
                )
                stop_sampler.set()
                if sampler is not None:
                    sampler.join(timeout=3)
                if completed.returncode != 0:
                    raise RuntimeError(
                        "Locust workload failed.\n" + completed.stdout + completed.stderr
                    )
                csv_path = Path(f"{output}_stats.csv")
                result: dict[str, object] = {
                    "scenario": name,
                    "pool_max_size": max_pool,
                    "users": users,
                    "duration_seconds": duration,
                    **_locust_stats(csv_path),
                    "peak_pool_connections_used": maxima.get("used", 0),
                    "peak_pool_requests_waiting": maxima.get("waiting", 0),
                }
                return result
            finally:
                stop_sampler.set()
                if sampler is not None:
                    sampler.join(timeout=3)
                api.terminate()
                try:
                    api.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    api.kill()
                    api.wait(timeout=5)


def _profile_service(pool: Any, account_ids: list[str]) -> str:
    service = TransferService(pool)
    read_service = LedgerReadService(pool)
    account_service = AccountService(pool)
    source = uuid.UUID(account_ids[0])
    destination = uuid.UUID(account_ids[1])
    profiler = cProfile.Profile()

    def workload() -> None:
        for _ in range(100):
            transfer = service.transfer(
                source_account_id=source,
                destination_account_id=destination,
                amount_minor=1,
                description="isolated profiler workload",
            )
            read_service.get_transaction(transfer.transaction.id)
            account_service.get_balance(source)

    profiler.runcall(workload)
    stream = io.StringIO()
    pstats.Stats(profiler, stream=stream).strip_dirs().sort_stats("cumtime").print_stats(18)
    return stream.getvalue()


def _query_plans(pool: Any, account_ids: list[str], transaction_id: str) -> dict[str, object]:
    plans: dict[str, object] = {}
    queries = {
        "account_history": (
            """SELECT e.id, e.transaction_id, e.account_id, e.amount_minor, e.created_at,
                      a.currency, t.type AS transaction_type
               FROM entries AS e
               JOIN accounts AS a ON a.id = e.account_id
               JOIN transactions AS t ON t.id = e.transaction_id
               WHERE e.account_id = %s
               ORDER BY e.created_at DESC, e.id DESC LIMIT %s""",
            (account_ids[0], 20),
        ),
        "transaction_entries": (
            """SELECT e.id, e.transaction_id, e.account_id, e.amount_minor, e.created_at,
                      a.currency
               FROM entries AS e JOIN accounts AS a ON a.id = e.account_id
               WHERE e.transaction_id = %s ORDER BY e.id""",
            (transaction_id,),
        ),
        "ordered_balance_locks": (
            """SELECT account_id, balance_minor FROM account_balances
               WHERE account_id = ANY(%s) ORDER BY account_id FOR UPDATE""",
            (account_ids[:2],),
        ),
    }
    with transaction_scope(pool) as connection:
        for name, (query, parameters) in queries.items():
            cursor = connection.execute(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, parameters
            )
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError(f"EXPLAIN ANALYZE returned no plan for {name}.")
            plan = row[0][0]

            def summarize_nodes(node: dict[str, object]) -> list[dict[str, object]]:
                summary = [
                    {
                        key: node[key]
                        for key in (
                            "Node Type",
                            "Relation Name",
                            "Index Name",
                            "Actual Rows",
                            "Actual Total Time",
                        )
                        if key in node
                    }
                ]
                children = node.get("Plans", [])
                if isinstance(children, list):
                    for child in children:
                        if isinstance(child, dict):
                            summary.extend(summarize_nodes(child))
                return summary

            plans[name] = {
                "execution_time_ms": plan["Execution Time"],
                "planning_time_ms": plan["Planning Time"],
                "nodes": summarize_nodes(plan["Plan"]),
            }
    return plans


def main() -> None:
    duration = int(os.environ.get("LEDGER_PERF_DURATION_SECONDS", "15"))
    users = int(os.environ.get("LEDGER_PERF_USERS", "24"))
    results: list[dict[str, object]] = []
    for pool_size in (10, 20):
        for scenario in SCENARIOS:
            results.append(_run_workload(scenario, pool_size, duration, users))

    with create_isolated_ledger() as isolated:
        account_ids, transaction_ids, _ = _seed(isolated.pool)
        profile = _profile_service(isolated.pool, account_ids)
        plans = _query_plans(isolated.pool, account_ids, transaction_ids[0])

    report = {
        "workloads": results,
        "service_profile_top_cumulative": profile,
        "explain_analyze": plans,
    }
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
