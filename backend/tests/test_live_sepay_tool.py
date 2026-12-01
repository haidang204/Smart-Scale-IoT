"""Live-test tooling exercised ONLY through the isolated orders/payment fixture."""
from copy import deepcopy
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN
import json

import httpx
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from test_payments import orders_api, payment_api, webhook, send
from app.models import Order, PaymentAttempt, Product
from scripts import live_sepay_test as tool


class DeviceClient:
    def __init__(self, api):
        self.api = api
        self.lose_order_response = False
        self.lose_qr_response = False

    def request(self, method, path, **kwargs):
        response = self.api[0].request(method, path, headers=self.api[3], **kwargs)
        if method == "POST" and path == "/device/orders" and self.lose_order_response:
            self.lose_order_response = False
            raise httpx.ReadTimeout("Synthetic response loss after order commit")
        if method == "POST" and path.endswith("/payments/qr") and self.lose_qr_response:
            self.lose_qr_response = False
            raise httpx.ReadTimeout("Synthetic response loss after QR commit")
        return response


@pytest.fixture(autouse=True)
def live_carrot(orders_api):
    from uuid import uuid4
    with Session(orders_api[1]) as db:
        db.add(Product(code="live_carrot_" + uuid4().hex, name="Cà rốt", ai_label="carrot", price_per_kg=10000))
        db.commit()


@pytest.mark.parametrize("name,label", [("Cà rốt", None), ("cà rốt", None), ("Carrot", "carrot")])
def test_exact_2000_selection(name, label):
    product = {"product_id": 1, "name": name, "ai_label": label, "price_per_kg_vnd": 10000}
    choice = tool.choose_product([product])
    assert (Decimal(choice["weight_g"]) * product["price_per_kg_vnd"] / 1000).quantize(Decimal(1), rounding=ROUND_HALF_EVEN) == 2000
    assert choice["weight_g"] == "200" and choice["price_per_kg_vnd"] == 10000


@pytest.mark.parametrize("name,price", [("Cà rốt", 20000), ("Banana", 10000), ("Cà rốt", 0)])
def test_other_product_or_price_refused(name, price):
    with pytest.raises(tool.Stop):
        tool.choose_product([{"product_id": 1, "name": name, "price_per_kg_vnd": price}])


def test_free_catalog_refuses_without_creating_state():
    with pytest.raises(tool.Stop):
        tool.choose_product([{"product_id": 1, "name": "Free", "price_per_kg_vnd": 0}])


def test_state_lock_prevents_two_operators(tmp_path):
    path = tmp_path / "state.json"
    with tool.exclusive(path):
        with pytest.raises(tool.Stop):
            with tool.exclusive(path):
                pytest.fail("Second process lock unexpectedly acquired")
    with tool.exclusive(path):
        pass


def test_plan_persists_both_ids_without_any_order(orders_api, tmp_path):
    client = DeviceClient(orders_api)
    path = tmp_path / "state.json"
    with Session(orders_api[1]) as db:
        before = db.scalar(select(func.count()).select_from(Order))
    first = tool.load_or_prepare(client, path)
    second = tool.load_or_prepare(client, path)
    assert first == second
    assert first["payload"]["session_id"].startswith("live-sepay-test-")
    assert first["payload"]["device_id"] == "windows-live-sepay-test"
    assert first["request_id"] != first["payload"]["client_order_uuid"]
    with Session(orders_api[1]) as db:
        assert db.scalar(select(func.count()).select_from(Order)) == before


@pytest.mark.parametrize("loss", ["order", "qr"])
def test_response_loss_reuses_order_and_attempt_ids(payment_api, tmp_path, loss):
    client = DeviceClient(payment_api)
    path = tmp_path / "state.json"
    state = tool.load_or_prepare(client, path)
    setattr(client, "lose_" + loss + "_response", True)
    with pytest.raises(httpx.ReadTimeout):
        tool.create_checkout(client, state, path)
    restored = json.loads(path.read_text(encoding="utf-8"))
    result = tool.create_checkout(client, restored, path)
    replay = tool.create_checkout(client, result, path)
    assert replay["order"]["total_amount_vnd"] == 2000
    assert replay["order"]["payment_status"] == "pending"
    assert replay["payment"]["request_id"] == state["request_id"]
    with Session(payment_api[1]) as db:
        orders = list(db.scalars(select(Order).where(Order.client_order_uuid == state["payload"]["client_order_uuid"])))
        assert len(orders) == 1
        assert db.scalar(select(func.count()).select_from(PaymentAttempt).where(PaymentAttempt.order_id == orders[0].id)) == 1


