import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from test_orders import orders_api, payload  # shared real HTTP/database fixture
from app.core.config import get_settings
from app.models import BankTransaction, Order, PaymentAttempt


@pytest.fixture(params=["MB", "VietinBank"], ids=["mb", "vietinbank"])
def payment_api(orders_api, monkeypatch, request):
    settings = get_settings()
    for key, value in {"sepay_enabled": True, "sepay_bank": request.param, "sepay_account_number": "0000123456789",
                       "sepay_webhook_api_key": "payment-test-key", "sepay_payment_timeout_seconds": 300}.items():
        monkeypatch.setattr(settings, key, value)
    with Session(orders_api[1]) as db:
        baseline = {"receipt": db.scalar(select(func.max(BankTransaction.id))) or 0,
                    "attempt": db.scalar(select(func.max(PaymentAttempt.id))) or 0}
    baseline["revenue"] = orders_api[0].get("/dashboard/summary", headers=orders_api[2]).json()["revenue_by_method"]
    return (*orders_api, baseline)


def create(api):
    client, engine, auth, device, ids = api[:5]
    body = payload(ids)
    response = client.post("/device/orders", headers=device, json=body)
    assert response.status_code == 201, response.text
    order = response.json()
    base = "/device/orders/" + body["client_order_uuid"]
    return order, base


def qr(api, base, request_id=None):
    client, _, _, device, _ = api[:5]
    response = client.post(base + "/payments/qr", headers=device, json={"request_id": request_id or str(uuid4())})
    assert response.status_code == 200, response.text
    return response.json()


