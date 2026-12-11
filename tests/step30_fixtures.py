"""Disposable PostgreSQL database fixture support for Step 30 experiments."""

import os
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg
from app.config import Settings
from app.db.pool import close_pool, create_pool
from psycopg import sql
from psycopg_pool import ConnectionPool
from sqlalchemy.engine import make_url

_TEMP_DATABASE_PREFIX = "ledger_step30_"


@dataclass(frozen=True, slots=True)
class IsolatedLedger:
    """A migrated disposable database and its runtime pool."""

    settings: Settings
    pool: ConnectionPool[psycopg.Connection]
    admin_dsn: str
    database_name: str


def _database_url(base_url: str, database_name: str) -> str:
    return make_url(base_url).set(database=database_name).render_as_string(hide_password=False)


@contextmanager
def create_isolated_ledger() -> Iterator[IsolatedLedger]:
    """Create, migrate to 0003, and remove a unique database for advanced tests.

    Revision 0004 alters a cluster-wide login role, so these disposable databases stop at
    revision 0003 and reuse the already-provisioned runtime role without changing its password.
    """
    base = Settings()
    database_name = f"{_TEMP_DATABASE_PREFIX}{uuid.uuid4().hex}"
    if not re.fullmatch(r"ledger_step30_[0-9a-f]{32}", database_name):
        raise RuntimeError("Refusing to create a database outside the Step 30 temporary prefix.")

    with psycopg.connect(base.migration_database_url, autocommit=True) as admin:
        capabilities = admin.execute(
            """
            SELECT role.rolcreatedb,
                   EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_app'),
                   EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_runtime'),
                   pg_has_role('ledger_runtime', 'ledger_app', 'member')
            FROM pg_roles AS role
            WHERE role.rolname = current_user
            """
        ).fetchone()
        if capabilities is None or not all(capabilities):
            raise RuntimeError(
                "Step 30 needs CREATEDB and the existing ledger_app and ledger_runtime roles."
            )
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))

    isolated_migration_url = _database_url(base.migration_database_url, database_name)
    isolated_runtime_url = _database_url(base.database_url, database_name)
    subprocess_env = os.environ.copy()
    subprocess_env["MIGRATION_DATABASE_URL"] = isolated_migration_url
    subprocess_env["DATABASE_URL"] = isolated_runtime_url
    root = Path(__file__).resolve().parents[1]
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "0003_idempotency_retention"],
        cwd=root,
        env=subprocess_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if migrated.returncode != 0:
        with psycopg.connect(base.migration_database_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))
        raise RuntimeError(
            "Disposable Step 30 database migration failed: " f"{migrated.stdout}\n{migrated.stderr}"
        )

    # Apply the database-local portion of revision 0004 without touching cluster roles.
    with psycopg.connect(isolated_migration_url, autocommit=True) as admin:
        admin.execute("GRANT DELETE ON idempotency_keys TO ledger_app")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

    settings = base.model_copy(update={"database_url": isolated_runtime_url})
    pool = create_pool(settings)
    try:
        pool.open(wait=True, timeout=10.0)
        with pool.connection(timeout=5.0) as connection:
            assert connection.execute("SELECT 1").fetchone() == (1,)
        yield IsolatedLedger(settings, pool, isolated_migration_url, database_name)
    finally:
        close_pool(pool)
        with psycopg.connect(base.migration_database_url, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (database_name,),
            )
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))