def test_price_change_stops_before_qr_and_keeps_identity(payment_api, tmp_path):
    client = DeviceClient(payment_api)
    path = tmp_path / "state.json"
    state = tool.load_or_prepare(client, path)
    with Session(payment_api[1]) as db:
        product = db.get(Product, state["selection"]["product_id"])
        product.price_per_kg = 20000  # Isolated fixture only; emulate a stale catalog.
        db.commit()
    tool.save(path, state)
    with pytest.raises(tool.Stop, match="409"):
        tool.create_checkout(client, state, path)
    assert "payment" not in json.loads(path.read_text(encoding="utf-8"))


def test_expiry_does_not_create_replacement_attempt(payment_api, tmp_path):
    client = DeviceClient(payment_api)
    path = tmp_path / "state.json"
    state = tool.create_checkout(client, tool.load_or_prepare(client, path), path)
    with Session(payment_api[1]) as db:
        payment = db.get(PaymentAttempt, state["payment"]["id"])
        payment.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    state = tool.create_checkout(client, state, path)
    assert state["order"]["payment_status"] == "expired"
    assert state["payment"]["request_id"] == state["request_id"]
    with Session(payment_api[1]) as db:
        assert db.scalar(select(func.count()).select_from(PaymentAttempt).where(PaymentAttempt.order_id == state["order"]["id"])) == 1


def test_paid_poll_and_duplicate_receipt_only_count_revenue_once(payment_api, tmp_path):
    client = DeviceClient(payment_api)
    path = tmp_path / "state.json"
    state = tool.create_checkout(client, tool.load_or_prepare(client, path), path)
    # Synthetic webhook is sent only to the isolated FastAPI/database fixture.
    body = webhook(state["payment"], code=None)
    assert send(payment_api, body).status_code == 200
    assert send(payment_api, body).status_code == 200
    tool.poll(client, state, path)
    first = state["paid_observed_at"]
    tool.poll(client, state, path)
    assert state["paid_observed_at"] == first
    assert state["order"]["payment_status"] == "paid"
    revenue = payment_api[0].get("/dashboard/summary", headers=payment_api[2]).json()["revenue_by_method"]
    assert revenue["qr"] - payment_api[5]["revenue"]["qr"] == 2000


@pytest.mark.parametrize("payment_api", ["VietinBank"], indirect=True)
def test_vietinbank_url_validation_and_safe_display(payment_api, tmp_path):
    client = DeviceClient(payment_api)
    state = tool.create_checkout(client, tool.load_or_prepare(client, tmp_path / "state.json"), tmp_path / "state.json")
    tool.validate_qr_url(state["payment"], "0000123456789")
    display = json.dumps(tool.summary(state))
    assert "SEVQR SS" in display
    assert "0000123456789" not in display
    assert "qr_url" not in display and "payment-test-key" not in display
    bad = deepcopy(state["payment"])
    bad["qr_url"] = bad["qr_url"].replace("vietqr.app", "example.com")
    with pytest.raises(tool.Stop):
        tool.validate_qr_url(bad, "0000123456789")


@pytest.mark.parametrize("answer", ["NO", "TAO 1 DON 1000 VND"])
def test_start_without_typed_confirmation_sends_no_post(orders_api, tmp_path, monkeypatch, answer):
    client = DeviceClient(orders_api)
    path = tmp_path / "state.json"
    prepared = tool.load_or_prepare(client, path)
    monkeypatch.setattr(tool, "STATE", path)
    monkeypatch.setattr(tool, "environment_check", lambda: None)
    monkeypatch.setattr(tool, "exclusive", lambda: nullcontext())
    monkeypatch.setattr(tool, "load_or_prepare", lambda *_: prepared)
    monkeypatch.setattr("builtins.input", lambda *_: answer)
    monkeypatch.setattr(tool.sys, "argv", ["live_sepay_test", "start"])
    monkeypatch.setattr(tool, "create_checkout", lambda *_: pytest.fail("POST path reached without consent"))
    assert tool.main() == 0
    assert "order" not in json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("payment_api", ["VietinBank"], indirect=True)
