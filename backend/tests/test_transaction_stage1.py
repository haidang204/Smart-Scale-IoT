"""Stage 1 checks use only disposable databases and loopback HTTP."""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from threading import Thread
import time

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session

from tests.test_completed_transactions import completed_sale, sale_api, seed_history


def test_0005_migrates_legacy_rows_and_matches_models(tmp_path):
    database = tmp_path / "migration.sqlite3"
    env = {**os.environ, "DATABASE_URL": "sqlite+pysqlite:///" + database.as_posix()}
    backend = Path(__file__).resolve().parents[1]

    def alembic(*args):
        subprocess.run([sys.executable, "-B", "-m", "alembic", *args], cwd=backend,
                       env=env, check=True, capture_output=True, text=True, timeout=30)

    alembic("upgrade", "0004_add_product_image_url")
    engine = create_engine(env["DATABASE_URL"])
    try:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO products (id,code,name,price_per_kg) VALUES (1,'banana','Banana',32000)"))
            connection.execute(text("INSERT INTO transactions (product_id,product_code,product_name,weight_g,price_per_kg,total_price,confidence) VALUES (1,'banana','Legacy',160,32000,5120,0.9)"))
        alembic("upgrade", "head")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT product_name,client_transaction_id,sale_confirmed FROM transactions")).one() == ("Legacy", None, None)
            columns = {column["name"]: column for column in inspect(connection).get_columns("transactions")}
            assert columns["client_transaction_id"]["nullable"]
            assert columns["sale_confirmed"]["nullable"]
            assert any(index["unique"] and index["column_names"] == ["client_transaction_id"]
                       for index in inspect(connection).get_indexes("transactions"))
        alembic("check")
    finally:
        engine.dispose()


def test_offline_outbox_to_real_http_database_and_admin_web(sale_api, tmp_path, monkeypatch):
    import uvicorn
    from app.main import app
    from app.models import Transaction
    from scripts import transaction_outbox as adapter
    from datetime import datetime, timezone

    client, engine, admin, device = sale_api
    node = shutil.which("node")
    assert node, "Node.js is required to verify the Admin Web renderer"
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    payload = completed_sale()
    outbox_path = tmp_path / "pi-outbox.sqlite3"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = None
    try:
        # The port is reserved but not listening: no simulated successful POST.
        outbox = adapter.TransactionOutbox(outbox_path, base_url, "test-device-key", timeout=0.5)
        outbox.enqueue(payload)
        assert outbox.flush() == {"synced": 0, "pending": 1, "blocked": 0}
        assert client.get("/transactions", headers=admin).json()["total"] == 0
        restarted = adapter.TransactionOutbox(outbox_path, base_url, "test-device-key")
        assert restarted.entries()[0]["client_transaction_id"] == payload["client_transaction_id"]
        assert restarted.entries()[0]["state"] == "pending"
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "Test HTTP server did not start"
        monkeypatch.setattr(adapter.time, "time", lambda: 2e10)
        assert restarted.flush() == {"synced": 0, "pending": 0, "blocked": 1}
        assert restarted.entries()[0]["state"] == "blocked"
        assert restarted.entries()[0]["last_status"] == 410
        assert client.get("/transactions",headers=admin).json()["total"] == 0
        identity=seed_history(engine,payload)
        with Session(engine) as db:
            db.get(Transaction,identity).created_at=datetime(2026,11,5,3,4,tzinfo=timezone.utc)
            db.commit()
        row = client.get("/transactions", headers=admin).json()["items"][0]
        assert row["sale_confirmed"] is True
        assert row["created_at"].endswith(("Z", "+00:00")), "API timestamp must include UTC timezone"
        admin_web = Path(__file__).resolve().parents[2] / "admin-web"
        result = subprocess.run([node, "scripts/verify-transactions.mjs"], cwd=admin_web,
                                env={**os.environ, "CHECKOUT_TEST_API_URL": base_url,
                                     "CHECKOUT_TEST_TOKEN": admin["Authorization"].removeprefix("Bearer ")},
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PASS" in result.stdout
    finally:
        server.should_exit = True
        if thread is not None:
            thread.join(timeout=10)
            assert not thread.is_alive(), "Test HTTP server did not stop"
        sock.close()
