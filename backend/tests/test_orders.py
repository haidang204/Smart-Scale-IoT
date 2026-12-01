"""HTTP + real database checks; PostgreSQL target must be a dedicated restored test DB."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-only-32-bytes-minimum-123")
os.environ.setdefault("DEVICE_API_KEY", "test-device-key")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.main import app
from app.models import Admin, Order, OrderItem, Product, Transaction


@pytest.fixture
def orders_api():
    url = os.environ.get("TEST_ORDER_DATABASE_URL")
    if url:
        assert make_url(url).database.startswith("smart_scale_orders_test_"), "Refusing a non-test PostgreSQL database"
        engine = create_engine(url)
    else:
        engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
    with Session(engine) as db:
        suffix = uuid4().hex
        admin = Admin(username="order-test-" + suffix, password_hash="unused")
        banana = Product(code="test_banana_" + suffix, name="Chuối", ai_label="banana", price_per_kg=30000)
        carrot = Product(code="test_carrot_" + suffix, name="Cà rốt", ai_label="carrot", price_per_kg=20000)
        db.add_all([admin, banana, carrot]); db.commit()
        ids = [banana.id, carrot.id]
        auth = {"Authorization": "Bearer " + create_access_token(admin.id)}

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            yield client, engine, auth, {"X-Device-Key": get_settings().device_api_key}, ids
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def payload(ids, **changes):
    return {"client_order_uuid": str(uuid4()), "session_id": "test-session", "device_id": "scale-test", "items": [
        {"product_id": ids[0], "weight_g": 500, "expected_price_per_kg_vnd": 30000},
        {"product_id": ids[1], "weight_g": 1000, "expected_price_per_kg_vnd": 20000},
        {"product_id": ids[0], "weight_g": 1000, "expected_price_per_kg_vnd": 30000},
    ], **changes}


def test_multi_product_retry_snapshots_and_filters(orders_api):
    client, engine, auth, device, ids = orders_api
    body = payload(ids)
    first = client.post("/device/orders", headers=device, json=body)
    assert first.status_code == 201, first.text
    order = first.json()
    assert order["display_code"] == f"DH-{order['id']:06d}"
    assert len(order["items"]) == 2
    assert order["total_weight_g"] == 2500 and order["total_amount_vnd"] == 65000
    banana = next(item for item in order["items"] if item["product_id"] == ids[0])
    assert (banana["weight_g"], banana["line_total_vnd"], banana["additions_count"]) == (1500, 45000, 2)
    assert order["status"] == "recorded" and order["payment_status"] == "unpaid"
    assert order["completed_at"] is None and order["paid_at"] is None
    retry = client.post("/device/orders", headers=device, json={**body, "items": list(reversed(body["items"]))})
    assert retry.status_code == 200 and retry.json() == order
    with Session(engine) as db:
        product = db.get(Product, ids[0]); product.price_per_kg = 90000; product.name = "Changed"; product.is_active = False
        db.commit()
    assert client.post("/device/orders", headers=device, json=body).json() == order
    assert client.get("/device/orders/" + body["client_order_uuid"], headers=device).json() == order
    assert client.get(f"/orders/{order['id']}", headers=auth).json() == order
    filtered = client.get("/orders", headers=auth, params={"order_code": order["order_code"], "product_id": ids[1], "status": "recorded", "payment_status": "unpaid", "page_size": 1})
    assert filtered.status_code == 200 and filtered.json()["total"] == 1
    assert client.get("/orders", headers=auth, params={"order_code": order["order_code"], "page": 2, "page_size": 1}).json()["items"] == []
    assert client.get("/orders", headers=auth, params={"date_from": "2099-01-01T00:00:00Z"}).json()["total"] == 0
    assert client.get("/orders?date_from=2026-01-01", headers=auth).status_code == 422
    assert client.get("/orders?date_from=2026-02-01T00:00:00Z&date_to=2026-01-01T00:00:00Z", headers=auth).status_code == 400
    for change in ({"session_id": "other"}, {"device_id": "other"}, {"items": [{**body["items"][0], "weight_g": 501}]}):
        assert client.post("/device/orders", headers=device, json={**body, **change}).status_code == 409


@pytest.mark.parametrize("invalid,status", [
    ({"product_id": 2147483647}, 404), ({"weight_g": 0}, 422), ({"weight_g": -1}, 422),
    ({"weight_g": "NaN"}, 422), ({"weight_g": "0.0001"}, 422),
    ({"expected_price_per_kg_vnd": 1}, 409), ({"product_id": "banana"}, 422),
])
def test_invalid_item_saves_no_partial_order(orders_api, invalid, status):
    client, engine, auth, device, ids = orders_api
    body = payload(ids)
    body["items"][1].update(invalid)
    response = client.post("/device/orders", headers=device, json=body)
    assert response.status_code == status, response.text
    with Session(engine) as db:
        assert db.scalar(select(func.count(Order.id)).where(Order.client_order_uuid == body["client_order_uuid"])) == 0


def test_auth_catalog_availability_and_strict_body(orders_api):
    client, engine, auth, device, ids = orders_api
    body = payload(ids)
    for path in ("/device/orders",):
        assert client.post(path, json=body).status_code == 401
        assert client.post(path, headers=auth, json=body).status_code == 401
        for changes in ({"total_amount_vnd": 1}, {"payment_status": "paid"}, {"items": []}, {"session_id": " "}, {"client_order_uuid": "bad"}):
            assert client.post(path, headers=device, json={**body, **changes}).status_code == 422
    assert client.get("/orders", headers=device).status_code == 401
    assert client.patch("/orders/1", headers=device, json={"action": "pay"}).status_code == 401
    assert client.get("/device/orders/" + body["client_order_uuid"], headers=device).status_code == 404
    assert client.get("/orders/2147483647", headers=auth).status_code == 404
    catalog = client.get("/device/order-products", headers=device).json()
    row = next(item for item in catalog if item["product_id"] == ids[0])
    assert row["ai_label"] == "banana" and row["product_code"] != str(ids[0])
    with Session(engine) as db:
        db.get(Product, ids[1]).is_deleted = True; db.commit()
    assert client.post("/device/orders", headers=device, json=body).status_code == 400


def test_aggregated_retry_decimal_normalization_and_limits(orders_api):
    client, engine, auth, device, ids = orders_api
    body = payload(ids)
    first = client.post("/device/orders", headers=device, json=body)
    assert first.status_code == 201
    aggregate = {**body, "items": [
        {"product_id": ids[0], "weight_g": "1500.000", "expected_price_per_kg_vnd": 30000, "additions_count": 2},
        {"product_id": ids[1], "weight_g": "1000.0", "expected_price_per_kg_vnd": 20000},
    ]}
    assert client.post("/device/orders", headers=device, json=aggregate).json() == first.json()
    bad = payload(ids)
    bad["items"][2]["expected_price_per_kg_vnd"] = 30001
    assert client.post("/device/orders", headers=device, json=bad).status_code == 422
    bad["items"][2]["expected_price_per_kg_vnd"] = 30000
    bad["items"][2]["weight_g"] = 1000000000
    assert client.post("/device/orders", headers=device, json=bad).status_code == 422
    path = f"/orders/{first.json()['id']}"
    assert client.patch(path, headers=auth, json={"action": "cancel"}).status_code == 200
    retry = client.post("/device/orders", headers=device, json=body)
    assert retry.status_code == 200 and retry.json()["status"] == "cancelled"


def test_total_vnd_cannot_exceed_javascript_exact_integer_range(orders_api):
    client, engine, auth, device, ids = orders_api
    with Session(engine) as db:
        products = [Product(code="huge_" + uuid4().hex, name="Range test", price_per_kg=2147483647) for _ in range(5)]
        db.add_all(products); db.commit()
        body = payload(ids, items=[{"product_id": p.id, "weight_g": 1000000000, "expected_price_per_kg_vnd": 2147483647} for p in products])
    response = client.post("/device/orders", headers=device, json=body)
    assert response.status_code == 422
    assert "exact integer" in response.json()["detail"]


def test_rounding_and_database_failure_rolls_back(orders_api):
    client, engine, auth, device, ids = orders_api
    with Session(engine) as db:
        db.get(Product, ids[0]).price_per_kg = 5; db.commit()
    body = payload(ids, items=[{"product_id": ids[0], "weight_g": 500, "expected_price_per_kg_vnd": 5}])
    result = client.post("/device/orders", headers=device, json=body)
    assert result.json()["total_amount_vnd"] == 2  # HALF_EVEN, 2.5 -> 2
    identity = str(uuid4())

    def fail_insert(mapper, connection, target):
        raise RuntimeError("Deliberate line insert failure")

    event.listen(OrderItem, "before_insert", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="Deliberate"):
            client.post("/device/orders", headers=device, json={**body, "client_order_uuid": identity})
    finally:
        event.remove(OrderItem, "before_insert", fail_insert)
    with Session(engine) as db:
        assert db.scalar(select(func.count(Order.id)).where(Order.client_order_uuid == identity)) == 0


def test_transitions_dashboard_and_legacy_exclusion(orders_api, monkeypatch):
    from app.api import dashboard
    client, engine, auth, device, ids = orders_api
    with Session(engine) as db:
        before = db.scalar(select(func.count(Transaction.id)))
        legacy = Transaction(product_id=ids[0], product_code="test", product_name="Legacy", weight_g=100, price_per_kg=30000, total_price=3000, confidence=.9)
        db.add(legacy); db.commit()
        legacy_id = legacy.id
    initial = client.get("/dashboard/summary", headers=auth).json()
    order = client.post("/device/orders", headers=device, json=payload(ids)).json()
    path = f"/orders/{order['id']}"
    assert client.patch(path, headers=auth, json={"action": "pay"}).status_code == 409
    pending = client.get("/dashboard/summary", headers=auth).json()
    assert pending["total_revenue"] == initial["total_revenue"]
    assert pending["unpaid_amount_vnd"] == initial["unpaid_amount_vnd"] + 65000
    confirm = client.patch(path, headers=auth, json={"action": "confirm"}).json()
    assert confirm["status"] == "confirmed" and confirm["payment_status"] == "unpaid"
    assert client.patch(path, headers=auth, json={"action": "confirm"}).json() == confirm
    paid = client.patch(path, headers=auth, json={"action": "pay"}).json()
    assert paid["payment_status"] == "paid" and paid["paid_at"]
    assert client.patch(path, headers=auth, json={"action": "pay"}).json() == paid
    assert client.patch(path, headers=auth, json={"action": "cancel"}).status_code == 409
    with Session(engine) as db:
        saved = db.get(Order, order["id"])
        saved.paid_at = datetime(2026, 10, 13, 17, 1, tzinfo=timezone.utc); db.commit()
    monkeypatch.setattr(dashboard, "vietnam_today", lambda: datetime(2026, 10, 14).date())
    final = client.get("/dashboard/summary", headers=auth).json()
    assert final["total_revenue"] == initial["total_revenue"] + 65000
    assert final["paid_orders"] == initial["paid_orders"] + 1
    assert final["sold_weight_g"] == initial["sold_weight_g"] + 2500
    assert final["legacy_transactions"] == before + 1
    assert final["daily_revenue"][-1]["revenue"] >= 65000
    legacy_listing = client.get("/transactions", headers=auth, params={"product_code": "test"}).json()
    assert any(row["id"] == legacy_id and row["sale_confirmed"] is None for row in legacy_listing["items"])
    second = client.post("/device/orders", headers=device, json=payload(ids)).json()
    cancel_path = f"/orders/{second['id']}"
    cancelled = client.patch(cancel_path, headers=auth, json={"action": "cancel"}).json()
    assert client.patch(cancel_path, headers=auth, json={"action": "cancel"}).json() == cancelled
    assert client.patch(cancel_path, headers=auth, json={"action": "confirm"}).status_code == 409
    assert client.patch(cancel_path, headers=auth, json={"action": "pay"}).status_code == 409


@pytest.mark.parametrize("conflict", [False, True])
def test_concurrent_http_uuid(orders_api, conflict):
    client, engine, auth, device, ids = orders_api
    if engine.dialect.name != "postgresql":
        pytest.skip("Concurrent unique-constraint test requires PostgreSQL")
    body = payload(ids)
    barrier = Barrier(2)

    def racing_db():
        with Session(engine) as db:
            # Rendezvous before the UUID transaction lock. A before_flush
            # barrier deadlocks by demanding the serialized loser also flush.
            barrier.wait(timeout=15)
            yield db

    app.dependency_overrides[get_db] = racing_db
    def worker(index):
        changed = {**body, "session_id": "conflict"} if conflict and index else body
        return client.post("/device/orders", headers=device, json=changed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, [0, 1]))
    assert sorted(row.status_code for row in results) == ([201, 409] if conflict else [200, 201])
    if not conflict:
        assert results[0].json() == results[1].json()
    for result in results:
        if result.status_code in (200, 201):
            saved = result.json()
            assert saved["display_code"] == f"DH-{saved['id']:06d}"
    with Session(engine) as db:
        assert db.scalar(select(func.count(Order.id)).where(Order.client_order_uuid == body["client_order_uuid"])) == 1
