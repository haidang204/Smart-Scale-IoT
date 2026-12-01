import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
import subprocess
import sys
import time
from threading import Barrier, Thread
from urllib.request import Request, urlopen

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session

from tests.test_orders import orders_api, payload
from app.models import Product
from app.services.catalog import catalog_events, catalog_revision, catalog_snapshot, fresh_revision


def revision(client, device):
    response = client.get("/device/catalog/revision", headers=device)
    assert response.status_code == 200, response.text
    return response.json()["revision"]


def test_catalog_mutations_versions_etag_and_unlabeled_products(orders_api):
    client, engine, admin, device, ids = orders_api
    initial = revision(client, device)
    name = "Memory product " + os.urandom(6).hex()
    created = client.post("/products", headers=admin, json={"name": name, "price_per_kg": 41000, "is_active": True, "ai_label": None})
    assert created.status_code == 201, created.text
    product = created.json()
    current = revision(client, device)
    assert int(current) > int(initial)
    catalog = client.get("/device/catalog", headers=device)
    assert catalog.headers["etag"] == f'"catalog-{current}"'
    assert catalog.headers["x-catalog-revision"] == current
    item = next(row for row in catalog.json()["items"] if row["product_id"] == product["id"])
    assert item["product_code"] == product["code"] and item["ai_label"] is None
    assert item["is_active"] is True and item["updated_at"].endswith(("Z", "+00:00"))
    etag = catalog.headers["etag"]
    for path in ("/device/catalog", "/device/catalog/revision"):
        unchanged = client.get(path, headers={**device, "If-None-Match": '"other", W/' + etag})
        assert unchanged.status_code == 304 and unchanged.content == b""
    for changes in ({"price_per_kg": 42000}, {"is_active": False}, {"is_active": True}, {"name": name + " new"}, {"ai_label": "banana"}):
        result = client.patch(f"/products/{product['id']}", headers=admin, json=changes)
        assert result.status_code == 200, result.text
        updated = revision(client, device)
        assert int(updated) > int(current)
        current = updated
        snapshot = client.get("/device/catalog", headers={**device, "If-None-Match": etag})
        assert snapshot.status_code == 200
        found = next(row for row in snapshot.json()["items"] if row["product_id"] == product["id"])
        for key, value in changes.items():
            assert found["price_per_kg_vnd" if key == "price_per_kg" else key] == value
    assert client.delete(f"/products/{product['id']}", headers=admin).status_code == 200
    assert int(revision(client, device)) > int(current)
    assert all(row["product_id"] != product["id"] for row in client.get("/device/catalog", headers=device).json()["items"])
    # Existing create/restore convention restores the same SKU and ID.
    restored = client.post("/products", headers=admin, json={"name": name, "price_per_kg": 41000, "is_active": True})
    assert restored.status_code == 201 and restored.json()["id"] == product["id"]
    assert client.get("/products/catalog-revision", headers=admin).json()["revision"] == revision(client, device)


def test_inactive_products_retained_and_sale_history_not_deleted(orders_api):
    client, engine, admin, device, ids = orders_api
    order = client.post("/device/orders", headers=device, json=payload(ids)).json()
    assert client.patch(f"/products/{ids[0]}", headers=admin, json={"is_active": False}).status_code == 200
    items = client.get("/device/catalog", headers=device).json()["items"]
    assert next(row for row in items if row["product_id"] == ids[0])["is_active"] is False
    assert all(row["product_id"] != ids[0] for row in client.get("/device/order-products", headers=device).json())
    assert client.delete(f"/products/{ids[0]}", headers=admin).status_code == 200
    detail = client.get(f"/orders/{order['id']}", headers=admin).json()
    assert detail == order  # Snapshot and all OrderItems survive.


def test_rollback_and_failed_validation_do_not_publish_revision(orders_api):
    client, engine, admin, device, ids = orders_api
    before = revision(client, device)
    with Session(engine) as db:
        db.get(Product, ids[0]).price_per_kg = 1
        db.flush()  # Trigger runs, but its write must roll back as well.
        assert int(catalog_revision(db)) > int(before)
        db.rollback()
    assert revision(client, device) == before
    assert client.post("/products", headers=admin, json={"name": "Invalid", "price_per_kg": -1, "is_active": True}).status_code == 422
    assert client.patch(f"/products/{ids[0]}", headers=admin, json={"ai_label": "unknown"}).status_code == 422
    assert revision(client, device) == before


@pytest.mark.parametrize("path", ["/device/catalog", "/device/catalog/revision", "/device/catalog/events"])
def test_device_auth_required_even_with_conditional_headers(orders_api, path):
    client, engine, admin, device, ids = orders_api
    for headers in ({}, {"X-Device-Key": "wrong", "If-None-Match": "*"}, admin):
        assert client.get(path, headers=headers).status_code == 401
    assert client.get("/products/catalog-revision", headers=device).status_code == 401


