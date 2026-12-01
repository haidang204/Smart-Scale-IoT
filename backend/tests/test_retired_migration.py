"""SQLite structural preservation; PG preservation is also in isolated runner."""
import os
os.environ.setdefault('DATABASE_URL','sqlite+pysqlite:///:memory:')
os.environ.setdefault('JWT_SECRET_KEY','test-secret-only-32-bytes-minimum-123')
os.environ.setdefault('DEVICE_API_KEY','test-device-key')

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from app.core.config import get_settings


def test_retired_migration_is_structure_only_and_evidence_cannot_be_downgraded(tmp_path,monkeypatch):
    url='sqlite+pysqlite:///'+(tmp_path/'retired_migration.db').as_posix()
    monkeypatch.setattr(get_settings(),'database_url',url)
    config=Config('alembic.ini')
    command.upgrade(config,'0008_sepay_payments')
    engine=create_engine(url)
    with engine.begin() as c:
        c.execute(text("INSERT INTO orders (id,order_code,client_order_uuid,request_fingerprint,session_id,status,payment_status,total_weight_g,total_amount_vnd) VALUES (29,'SS-SYNTHETIC','synthetic-uuid','f','migration','recorded','unpaid',100,1000)"))
        before=dict(c.execute(text('SELECT * FROM orders')).mappings().one())
    command.upgrade(config,'0009_retired_orders')
    with engine.connect() as c:
        assert dict(c.execute(text('SELECT * FROM orders')).mappings().one())==before
        assert c.execute(text('SELECT count(*) FROM retired_orders')).scalar_one()==0
        assert inspect(c).get_foreign_keys('retired_orders')==[]
    command.check(config)
    with pytest.raises(RuntimeError,match='evidence must be preserved'):
        command.downgrade(config,'0008_sepay_payments')
    engine.dispose()
