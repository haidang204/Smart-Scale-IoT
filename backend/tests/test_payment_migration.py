import os
os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-only-32-bytes-minimum-123")
os.environ.setdefault("DEVICE_API_KEY", "test-device-key")

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from app.core.config import get_settings


def test_upgrade_preserves_all_existing_rows(tmp_path, monkeypatch):
    url = "sqlite+pysqlite:///" + (tmp_path / "migration.db").as_posix()
    monkeypatch.setattr(get_settings(), "database_url", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0007_catalog_revision")
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO orders (id,order_code,client_order_uuid,request_fingerprint,session_id,status,payment_status,total_weight_g,total_amount_vnd,paid_at) VALUES (1,'old','old-uuid','old-fingerprint','old-session','confirmed','paid',100,1000,'2025-01-01')"))
        before = connection.execute(text("SELECT * FROM orders")).mappings().one()
    command.upgrade(config, "head")
    with engine.connect() as connection:
        after = connection.execute(text("SELECT * FROM orders")).mappings().one()
        assert all(after[key] == value for key, value in before.items())
        assert after["payment_method"] is None
        assert connection.execute(text("SELECT count(*) FROM payment_attempts")).scalar_one() == 0
    command.check(config)
    import pytest
    with pytest.raises(RuntimeError, match="evidence must be preserved"):
        command.downgrade(config, "0007_catalog_revision")
    engine.dispose()
