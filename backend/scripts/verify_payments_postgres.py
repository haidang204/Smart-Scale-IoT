"""Create a separate empty PostgreSQL test DB. Never migrate the configured DB.

Uses configured credentials without printing them. Retains the test DB for review.
"""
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


def main():
    settings = get_settings()
    source = make_url(settings.database_url)
    assert source.get_backend_name() == "postgresql", "PostgreSQL required"
    name = "smart_scale_orders_test_pay_" + uuid4().hex[:12]
    assert name != source.database and name.startswith("smart_scale_orders_test_pay_")
    maintenance = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT", connect_args={"connect_timeout": 5})
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    maintenance.dispose()
    target_url = source.set(database=name).render_as_string(hide_password=False)
    os.environ["DATABASE_URL"] = target_url
    get_settings.cache_clear()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "0007_catalog_revision")
    engine = create_engine(target_url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO orders (order_code,client_order_uuid,request_fingerprint,session_id,status,payment_status,total_weight_g,total_amount_vnd,paid_at) VALUES ('old','old-uuid','old-fingerprint','old-session','confirmed','paid',100,1000,'2025-01-01')"))
        before = dict(connection.execute(text("SELECT * FROM orders WHERE order_code='old'")).mappings().one())
    command.upgrade(config, "head")
    command.check(config)
    with engine.connect() as connection:
        after = connection.execute(text("SELECT * FROM orders WHERE order_code='old'")).mappings().one()
        assert all(after[k] == v for k, v in before.items())
        assert after["payment_method"] is None
    engine.dispose()
    env = {**os.environ, "TEST_ORDER_DATABASE_URL": target_url,
           "JWT_SECRET_KEY": "postgres-payment-test-secret-only-123456789", "DEVICE_API_KEY": "postgres-payment-test-key"}
    subprocess.run([sys.executable, "-m", "pytest", "tests/test_payments.py", "tests/test_vietinbank.py", "tests/test_orders.py", "-q", "-p", "no:cacheprovider"],
                   env=env, check=True, timeout=180)
    print("PASS: PostgreSQL migration, historical paid row preserved, metadata check and payment/order tests")
    print("Retained independent test database:", name)


if __name__ == "__main__":
    main()
