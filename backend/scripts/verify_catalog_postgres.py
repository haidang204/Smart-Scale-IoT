"""Restore into a NEW PostgreSQL test DB; production is read-only throughout.

Retains the test DB for inspection. Requires CREATEDB and pg_restore 18.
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
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.core.config import get_settings

TABLES = ("admins", "products", "transactions", "orders", "order_items")


def snapshot(engine, original_ids=None):
    result = {}
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        available = set(inspect(connection).get_table_names())
        for table in TABLES:
            if table not in available:
                continue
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
    name = "smart_scale_orders_test_catalog_" + uuid4().hex[:10]
    assert name != source_url.database and name.startswith("smart_scale_orders_test_catalog_")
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
        raise RuntimeError("Restore failed; test database retained; production not modified")
    os.environ["DATABASE_URL"] = target_url.render_as_string(hide_password=False)
    get_settings.cache_clear()
    config = Config(str(backend / "alembic.ini"))
    command.upgrade(config, "0006_multi_product_orders")
    # Seed an existing order on the old schema, only in the fresh restore.
    with target.begin() as connection:
        product = connection.execute(text("SELECT id,code,name,price_per_kg FROM products ORDER BY id LIMIT 1")).one()
        identity = str(uuid4())
        order_id = connection.execute(text("""
            INSERT INTO orders (order_code,client_order_uuid,request_fingerprint,session_id,status,payment_status,total_weight_g,total_amount_vnd)
            VALUES (:code,:uuid,:fingerprint,'migration-test','recorded','unpaid',1000,:price) RETURNING id
        """), {"code": "SS-" + uuid4().hex.upper(), "uuid": identity, "fingerprint": "a" * 64, "price": product.price_per_kg}).scalar_one()
        connection.execute(text("""
            INSERT INTO order_items (order_id,product_id,product_code,product_name_snapshot,weight_g,price_per_kg_snapshot,line_total_vnd,additions_count)
            VALUES (:order_id,:id,:code,:name,1000,:price,:price,1)
        """), {"order_id": order_id, "id": product.id, "code": product.code, "name": product.name, "price": product.price_per_kg})
    baseline = snapshot(target)
    command.upgrade(config, "0007_catalog_revision")
    upgraded = snapshot(target)
    assert all(upgraded[key] == baseline[key] for key in TABLES)
    command.check(config)
    with target.connect() as connection:
        assert connection.execute(text("SELECT revision FROM catalog_state WHERE id=1")).scalar_one() == 1
    print("PASS: migration 0007, initial revision, metadata, all restored products/legacy/sales hashes unchanged", flush=True)
    test_env = {**os.environ, "TEST_ORDER_DATABASE_URL": os.environ["DATABASE_URL"],
                "DEVICE_API_KEY": "catalog-postgres-test-key", "JWT_SECRET_KEY": "catalog-postgres-test-secret-at-least-32-chars"}
    subprocess.run([sys.executable, "-B", "-m", "pytest", "tests/test_catalog_sync.py", "tests/test_orders.py", "tests/test_order_display_codes.py", "-q", "-p", "no:cacheprovider"],
                   cwd=backend, env=test_env, check=True, timeout=180)
    original_ids = {key: set(baseline[key]["ids"]) for key in TABLES}
    after_tests = snapshot(target, original_ids)
    assert all(after_tests[key] == baseline[key] for key in TABLES)
    complete_before_rollback = snapshot(target)
    command.downgrade(config, "0006_multi_product_orders")
    assert "catalog_state" not in inspect(target).get_table_names()
    command.upgrade(config, "0007_catalog_revision")
    command.check(config)
    complete_after_rollback = snapshot(target)
    assert all(complete_before_rollback[key] == complete_after_rollback[key] for key in TABLES)
    assert snapshot(source) == before, "Production changed; inspect concurrent activity"
    target.dispose(); source.dispose()
    print("PASS: HTTP/SSE across processes, rollback visibility, reconnect, polling, concurrent writers, safe downgrade/upgrade; production hashes and revision unchanged", flush=True)
    print("Test database retained:", name, flush=True)


if __name__ == "__main__":
    main()