def webhook(attempt, **changes):
    qr_params = parse_qs(urlparse(attempt["qr_url"]).query)
    return {"id": uuid4().int % (2**52) + 1, "gateway": qr_params["bank"][0], "accountNumber": qr_params["acc"][0], "transferType": "in",
            "transferAmount": attempt["payment_amount"], "content": "BANK REF " + qr_params["des"][0] + " chuyen tien",
            "code": attempt["payment_code"], "referenceCode": "FT-TEST", "subAccount": "", "accumulated": 0,
            "transactionDate": datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S"), **changes}


def send(api, body, key="Apikey payment-test-key"):
    return api[0].post("/api/webhooks/sepay", headers={"Authorization": key}, json=body)


def state(api, base):
    response = api[0].get(base, headers=api[3])
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def receipts(api):
    with Session(api[1]) as db:
        return list(db.scalars(select(BankTransaction).where(BankTransaction.id > api[5]["receipt"]).order_by(BankTransaction.id)))


def test_cash_explicit_confirmation_offline_retry(payment_api):
    api = payment_api
    order, base = create(api)
    client, engine, auth, device, ids = api[:5]
    request = {"request_id": str(uuid4()), "confirmed": True}
    assert state(api, base)["payment_status"] == "unpaid"
    assert client.post(base + "/payments/cash/confirm", headers=device, json={"request_id": request["request_id"]}).status_code == 422
    assert client.post(base + "/payments/cash/confirm", headers=device, json={**request, "confirmed": False}).status_code == 422
    assert client.post(base + "/payments/cash/confirm", headers=device, json={**request, "confirmed": 1}).status_code == 422
    first = client.post(base + "/payments/cash/confirm", headers=device, json=request)
    assert first.status_code == 200, first.text
    assert client.post(base + "/payments/cash/confirm", headers=device, json=request).json() == first.json()
    assert state(api, base)["payment_method"] == "cash"
    assert state(api, base)["payment_status"] == "paid"
    assert state(api, base)["status"] == "confirmed"
    saved = client.get(base, headers=device).json()
    original = {"client_order_uuid": saved["client_order_uuid"], "session_id": "test-session", "device_id": "scale-test", "items": payload(ids)["items"]}
    assert client.post("/device/orders", headers=device, json=original).status_code == 200
    summary = client.get("/dashboard/summary", headers=auth).json()
    assert summary["revenue_by_method"] == {"cash": api[5]["revenue"]["cash"] + 65000, "qr": api[5]["revenue"]["qr"]}
    with Session(engine) as db:
        assert db.scalar(select(func.count(PaymentAttempt.id)).where(PaymentAttempt.id > api[5]["attempt"])) == 1


def test_qr_amount_encoding_unique_and_retry(payment_api):
    api = payment_api
    _, base = create(api)
    request_id = str(uuid4())
    first = qr(api, base, request_id)
    assert qr(api, base, request_id) == first
    query = parse_qs(urlparse(first["qr_url"]).query)
    bank = get_settings().sepay_bank
    description = "SEVQR " + first["payment_code"] if bank == "VietinBank" else first["payment_code"]
    assert urlparse(first["qr_url"]).scheme == "https" and urlparse(first["qr_url"]).netloc == "vietqr.app"
    assert query == {"acc": ["0000123456789"], "bank": [bank], "amount": ["65000"], "des": [description], "template": ["compact"]}
    assert (datetime.fromisoformat(first["expires_at"].replace("Z", "+00:00")) - datetime.fromisoformat(first["created_at"].replace("Z", "+00:00"))).total_seconds() == 300
    assert api[0].post(base + "/payments/qr", headers=api[3], json={"request_id": str(uuid4())}).status_code == 409
    _, base2 = create(api)
    second = qr(api, base2)
    assert second["payment_code"] != first["payment_code"]
    assert second["payment_amount"] == first["payment_amount"]
    assert api[0].post(base2 + "/payments/qr", headers=api[3], json={"request_id": request_id}).status_code == 409
    assert api[0].post(base2 + "/payments/qr", headers=api[3], json={"request_id": str(uuid4()), "amount": 1}).status_code == 422


def test_valid_and_duplicate_webhook_same_amount_orders(payment_api):
    api = payment_api
    _, base = create(api)
    _, base2 = create(api)
    attempt, other = qr(api, base), qr(api, base2)
    body = webhook(attempt)
    assert send(api, body).json() == {"success": True}
    assert send(api, body).json() == {"success": True}
    assert state(api, base)["payment_status"] == "paid"
    assert state(api, base)["sepay_transaction_id"] == body["id"]
    assert state(api, base2)["payment_status"] == "pending"
    assert len(receipts(api)) == 1
    assert json.loads(receipts(api)[0].raw_payload) == body
    assert api[0].get("/dashboard/summary", headers=api[2]).json()["revenue_by_method"] == {"cash": api[5]["revenue"]["cash"], "qr": api[5]["revenue"]["qr"] + 65000}
    # A distinct incoming transaction is not deduplicated by amount/reference/code.
    assert send(api, webhook(attempt, id=body["id"] + 1)).status_code == 200
    assert receipts(api)[-1].outcome == "double_payment"
    assert state(api, base)["payment_status"] == "paid"


@pytest.mark.parametrize("changes,outcome,status", [
    ({"transferAmount": 64000}, "underpaid", "needs_review"),
    ({"transferAmount": 66000}, "overpaid", "needs_review"),
    ({"accountNumber": "wrong"}, "wrong_account", "needs_review"),
    ({"code": "UNKNOWN", "content": "UNKNOWN"}, "unknown_code", "pending"),
    ({"code": "UNKNOWN"}, "ambiguous_code", "pending"),
    ({"transferType": "out"}, "outgoing", "pending"),
    ({"transactionDate": "2000-01-01 12:00:00"}, "invalid_bank_date", "needs_review"),
])
def test_discrepancies_persist_without_false_payment(payment_api, changes, outcome, status):
    api = payment_api
    _, base = create(api)
    attempt = qr(api, base)
    response = send(api, webhook(attempt, **changes))
    assert response.status_code == 200 and response.json() == {"success": True}
    assert state(api, base)["payment_status"] == status
    assert receipts(api)[0].outcome == outcome
    review = api[0].get("/payments/reconciliation", headers=api[2]).json()
    assert any(r["sepay_transaction_id"] == receipts(api)[0].sepay_transaction_id for r in review["items"]) == (outcome != "outgoing")


@pytest.mark.parametrize("key", ["wrong", "Bearer payment-test-key", "Apikey wrong", ""])
def test_invalid_webhook_key_no_writes(payment_api, key):
    _, base = create(payment_api)
    attempt = qr(payment_api, base)
    response = send(payment_api, webhook(attempt), key)
    assert response.status_code == 401 and response.json()["success"] is False
    assert receipts(payment_api) == []


def test_expiry_and_late_payment(payment_api):
    api = payment_api
    _, base = create(api)
    attempt = qr(api, base)
    with Session(api[1]) as db:
        db.get(PaymentAttempt, attempt["id"]).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    assert state(api, base)["payment_status"] == "expired"
    assert qr(api, base, attempt["request_id"])["id"] == attempt["id"]
    assert send(api, webhook(attempt)).status_code == 200
    assert receipts(api)[0].outcome == "after_expiry"
    assert state(api, base)["payment_status"] == "needs_review"
    assert api[0].post(base + "/payments/qr", headers=api[3], json={"request_id": str(uuid4())}).status_code == 409


def test_cancel_retry_and_late_payment(payment_api):
    api = payment_api
    _, base = create(api)
    first = qr(api, base)
    url = base + f"/payments/{first['id']}/cancel"
    assert api[0].post(url, headers=api[3]).json()["payment_status"] == "cancelled"
    assert api[0].post(url, headers=api[3]).json()["payment_status"] == "cancelled"
    second = qr(api, base)
    assert second["payment_code"] != first["payment_code"]
    assert len(api[0].get(base + "/payments", headers=api[3]).json()) == 2
    assert send(api, webhook(first)).status_code == 200
    assert receipts(api)[0].outcome == "after_cancellation"
    assert state(api, base)["payment_status"] == "needs_review"
    assert state(api, base)["payment_code"] == second["payment_code"]


def test_cash_switch_and_late_qr(payment_api):
    api = payment_api
    order, base = create(api)
    first = qr(api, base)
    # Existing Admin action cannot bypass QR verification.
    assert api[0].patch(f"/orders/{order['id']}", headers=api[2], json={"action": "pay"}).status_code == 409
    request = {"request_id": str(uuid4()), "confirmed": True}
    assert api[0].post(base + "/payments/cash/confirm", headers=api[3], json=request).status_code == 200
    assert send(api, webhook(first)).status_code == 200
    assert receipts(api)[0].outcome == "double_payment"
    assert state(api, base)["payment_method"] == "cash"
    assert state(api, base)["payment_status"] == "paid"


def test_cancel_whole_order_and_permissions(payment_api):
    api = payment_api
    order, base = create(api)
    attempt = qr(api, base)
    for path in ("", "/payments"):
        assert api[0].get(base + path).status_code == 401
    for path, body in (("/payments/qr", {"request_id": str(uuid4())}), ("/payments/cash/confirm", {"request_id": str(uuid4()), "confirmed": True}), (f"/payments/{attempt['id']}/cancel", None)):
        assert api[0].post(base + path, json=body).status_code == 401
    assert api[0].get("/payments/reconciliation", headers=api[3]).status_code == 401
    assert api[0].patch(f"/orders/{order['id']}", headers=api[2], json={"action": "cancel"}).status_code == 200
    assert send(api, webhook(attempt)).status_code == 200
    assert receipts(api)[0].outcome == "after_cancellation"
    assert state(api, base)["status"] == "cancelled"


def test_content_fallback_and_disabled_and_snapshot_validation(payment_api, monkeypatch):
    api = payment_api
    order, base = create(api)
    monkeypatch.setattr(get_settings(), "sepay_enabled", False)
    response = api[0].post(base + "/payments/qr", headers=api[3], json={"request_id": str(uuid4())})
    assert response.status_code == 503
    monkeypatch.setattr(get_settings(), "sepay_enabled", True)
    attempt = qr(api, base)
    assert send(api, webhook(attempt, code=None)).status_code == 200
    assert state(api, base)["payment_status"] == "paid"
    order2, base2 = create(api)
    with Session(api[1]) as db:
        db.get(Order, order2["id"]).total_amount_vnd = 1
        db.commit()
    assert api[0].post(base2 + "/payments/qr", headers=api[3], json={"request_id": str(uuid4())}).status_code == 409


@pytest.mark.parametrize("change", [{"id": True}, {"transferAmount": 1.5}, {"transferAmount": -1}, {"transactionDate": "bad"}, {"id": "12"}])
def test_invalid_bank_payload(payment_api, change):
    _, base = create(payment_api)
    assert send(payment_api, webhook(qr(payment_api, base), **change)).status_code == 422
    assert receipts(payment_api) == []


def test_postgresql_concurrent_webhooks(payment_api):
    api = payment_api
    if api[1].dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks require TEST_ORDER_DATABASE_URL")
    _, base = create(api)
    attempt = qr(api, base)
    body = webhook(attempt)
    barrier = Barrier(2)
    def call():
        barrier.wait(timeout=10)
        return send(api, body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: call(), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert sum(r.sepay_transaction_id == body["id"] for r in receipts(api)) == 1
    assert state(api, base)["payment_status"] == "paid"


@pytest.mark.parametrize("method,same_id", [("qr", True), ("qr", False), ("cash", True)])
def test_postgresql_concurrent_payment_requests(payment_api, method, same_id):
    api = payment_api
    if api[1].dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks require TEST_ORDER_DATABASE_URL")
    _, base = create(api)
    barrier = Barrier(2)
    request_id = str(uuid4())
    def call(index):
        body = {"request_id": request_id if same_id or index == 0 else str(uuid4())}
        if method == "cash":
            body["confirmed"] = True
        barrier.wait(timeout=10)
        return api[0].post(base + ("/payments/qr" if method == "qr" else "/payments/cash/confirm"), headers=api[3], json=body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(call, range(2)))
    assert sorted(r.status_code for r in responses) == ([200, 200] if same_id else [200, 409])
    if same_id:
        assert responses[0].json()["id"] == responses[1].json()["id"]
    assert len(api[0].get(base + "/payments", headers=api[3]).json()) == 1


def test_postgresql_two_distinct_bank_transfers(payment_api):
    api = payment_api
    if api[1].dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks require TEST_ORDER_DATABASE_URL")
    _, base = create(api)
    attempt = qr(api, base)
    barrier = Barrier(2)
    def call(_):
        body = webhook(attempt)
        barrier.wait(timeout=10)
        return send(api, body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(call, range(2)))
    assert [r.status_code for r in responses] == [200, 200]
    assert sorted(r.outcome for r in receipts(api)) == ["double_payment", "matched"]
    assert state(api, base)["payment_status"] == "paid"


def test_bank_receipt_failure_rolls_back_payment(payment_api):
    from sqlalchemy import event
    api = payment_api
    _, base = create(api)
    attempt = qr(api, base)
    body = webhook(attempt)
    def fail(*args):
        raise RuntimeError("Deliberate bank insert failure")
    event.listen(BankTransaction, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="Deliberate bank"):
            send(api, body)
    finally:
        event.remove(BankTransaction, "before_insert", fail)
    assert receipts(api) == []
    assert state(api, base)["payment_status"] == "pending"
    assert send(api, body).json() == {"success": True}
    assert state(api, base)["payment_status"] == "paid"


def test_restricted_tunnel_app():
    from fastapi.testclient import TestClient
    from app.webhook_main import app as webhook_app
    with TestClient(webhook_app) as client:
        for path in ("/", "/docs", "/openapi.json", "/orders", "/products", "/device/orders", "/auth/login", "/health"):
            assert client.get(path).status_code == 404


def test_admin_payment_filters_and_expiration(payment_api):
    api = payment_api
    order, base = create(api)
    attempt = qr(api, base)
    with Session(api[1]) as db:
        db.get(PaymentAttempt, attempt["id"]).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    response = api[0].get("/orders", headers=api[2], params={"display_code": order["display_code"], "payment_method": "qr", "payment_status": "expired"})
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["payment_status"] == "expired"
    assert api[0].get(f"/payments/orders/{order['id']}/history", headers=api[2]).json()[0]["id"] == attempt["id"]
