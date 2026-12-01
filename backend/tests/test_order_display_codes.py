"""Display codes are additive API data, derived without a database migration."""
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import inspect, insert, select
from sqlalchemy.orm import Session

from tests.test_orders import orders_api, payload
from app.core.order_codes import order_display_code, order_id_from_display_code
from app.models import Order, OrderItem


@pytest.mark.parametrize("identity,code", [(1, "DH-000001"), (77, "DH-000077"), (999999, "DH-999999"), (1000000, "DH-1000000"), (2147483647, "DH-2147483647")])
def test_short_code_width_and_no_truncation(identity, code):
    assert order_display_code(identity) == code
    assert order_id_from_display_code(" " + code.lower() + " ") == identity


def test_existing_order_schema_and_data_are_preserved(orders_api):
    client, engine, auth, device, ids = orders_api
    # Insert the exact old persisted representation, with no display_code column.
    identity = str(uuid4())
    old_code = "SS-" + uuid4().hex.upper()
    with engine.begin() as connection:
        order_id = connection.execute(insert(Order).values(
            order_code=old_code, client_order_uuid=identity, request_fingerprint="a" * 64,
            session_id="old-session", status="recorded", payment_status="unpaid",
            total_weight_g=1000, total_amount_vnd=30000,
        ).returning(Order.id)).scalar_one()
        connection.execute(insert(OrderItem).values(order_id=order_id, product_id=ids[0],
            product_code="old-sku", product_name_snapshot="Old snapshot", weight_g=1000,
            price_per_kg_snapshot=30000, line_total_vnd=30000, additions_count=1))
        before = connection.execute(select(Order.__table__).where(Order.id == order_id)).mappings().one()
    expected = f"DH-{order_id:06d}"
    for path, headers in ((f"/orders/{order_id}", auth), (f"/device/orders/{identity}", device)):
        result = client.get(path, headers=headers)
        assert result.status_code == 200, result.text
        saved = result.json()
        assert saved["display_code"] == expected
        assert saved["order_code"] == old_code and saved["client_order_uuid"] == identity
        assert saved["items"][0]["product_name_snapshot"] == "Old snapshot"
    listing = client.get("/orders", headers=auth, params={"display_code": expected.lower()}).json()
    assert listing["total"] == 1 and listing["items"][0]["display_code"] == expected
    with engine.connect() as connection:
        assert connection.execute(select(Order.__table__).where(Order.id == order_id)).mappings().one() == before
        assert "display_code" not in {column["name"] for column in inspect(connection).get_columns("orders")}


def test_create_retry_lookup_search_and_state_changes_keep_code(orders_api):
    client, engine, auth, device, ids = orders_api
    body = payload(ids)
    response = client.post("/device/orders", headers=device, json=body)
    assert response.status_code == 201
    first = response.json()
    code = first["display_code"]
    retry = client.post("/device/orders", headers=device, json=body)
    assert retry.status_code == 200 and retry.json() == first
    second = client.post("/device/orders", headers=device, json=payload(ids)).json()
    assert second["display_code"] != code
    # Old Pi receives all previous fields, unchanged; it need not send a new field.
    assert first["order_code"].startswith("SS-")
    assert first["client_order_uuid"] == body["client_order_uuid"]
    assert client.get("/orders", headers=auth, params={"order_code": first["order_code"]}).json()["total"] == 1
    for value in (code, code.lower(), " " + code + " "):
        page = client.get("/orders", headers=auth, params={"display_code": value, "product_id": ids[0]}).json()
        assert page["total"] == 1 and page["items"][0] == first
    for value in ("DH-000000", "DH-000001suffix", "SS-123456", "DH-2147483648", "DH-999999999999999999", "%", "DH-1"):
        assert client.get("/orders", headers=auth, params={"display_code": value}).json()["items"] == []
    assert client.get("/orders", headers=auth, params={"display_code": code, "page": 2, "page_size": 1}).json()["items"] == []
    for action in ("confirm", "pay", "pay"):
        changed = client.patch(f"/orders/{first['id']}", headers=auth, json={"action": action})
        assert changed.status_code == 200
        assert changed.json()["display_code"] == code and changed.json()["order_code"] == first["order_code"]
    with Session(engine) as db:
        assert db.scalar(select(Order).where(Order.id == first["id"])).display_code == code


def test_openapi_describes_additive_display_code(orders_api):
    client, *_ = orders_api
    schema = client.get("/openapi.json").json()
    fields = schema["components"]["schemas"]["OrderRead"]["properties"]
    assert {"display_code", "order_code", "client_order_uuid", "id"} <= fields.keys()
    params = schema["paths"]["/orders"]["get"]["parameters"]
    assert any(value["name"] == "display_code" for value in params)


def test_concurrent_distinct_orders_have_unique_short_codes(orders_api):
    client, engine, auth, device, ids = orders_api
    if engine.dialect.name != "postgresql":
        pytest.skip("Concurrent Order ID allocation requires PostgreSQL")
    barrier = Barrier(4)

    def worker(_):
        barrier.wait(timeout=15)
        return client.post("/device/orders", headers=device, json=payload(ids))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    assert all(result.status_code == 201 for result in results)
    saved = [result.json() for result in results]
    assert len({order["id"] for order in saved}) == 4
    assert len({order["display_code"] for order in saved}) == 4
    for order in saved:
        assert order["display_code"] == order_display_code(order["id"])
        assert client.get(f"/device/orders/{order['client_order_uuid']}", headers=device).json()["display_code"] == order["display_code"]