def test_local_browser_checkout_is_read_only_and_hides_private_url(payment_api, tmp_path, monkeypatch):
    client = DeviceClient(payment_api)
    path = tmp_path / "state.json"
    state = tool.create_checkout(client, tool.load_or_prepare(client, path), path)
    monkeypatch.setattr(tool, "download_verified_qr", lambda *_: b"synthetic-png")

    def inspect_browser(url):
        with httpx.Client(trust_env=False) as browser:
            page = browser.get(url)
            assert page.status_code == 200 and "SEVQR" not in page.text  # dynamic status is separate
            status = browser.get(url + "status")
            assert status.json()["payment_status"] == "pending"
            assert status.json()["transfer_content"] == "SEVQR " + state["payment"]["payment_code"]
            assert "0000123456789" not in status.text and "qr_url" not in status.text
            assert browser.get(url + "qr.png").content == b"synthetic-png"
            assert browser.get(url + "state.json").status_code == 404
            assert browser.get(url, headers={"Host": "untrusted.example"}).status_code == 403
        return True

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(tool.webbrowser, "open", inspect_browser)
    monkeypatch.setattr(tool.time, "sleep", interrupt)
    tool.show_browser(client, state, "0000123456789", path)


def test_postgres_readonly_audit_reports_real_fields_once(payment_api, tmp_path, monkeypatch):
    if payment_api[1].dialect.name != "postgresql":
        pytest.skip("PostgreSQL READ ONLY audit exercised in dedicated PG database")
    import app.core.database
    monkeypatch.setattr(app.core.database, "engine", payment_api[1])
    monkeypatch.setattr(tool, "DIRECTORY", tmp_path)
    client = DeviceClient(payment_api)
    path = tmp_path / "state.json"
    state = tool.load_or_prepare(client, path)
    state["revenue_before"] = tool.revenue_baseline()
    tool.create_checkout(client, state, path)
    body = webhook(state["payment"], code=None)
    assert send(payment_api, body).status_code == 200
    assert send(payment_api, body).status_code == 200
    tool.poll(client, state, path)
    report = tool.audit(state)
    assert report["order_uuid_rows"] == report["attempt_count"] == 1
    assert report["payment_status"] == report["attempt_status"] == "paid"
    assert report["test_order_revenue_vnd"] == 2000
    assert report["revenue_now"]["qr_revenue"] - report["revenue_before"]["qr_revenue"] == 2000
    assert len(report["receipts"]) == 1
    receipt = report["receipts"][0]
    assert receipt["rows_for_sepay_id"] == 1
    assert receipt["account_matches_attempt"] and receipt["amount_matches"] and receipt["unique_expected_code"]
    assert receipt["code_field_null"] and receipt["db_receipt_to_paid_poll_seconds"] >= 0
    assert "0000123456789" not in json.dumps(report)


def legacy_state(api, path, create=True, qr=True):
    client = DeviceClient(api)
    state = tool.load_or_prepare(client, path)
    state["selection"].update(amount_vnd=1000, weight_g="100")
    state["payload"]["items"][0]["weight_g"] = "100"
    if create:
        state["order_post_started_at"] = tool.now()
        state["order"] = tool.request(client, "POST", "/device/orders", json=state["payload"])
        if qr:
            state["payment"] = tool.request(client, "POST", "/device/orders/" + state["payload"]["client_order_uuid"] + "/payments/qr", json={"request_id": state["request_id"]})
    tool.save(path, state)
    return client, state


def cancel_api(api):
    return lambda order_id: api[0].patch(f"/orders/{order_id}", headers=api[2], json={"action": "cancel"}).raise_for_status().json()


