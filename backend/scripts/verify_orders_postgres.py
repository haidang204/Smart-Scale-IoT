"""Restore an existing backup into a NEW database; never migrate production.

Run from backend: python -B -m scripts.verify_orders_postgres
Requires PostgreSQL client tools and CREATEDB on the configured role.
Retains the independent test database for inspection. No credentials are printed.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.core.config import get_settings


def snapshot(engine, original_ids=None):
    result = {}
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        for table in ("admins", "products", "transactions"):
            # Names are constant, IDs originate only from a prior database read.
            rows = connection.execute(text(f"SELECT id, row_to_json(t)::text FROM {table} t ORDER BY id")).all()
            if original_ids is not None:
                rows = [row for row in rows if row[0] in original_ids[table]]
            result[table] = {"ids": [row[0] for row in rows], "count": len(rows),
                             "sha256": hashlib.sha256(json.dumps([row[1] for row in rows]).encode()).hexdigest()}
        result["revision"] = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    return result


def main():
    backend = Path(__file__).resolve().parents[1]
    source_url = make_url(get_settings().database_url)
    assert source_url.get_backend_name() == "postgresql"
    source = create_engine(source_url, connect_args={"connect_timeout": 5})
    before = snapshot(source)
    print("Production read-only baseline:", json.dumps({key: value if key == "revision" else {k: v for k, v in value.items() if k != "ids"} for key, value in before.items()}), flush=True)
    name = "smart_scale_orders_test_" + uuid4().hex[:12]
    assert name != source_url.database and name.startswith("smart_scale_orders_test_")
    maintenance = create_engine(source_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    maintenance.dispose()
    print("Independent test database:", name, flush=True)
    target_url = source_url.set(database=name)
    target = create_engine(target_url)
    backup = backend.parent / "backups" / "smart_scale_20261109_173319.dump"
    assert backup.is_file()
    env = {**os.environ, "PGHOST": source_url.host or "localhost", "PGPORT": str(source_url.port or 5432),
           "PGUSER": source_url.username or "postgres", "PGPASSWORD": source_url.password or ""}
    restore = Path("C:/Program Files/PostgreSQL/18/bin/pg_restore.exe")
    restored = subprocess.run([str(restore), "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges", "-d", name, str(backup)], env=env, capture_output=True)
    if restored.returncode:
        raise RuntimeError("Restore failed; independent test database retained; no production writes")
    os.environ["DATABASE_URL"] = target_url.render_as_string(hide_password=False)
    get_settings.cache_clear()
    config = Config(str(backend / "alembic.ini"))
    command.upgrade(config, "0005_confirmed_transactions")
    restored_before = snapshot(target)
    command.upgrade(config, "0006_multi_product_orders")
    restored_after = snapshot(target)
    assert all(restored_after[key] == restored_before[key] for key in ("admins", "products", "transactions"))
    assert restored_after["transactions"]["count"] == 97
    command.check(config)
    print("PASS: backup restore, 0005 -> 0006, 97 legacy rows and all product/admin values unchanged, metadata check", flush=True)
    test_env = {**os.environ, "TEST_ORDER_DATABASE_URL": os.environ["DATABASE_URL"],
                "DEVICE_API_KEY": "order-postgres-test-key", "JWT_SECRET_KEY": "order-postgres-test-secret-at-least-32-chars"}
    subprocess.run([sys.executable, "-B", "-m", "pytest", "tests/test_orders.py", "-q", "-p", "no:cacheprovider"],
                   cwd=backend, env=test_env, check=True, timeout=180)
    ids = {key: set(restored_before[key]["ids"]) for key in ("admins", "products", "transactions")}
    after_http = snapshot(target, ids)
    assert all(after_http[key] == restored_before[key] for key in ids)
    try:
        command.downgrade(config, "0005_confirmed_transactions")
    except RuntimeError as exc:
        assert "Orders exist" in str(exc)
    else:
        raise AssertionError("Downgrade must refuse to delete accepted orders")
    assert snapshot(target)["revision"] == "0006_multi_product_orders"
    # Only newly created test tables in the explicitly guarded independent DB.
    assert target.url.database == name and name.startswith("smart_scale_orders_test_")
    with target.begin() as connection:
        connection.execute(text("DELETE FROM order_items"))
        connection.execute(text("DELETE FROM orders"))
    command.downgrade(config, "0005_confirmed_transactions")
    command.upgrade(config, "0006_multi_product_orders")
    command.check(config)
    assert snapshot(source) == before, "Production changed; inspect other concurrent activity"
    target.dispose(); source.dispose()
    print("PASS: concurrent HTTP retry/conflict, populated downgrade guard, empty downgrade/upgrade, production full row hashes and revision unchanged", flush=True)
    print("Test database retained:", name)


if __name__ == "__main__":
    main()