class Connected:
    async def is_disconnected(self):
        return False


def test_sse_resync_and_no_false_update_after_rollback(orders_api):
    client, engine, admin, device, ids = orders_api

    async def check():
        stream = catalog_events(engine, Connected(), poll_seconds=.01, max_seconds=5)
        first = await anext(stream)
        assert "event: catalog.updated" in first and "test-device-key" not in first
        initial = json.loads(next(line[6:] for line in first.splitlines() if line.startswith("data: ")))["revision"]
        with Session(engine) as db:
            db.get(Product, ids[0]).price_per_kg = 1
            db.flush(); db.rollback()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(anext(stream), .05)
        await stream.aclose()
        response = client.patch(f"/products/{ids[0]}", headers=admin, json={"price_per_kg": 31000})
        assert response.status_code == 200
        # New connection always receives current state, even with a missed event.
        reconnected = catalog_events(engine, Connected(), poll_seconds=.01, max_seconds=5)
        frame = await anext(reconnected)
        current = json.loads(next(line[6:] for line in frame.splitlines() if line.startswith("data: ")))["revision"]
        assert int(current) > int(initial)
        await reconnected.aclose()
    asyncio.run(check())


def test_empty_catalog_snapshot_has_matching_revision():
    from app.core.database import Base
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        snapshot = catalog_snapshot(db)
        assert snapshot.items == [] and snapshot.revision == catalog_revision(db)
    engine.dispose()


def test_postgres_uncommitted_revision_hidden_and_parallel_writes(orders_api):
    client, engine, admin, device, ids = orders_api
    if engine.dialect.name != "postgresql":
        pytest.skip("Isolation/concurrent writer proof requires PostgreSQL")
    observer = create_engine(engine.url)
    before = fresh_revision(observer)
    with Session(engine) as db:
        db.get(Product, ids[0]).price_per_kg = 99; db.flush()
        assert fresh_revision(observer) == before
        db.rollback()
    assert fresh_revision(observer) == before
    barrier = Barrier(2)
    def worker(product_id):
        with Session(engine) as db:
            barrier.wait(timeout=10)
            db.execute(update(Product).where(Product.id == product_id).values(price_per_kg=44000))
            db.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker, ids))
    assert int(fresh_revision(observer)) == int(before) + 2
    observer.dispose()


def test_real_sse_cross_process_change_reconnect_and_polling(orders_api):
    client, engine, admin, device, ids = orders_api
    if engine.dialect.name != "postgresql":
        pytest.skip("Real SSE cross-process test requires independent PostgreSQL connections")
    import uvicorn
    from app.main import app
    sock = socket.socket(); sock.bind(("127.0.0.1", 0))
    base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(.01)

    def connect(last_id=None):
        headers = {**device, "Accept": "text/event-stream"}
        if last_id:
            headers["Last-Event-ID"] = last_id
        return urlopen(Request(base_url + "/device/catalog/events", headers=headers), timeout=8)

    def frame(stream):
        lines = []
        while True:
            line = stream.readline().decode().strip()
            if not line and lines:
                return json.loads(next(line[6:] for line in lines if line.startswith("data: ")))["revision"]
            if line:
                lines.append(line)

    try:
        with connect() as stream:
            assert stream.headers["Content-Type"].startswith("text/event-stream")
            initial = frame(stream)
            # Different OS process writes the catalog, as a different API worker
            # or maintenance job would. No in-process event bus is involved.
            source = """
import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
url = make_url(os.environ['TEST_ORDER_DATABASE_URL'])
assert url.database.startswith('smart_scale_orders_test_')
with create_engine(url).begin() as connection:
    connection.execute(text('UPDATE products SET price_per_kg=47000 WHERE id=:id'), {'id': int(os.environ['CATALOG_TEST_PRODUCT_ID'])})
"""
            subprocess.run([sys.executable, "-B", "-c", source], env={**os.environ, "CATALOG_TEST_PRODUCT_ID": str(ids[0])},
                           check=True, capture_output=True, timeout=20)
            changed = frame(stream)
            assert int(changed) > int(initial)
        # Wi-Fi loss: mutate while no stream exists, then reconnect with old ID.
        client.patch(f"/products/{ids[0]}", headers=admin, json={"is_active": False})
        with connect(initial) as stream:
            latest = frame(stream)
            assert int(latest) > int(changed)
        snapshot = client.get("/device/catalog", headers=device)
        assert snapshot.json()["revision"] == latest
        assert client.get("/device/catalog", headers={**device, "If-None-Match": snapshot.headers["etag"]}).status_code == 304
    finally:
        server.should_exit = True; thread.join(timeout=10); sock.close()
        assert not thread.is_alive()