@pytest.mark.parametrize("phase", ["pending", "unpaid", "expired", "cancelled"])
def test_retire_1000_via_apis_keeps_history_and_creates_no_new_order(payment_api, tmp_path, phase):
    path = tmp_path / "state.json"
    client, old = legacy_state(payment_api, path, qr=phase != "unpaid")
    if phase == "expired":
        with Session(payment_api[1]) as db:
            db.get(PaymentAttempt, old["payment"]["id"]).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
    if phase == "cancelled":
        cancel_api(payment_api)(old["order"]["id"])
    with Session(payment_api[1]) as db:
        count = db.scalar(select(func.count()).select_from(Order))
    new = tool.retire_legacy(client, path, receipt_check=lambda *_: 0, cancel_order=cancel_api(payment_api))
    assert new["selection"]["amount_vnd"] == 2000 and new["selection"]["weight_g"] == "200"
    assert new["payload"]["client_order_uuid"] != old["payload"]["client_order_uuid"]
    assert new["request_id"] != old["request_id"] and "order" not in new and "payment" not in new
    archive = json.loads((path.parent / new["previous_state_archive"]).read_text(encoding="utf-8"))
    assert archive["original_state"]["payload"] == old["payload"]
    assert archive["order"]["status"] == "cancelled"
    with Session(payment_api[1]) as db:
        assert db.scalar(select(func.count()).select_from(Order)) == count
        assert db.get(Order, old["order"]["id"]).status == "cancelled"
        if phase != "unpaid":
            assert db.get(PaymentAttempt, old["payment"]["id"]).payment_status in ("expired", "cancelled")
    assert tool.retire_legacy(client, path) == new  # no new identity on repeat


@pytest.mark.parametrize("situation", ["paid", "underpaid", "receipt", "unknown_lookup"])
def test_legacy_received_or_uncertain_stops_without_replacement(payment_api, tmp_path, situation):
    path = tmp_path / "state.json"
    client, old = legacy_state(payment_api, path, create=situation != "unknown_lookup")
    if situation in ("paid", "underpaid"):
        body = webhook(old["payment"])
        if situation == "underpaid":
            body["transferAmount"] = 900
        assert send(payment_api, body).status_code == 200
    if situation == "unknown_lookup":
        old["order_post_started_at"] = tool.now()
        tool.save(path, old)
    with pytest.raises(tool.Stop):
        tool.retire_legacy(client, path, receipt_check=lambda *_: int(situation == "receipt"),
                           cancel_order=lambda *_: pytest.fail("Uncertain/received order was cancelled"))
    assert json.loads(path.read_text(encoding="utf-8"))["payload"] == old["payload"]


def test_pristine_legacy_plan_can_be_archived_without_any_post(payment_api, tmp_path):
    path = tmp_path / "state.json"
    client, old = legacy_state(payment_api, path, create=False)
    with pytest.raises(tool.Stop, match="retire-1000"):
        tool.load_or_prepare(client, path)
    new = tool.retire_legacy(client, path, cancel_order=lambda *_: pytest.fail("No order to cancel"))
    assert new["selection"]["amount_vnd"] == 2000 and "order" not in new
    assert json.loads((path.parent / new["previous_state_archive"]).read_text(encoding="utf-8"))["original_state"] == old


def test_cancel_response_loss_can_resume_with_original_ids(payment_api, tmp_path):
    path = tmp_path / "state.json"
    client, old = legacy_state(payment_api, path)
    original_request = client.request
    lost = [False]

    def lose_once(method, url, **kwargs):
        response = original_request(method, url, **kwargs)
        if method == "POST" and url.endswith("/cancel") and not lost[0]:
            lost[0] = True
            raise httpx.ReadTimeout("Synthetic cancellation response loss")
        return response

    client.request = lose_once
    with pytest.raises(httpx.ReadTimeout):
        tool.retire_legacy(client, path, receipt_check=lambda *_: 0, cancel_order=cancel_api(payment_api))
    assert json.loads(path.read_text(encoding="utf-8"))["request_id"] == old["request_id"]
    new = tool.retire_legacy(client, path, receipt_check=lambda *_: 0, cancel_order=cancel_api(payment_api))
    assert new["selection"]["amount_vnd"] == 2000


def test_late_bank_receipt_blocks_new_checkout_after_retirement(payment_api, tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    client, old = legacy_state(payment_api, path)
    new = tool.retire_legacy(client, path, receipt_check=lambda *_: 0, cancel_order=cancel_api(payment_api))
    assert send(payment_api, webhook(old["payment"])).status_code == 200
    monkeypatch.setattr(tool, "legacy_receipts", lambda *_: 1)
    with pytest.raises(tool.Stop, match="reconciliation"):
        tool.create_checkout(client, new, path)
    assert "order_post_started_at" not in json.loads(path.read_text(encoding="utf-8"))


def test_1000_qr_is_rejected_even_with_consistent_url(payment_api, tmp_path):
    path = tmp_path / "state.json"
    _, old = legacy_state(payment_api, path)
    with pytest.raises(tool.Stop, match="QR URL"):
        tool.validate_qr_url(old["payment"], "0000123456789")
