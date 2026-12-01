"""Operator-driven ONE live QR checkout. Never run start unattended.

check/plan/audit are read-only. start requires a typed confirmation; watch never
creates orders/attempts. State and images stay in the ignored .runtime folder.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import unicodedata
from urllib.parse import parse_qs, urlparse
from uuid import uuid4
import webbrowser

import httpx

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / ".runtime/live-sepay"
STATE = DIRECTORY / "state.json"
PUBLIC = os.environ.get("SMART_SCALE_TEST_PUBLIC_URL", "https://webhook.example.invalid")
TERMINAL = {"paid", "expired", "cancelled", "needs_review"}
TEST_AMOUNT = 2000
TEST_PRICE = 10000
TEST_WEIGHT = Decimal("200")
CONFIRMATION = "TAO 1 DON 2000 VND"


class Stop(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


@contextmanager
def exclusive(path=STATE):
    """OS releases this lock on crash; no stale-lock bypass or PID races."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as handle:
        handle.seek(0)
        handle.write(b"0")
        handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("Another live-test process owns this state; use its browser window.") from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def choose_product(products):
    candidates = []
    for product in products:
        name = "".join(c for c in unicodedata.normalize("NFD", product["name"]).casefold() if not unicodedata.combining(c))
        carrot = product.get("ai_label") == "carrot" or " ".join(name.split()) == "ca rot"
        if carrot and product["price_per_kg_vnd"] == TEST_PRICE:
            candidates.append((product["product_id"], product))
    if not candidates:
        raise Stop("Active carrot at 10000 VND/kg required for 200 g / 2000 VND; no prices changed.")
    _, product = min(candidates, key=lambda candidate: candidate[0])
    return {"product_id": product["product_id"], "name": product["name"],
            "price_per_kg_vnd": TEST_PRICE, "weight_g": str(TEST_WEIGHT), "amount_vnd": TEST_AMOUNT}


def validate_plan(state):
    selection = state["selection"]
    items = state["payload"]["items"]
    if not (selection["amount_vnd"] == TEST_AMOUNT and selection["price_per_kg_vnd"] == TEST_PRICE
            and Decimal(selection["weight_g"]) == TEST_WEIGHT and len(items) == 1
            and items[0]["product_id"] == selection["product_id"]
            and Decimal(str(items[0]["weight_g"])) == TEST_WEIGHT
            and items[0]["expected_price_per_kg_vnd"] == TEST_PRICE):
        raise Stop("Expected 200 g carrot / 2000 VND. Legacy state requires retire-1000; never overwrite its UUID.")


def load_or_prepare(client, path=STATE):
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
        validate_plan(state)
        verify_previous_retirement(client, state, path)
        return state
    selection = choose_product(request(client, "GET", "/device/order-products"))
    identity = str(uuid4())
    state = {"version": 1, "prepared_at": now(), "selection": selection,
             "request_id": str(uuid4()), "payload": {
                 "client_order_uuid": identity, "session_id": "live-sepay-test-" + identity,
                 "device_id": "windows-live-sepay-test", "items": [{
                     "product_id": selection["product_id"], "weight_g": selection["weight_g"],
                     "expected_price_per_kg_vnd": selection["price_per_kg_vnd"], "additions_count": 1}]}}
    save(path, state)  # Persist BOTH IDs and immutable request BEFORE any POST.
    return state


def legacy_receipts(state, order, attempts):
    """Conservatively block replacement on ANY related bank receipt."""
    from sqlalchemy import select, func, or_, text
    from app.core.database import engine
    from app.models import BankTransaction
    codes = {p["payment_code"] for p in attempts if p.get("payment_code")}
    if state.get("payment", {}).get("payment_code"):
        codes.add(state["payment"]["payment_code"])
    conditions = [BankTransaction.payment_attempt_id.in_([p["id"] for p in attempts])]
    for code in codes:
        conditions += [BankTransaction.code == code, BankTransaction.content.contains(code)]
    with engine.connect() as connection:
        if connection.dialect.name != "postgresql":
            raise Stop("Operating reconciliation requires PostgreSQL READ ONLY.")
        connection.execute(text("SET TRANSACTION READ ONLY"))
        return connection.execute(select(func.count()).select_from(BankTransaction).where(or_(*conditions))).scalar_one()


def verify_previous_retirement(client, state, path=STATE):
    if not state.get("previous_state_archive"):
        return
    archive = (path.parent / state["previous_state_archive"]).resolve()
    if not archive.is_relative_to(path.parent.resolve()):
        raise Stop("Invalid previous-state archive path.")
    record = json.loads(archive.read_text(encoding="utf-8"))
    original = record["original_state"]
    base = "/device/orders/" + original["payload"]["client_order_uuid"]
    response = client.request("GET", base)
    if response.status_code == 404 and record.get("order") is None:
        return
    if response.status_code != 200:
        raise Stop("Cannot recheck retired order; new checkout blocked.")
    order = response.json()
    attempts = request(client, "GET", base + "/payments")
    if (order["status"] != "cancelled" or order["payment_status"] in ("paid", "needs_review")
            or order.get("paid_at") or order.get("sepay_transaction_id")
            or any(p["payment_status"] not in ("expired", "cancelled") or p.get("paid_at") or p.get("sepay_transaction_id") for p in attempts)
            or legacy_receipts(original, order, attempts)):
        raise Stop("Retired 1000 VND order has money or uncertain state; new checkout blocked for reconciliation.")


def admin_cancel(order_id):
    from sqlalchemy import select, text
    from app.core.database import engine
    from app.core.security import create_access_token
    from app.models import Admin
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        admin_id = connection.execute(select(Admin.id).order_by(Admin.id)).scalar()
    if admin_id is None:
        raise Stop("Existing Admin required to cancel the old test order via API.")
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=15,
                      headers={"Authorization": "Bearer " + create_access_token(admin_id)}) as client:
        return request(client, "PATCH", f"/orders/{order_id}", json={"action": "cancel"})


def retire_legacy(client, path=STATE, receipt_check=None, cancel_order=None):
    """Only cancels the known 1000 VND checkout; NEVER creates an order/QR.

    Caller holds the state lock. Archive precedes API mutations. On any uncertainty
    the old state/IDs remain current; rerunning resumes idempotent cancellation.
    """
    receipt_check = receipt_check or legacy_receipts
    cancel_order = cancel_order or admin_cancel
    state = json.loads(path.read_text(encoding="utf-8"))
    if state["selection"]["amount_vnd"] == TEST_AMOUNT:
        validate_plan(state)
        return state
    if state["selection"]["amount_vnd"] != 1000:
        raise Stop("Unexpected legacy amount; manual reconciliation required.")
    base = "/device/orders/" + state["payload"]["client_order_uuid"]
    response = client.request("GET", base)
    order, attempts = None, []
    if response.status_code == 404:
        if any(state.get(key) for key in ("order_post_started_at", "order", "qr_post_started_at", "payment")):
            raise Stop("Old POST may have committed but order lookup is 404; state retained, investigate before replacement.")
    elif response.status_code == 200:
        order = response.json()
        if not (order["total_amount_vnd"] == 1000 and order["session_id"] == state["payload"]["session_id"]
                and order["device_id"] == "windows-live-sepay-test"
                and order["session_id"].startswith("live-sepay-test-")):
            raise Stop("Old order identity/amount is inconsistent; no cancellation performed.")
        attempts = request(client, "GET", base + "/payments")
    else:
        raise Stop("Cannot establish old order status; no replacement prepared.")

    def unpaid(current, history):
        allowed = {"unpaid", "pending", "expired", "cancelled"}
        if (current["payment_status"] not in allowed or current.get("paid_at") or current.get("sepay_transaction_id")
                or any(p["payment_method"] != "qr" or p["payment_status"] not in allowed
                       or p.get("paid_at") or p.get("sepay_transaction_id") for p in history)
                or receipt_check(state, current, history)):
            raise Stop("Old order has received money or requires review; STOP, keep state and history.")

    if order:
        unpaid(order, attempts)
    archive = path.parent / "history" / (state["payload"]["client_order_uuid"] + ".json")
    if not archive.exists():
        save(archive, {"original_state": state, "archived_at": now()})
    if order:
        for attempt in attempts:
            if attempt["payment_status"] == "pending":
                request(client, "POST", base + f"/payments/{attempt['id']}/cancel")
        current = request(client, "GET", base)
        unpaid(current, request(client, "GET", base + "/payments"))
        cancel_order(order["id"])
        order = request(client, "GET", base)
        attempts = request(client, "GET", base + "/payments")
        unpaid(order, attempts)
        if order["status"] != "cancelled" or any(p["payment_status"] == "pending" for p in attempts):
            raise Stop("Cancellation not confirmed; old state retained.")
    record = json.loads(archive.read_text(encoding="utf-8"))
    record.update(retired_at=now(), order=order, attempts=attempts, related_receipts=0,
                  reason="Bank minimum 2000 VND; original order/attempts retained")
    save(archive, record)
    # Build fresh local IDs only after verified retirement; no business POST here.
    selection = choose_product(request(client, "GET", "/device/order-products"))
    identity = str(uuid4())
    replacement = {"version": 2, "prepared_at": now(), "selection": selection, "request_id": str(uuid4()),
        "previous_state_archive": str(archive.relative_to(path.parent)), "payload": {
            "client_order_uuid": identity, "session_id": "live-sepay-test-" + identity,
            "device_id": "windows-live-sepay-test", "items": [{"product_id": selection["product_id"],
                "weight_g": selection["weight_g"], "expected_price_per_kg_vnd": TEST_PRICE, "additions_count": 1}]}}
    save(path, replacement)
    return replacement


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    if response.status_code not in (200, 201):
        # Never print response bodies/URLs/HTTP exceptions: they can contain secrets.
        raise Stop(f"Device API HTTP {response.status_code}; state retained. Do not delete state or change IDs.")
    return response.json()


def summary(state):
    order = state.get("order", {})
    payment = state.get("payment", {})
    status = order.get("payment_status", "not_created")
    return {"order_code": order.get("order_code"), "display_code": order.get("display_code"),
            "amount_vnd": order.get("total_amount_vnd", state["selection"]["amount_vnd"]),
            "payment_status": status, "payment_code": payment.get("payment_code"),
            "transfer_content": "SEVQR " + payment["payment_code"] if payment.get("payment_code") else None,
            "expires_at": payment.get("expires_at"), "paid_at": order.get("paid_at"),
            "sepay_transaction_id": order.get("sepay_transaction_id"),
            "last_poll_at": state.get("last_poll_at"), "poll_error": state.get("poll_error"),
            "paid_observed_at": state.get("paid_observed_at")}


def create_checkout(client, state, path=STATE):
    """Caller must hold lock and get operator consent. Replays immutable IDs."""
    validate_plan(state)
    verify_previous_retirement(client, state, path)
    if not state.get("order"):
        state["order_post_started_at"] = state.get("order_post_started_at", now())
        save(path, state)
        state["order"] = request(client, "POST", "/device/orders", json=state["payload"])
        save(path, state)
    order = state["order"]
    if order["total_amount_vnd"] != TEST_AMOUNT:
        raise Stop("Backend amount differs from confirmed amount; QR not requested.")
    base = "/device/orders/" + state["payload"]["client_order_uuid"]
    current = request(client, "GET", base)
    state["order"] = current
    save(path, state)
    if current["payment_status"] in TERMINAL:
        return state
    if not state.get("payment"):
        state["qr_post_started_at"] = state.get("qr_post_started_at", now())
        save(path, state)
        state["payment"] = request(client, "POST", base + "/payments/qr", json={"request_id": state["request_id"]})
        save(path, state)
    return poll(client, state, path)


def poll(client, state, path=STATE):
    order = request(client, "GET", "/device/orders/" + state["payload"]["client_order_uuid"])
    observed = now()
    state.update(order=order, last_poll_at=observed, poll_error=None)
    if order["payment_status"] == "paid" and not state.get("paid_observed_at"):
        state["paid_observed_at"] = observed
    save(path, state)
    return state


def validate_qr_url(payment, account):
    parsed = urlparse(payment["qr_url"])
    query = parse_qs(parsed.query)
    code = payment["payment_code"]
    valid = (parsed.scheme == "https" and parsed.netloc == "vietqr.app" and parsed.path == "/img"
             and payment["payment_amount"] == TEST_AMOUNT
             and re.fullmatch(r"SS[0-9]{24}", code or "")
             and query == {"bank": ["VietinBank"], "acc": [account], "amount": [str(payment["payment_amount"])],
                           "des": ["SEVQR " + code], "template": ["compact"]})
    if not valid:
        raise Stop("QR URL/account/bank/amount/description validation failed; QR hidden.")


def download_verified_qr(payment, account):
    from PIL import Image
    import zxingcpp
    from scripts.check_sepay_runtime import parse_tlv
    validate_qr_url(payment, account)
    with httpx.Client(timeout=20, trust_env=False) as client:
        response = client.get(payment["qr_url"])
    if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/"):
        raise Stop("QR image download failed; existing attempt retained.")
    image = Image.open(BytesIO(response.content))
    codes = zxingcpp.read_barcodes(image)
    if len(codes) != 1:
        raise Stop("QR image cannot be decoded uniquely; QR hidden.")
    payload = codes[0].text
    fields = parse_tlv(payload)
    decoded_account = parse_tlv(parse_tlv(fields["38"])["01"])
    crc = 0xFFFF
    for byte in payload[:-4].encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    if not (decoded_account == {"00": "970415", "01": account}
            and Decimal(fields["54"]) == payment["payment_amount"] and fields["53"] == "704"
            and parse_tlv(fields["62"])["08"] == "SEVQR " + payment["payment_code"]
            and fields["63"].upper() == f"{crc:04X}"):
        raise Stop("Decoded QR does not match payment; QR hidden.")
    return response.content


def environment_check():
    from app.core.database import engine
    from scripts.operate_sepay_windows import settings_check, snapshot
    settings_check()
    before = snapshot(engine)
    checks = {"revision_0008": before["revision"] == "0008_sepay_payments"}
    targets = [("backend_health", "GET", "http://127.0.0.1:8000/health", 200),
               ("admin_http", "GET", "http://127.0.0.1:5173/", 200),
               ("receiver_missing_key", "POST", "http://127.0.0.1:8001/api/webhooks/sepay", 401),
               ("public_missing_key", "POST", PUBLIC + "/api/webhooks/sepay", 401)]
    for prefix in ("http://127.0.0.1:8001", PUBLIC):
        for path in ("/orders", "/products", "/device/catalog", "/dashboard/summary", "/auth/login", "/docs", "/redoc", "/openapi.json"):
            targets.append((prefix + path, "GET", prefix + path, 404))
    with httpx.Client(timeout=15, trust_env=False) as client:
        for label, method, url, expected in targets:
            try:
                response = client.request(method, url)
                checks[label] = response.status_code == expected
            except httpx.HTTPError:
                checks[label] = False
    checks["database_unchanged_during_checks"] = before == snapshot(engine)
    report = {"checked_at": now(), "checks": checks, "all_passed": all(checks.values()),
              "record_counts": {name: table["count"] for name, table in before["tables"].items()}}
    save(DIRECTORY / "environment.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["all_passed"]:
        raise Stop("Environment check failed; no live order should be created.")


def revenue_baseline():
    from sqlalchemy import text
    from app.core.database import engine
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        row = connection.execute(text("SELECT COALESCE(sum(total_amount_vnd),0) AS qr_revenue, count(*) AS qr_paid_orders FROM orders WHERE status='confirmed' AND payment_status='paid' AND payment_method='qr'")).mappings().one()
        return {key: int(value) for key, value in row.items()}


def audit(state):
    """Read-only reconciliation. No bank payload/account/raw content in report."""
    from sqlalchemy import select, func, or_, text
    from sqlalchemy.orm import Session
    from app.core.database import engine
    from app.models import Order, PaymentAttempt, BankTransaction
    if not state.get("order"):
        raise Stop("No test order has been created.")
    with Session(engine) as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        order = db.scalar(select(Order).where(Order.client_order_uuid == state["payload"]["client_order_uuid"]))
        if order is None:
            raise Stop("Saved order not found in configured database.")
        attempts = list(db.scalars(select(PaymentAttempt).where(PaymentAttempt.order_id == order.id)))
        code = state.get("payment", {}).get("payment_code")
        conditions = [BankTransaction.payment_attempt_id.in_([p.id for p in attempts])]
        if code:
            conditions += [BankTransaction.code == code, BankTransaction.content.contains(code)]
        receipts = list(db.scalars(select(BankTransaction).where(or_(*conditions))))
        attempt = next((p for p in attempts if p.request_id == state["request_id"]), None)
        details = []
        for row in receipts:
            received = row.received_at.replace(tzinfo=timezone.utc) if row.received_at.tzinfo is None else row.received_at
            latency = ((datetime.fromisoformat(state["paid_observed_at"]) - received).total_seconds()
                       if state.get("paid_observed_at") and row.outcome == "matched" else None)
            candidates = sorted(set(re.findall(r"(?<![A-Z0-9])SS[0-9]{24}(?![A-Z0-9])", (row.content + " " + (row.code or "")).upper())))
            details.append({"sepay_transaction_id": row.sepay_transaction_id, "outcome": row.outcome,
                "account_matches_attempt": bool(attempt and row.account_number == attempt.account_number),
                "incoming": row.transfer_type == "in", "amount_vnd": row.transfer_amount,
                "amount_matches": row.transfer_amount == order.total_amount_vnd,
                "payment_code_candidates": candidates, "unique_expected_code": candidates == [code],
                "content_has_sevqr_and_code": bool(code and "SEVQR " + code in row.content.upper()),
                "code_field_matches": row.code == code, "code_field_null": row.code is None,
                "transaction_at": row.transaction_date.isoformat(), "received_at": received.isoformat(),
                "db_receipt_to_paid_poll_seconds": latency,
                "rows_for_sepay_id": db.scalar(select(func.count()).select_from(BankTransaction).where(BankTransaction.sepay_transaction_id == row.sepay_transaction_id))})
        result = {"audited_at": now(), "order_code": order.order_code, "display_code": order.display_code,
            "order_status": order.status, "payment_status": order.payment_status, "payment_method": order.payment_method,
            "amount_vnd": order.total_amount_vnd, "paid_at": order.paid_at.isoformat() if order.paid_at else None,
            "sepay_transaction_id": order.sepay_transaction_id, "attempt_count": len(attempts),
            "attempt_status": attempt.payment_status if attempt else None, "receipts": details,
            "order_uuid_rows": db.scalar(select(func.count()).select_from(Order).where(Order.client_order_uuid == order.client_order_uuid)),
            "test_order_revenue_vnd": order.total_amount_vnd if order.status == "confirmed" and order.payment_status == "paid" and order.payment_method == "qr" else 0,
            "revenue_before": state.get("revenue_before"), "revenue_now": revenue_baseline(),
            "latency_note": "DB receipt timestamp to first observed paid poll; includes polling/network and is not raw HTTP arrival timing.",
            "admin_browser_verified": False}
    save(DIRECTORY / "audit.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def show_browser(client, state, account, path=STATE):
    payment = state.get("payment")
    if not payment:
        if state.get("order", {}).get("payment_status") in TERMINAL:
            print(json.dumps(summary(state), ensure_ascii=False))
            audit(state)
            return
        raise Stop("No saved QR attempt. Run start when ready, using this same state.")
    image = b""
    if state["order"]["payment_status"] == "pending":
        image = download_verified_qr(payment, account)
        # Image download can consume expiry time. Poll BEFORE exposing the QR.
        poll(client, state, path)
    token = secrets.token_urlsafe(24)
    stopped = threading.Event()
    lock = threading.Lock()
    page = '''<!doctype html><html lang="vi"><meta charset="utf-8"><title>Smart Scale — Live SePay</title>
<style>body{font:18px system-ui;max-width:740px;margin:30px auto;padding:16px}img{width:360px;max-width:100%}pre{white-space:pre-wrap}#status{font-size:24px;font-weight:bold}</style>
<h1>Đơn kiểm thử SePay — tiền thật</h1><p>Chỉ chuyển đúng số tiền, giữ nguyên nội dung. Chỉ quét khi pending và còn hạn. Không chuyển lại khi ứng dụng chưa nhận được kết quả.</p>
<div id="status"></div><pre id="details"></pre><img id="qr" hidden alt="QR VietinBank đã giải mã kiểm tra"><p id="expiry"></p>
<p>Trang chỉ theo dõi; không tự chuyển tiền, xác nhận paid hoặc tạo QR mới. Giữ terminal đang chạy. Ctrl+C để đóng; dùng watch để theo dõi lại cùng đơn.</p>
<script>const root=location.pathname;async function update(){try{let r=await fetch(root+'status',{cache:'no-store'});let s=await r.json();statusText=s.payment_status;document.getElementById('status').textContent=statusText;
document.getElementById('details').textContent=JSON.stringify(s,null,2);let left=Math.floor((Date.parse(s.expires_at)-Date.now())/1000);let valid=statusText==='pending'&&left>0&&!s.poll_error;
let qr=document.getElementById('qr');qr.hidden=!valid;if(valid&&!qr.src)qr.src=root+'qr.png';document.getElementById('expiry').textContent='Còn lại: '+Math.max(0,left||0)+' giây';}catch(e){document.getElementById('qr').hidden=true;document.getElementById('status').textContent='Mất kết nối trang theo dõi';}}update();setInterval(update,2500);</script></html>'''.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # No URLs/tokens/account in logs.

        def do_GET(self):
            allowed_host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != allowed_host:
                self.send_error(403)
                return
            root = "/" + token + "/"
            with lock:
                status = summary(state)
            if self.path == root:
                data, mime = page, "text/html; charset=utf-8"
            elif self.path == root + "status":
                data, mime = json.dumps(status).encode(), "application/json"
            elif self.path == root + "qr.png" and status["payment_status"] == "pending" and image:
                data, mime = image, "image/png"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/{token}/"
    print("Local QR window: " + url, flush=True)
    webbrowser.open(url)
    last = None
    try:
        while not stopped.is_set():
            try:
                with lock:
                    poll(client, state, path)
                    status = summary(state)
            except httpx.HTTPError:
                with lock:
                    state["poll_error"] = "Device API unavailable; no new order or QR created."
                    save(path, state)
                time.sleep(2.5)
                continue
            if status["payment_status"] != last:
                print(json.dumps(status, ensure_ascii=False), flush=True)
                last = status["payment_status"]
                if last in TERMINAL:
                    audit(state)
            time.sleep(2.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def main():
    # Windows redirected terminals may default to cp1252; Vietnamese catalog names
    # must never abort a prepared/replayed checkout just because of console I/O.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["check", "plan", "start", "watch", "audit", "retire-1000"])
    args = parser.parse_args()
    from app.core.config import get_settings
    settings = get_settings()
    try:
        if args.phase == "check":
            environment_check()
            return 0
        with exclusive():
            with httpx.Client(base_url="http://127.0.0.1:8000", headers={"X-Device-Key": settings.device_api_key},
                              timeout=15, trust_env=False) as client:
                if args.phase in ("watch", "audit") and not STATE.exists():
                    raise Stop("Run plan first. No order has been created.")
                if args.phase == "retire-1000":
                    state = retire_legacy(client, STATE)
                    print(json.dumps({"retired_legacy": True, "current": summary(state)}, ensure_ascii=False, indent=2))
                    return 0
                if args.phase in ("watch", "audit"):
                    state = json.loads(STATE.read_text(encoding="utf-8"))
                else:
                    state = load_or_prepare(client, STATE)
                if args.phase == "plan":
                    print(json.dumps({"selection": state["selection"], "client_order_uuid": state["payload"]["client_order_uuid"],
                                      "request_id": state["request_id"], "current": summary(state)}, ensure_ascii=False, indent=2))
                    return 0
                if args.phase == "audit":
                    audit(state)
                    return 0
                if args.phase == "start":
                    environment_check()
                    print(json.dumps({"selection": state["selection"], "existing_order": summary(state)}, ensure_ascii=False, indent=2))
                    phrase = CONFIRMATION
                    print("Ready to scan NOW? This creates/replays exactly ONE REAL test order and its QR.")
                    if input("Type " + phrase + " to proceed: ").strip() != phrase:
                        print("Cancelled by operator; no POST sent.")
                        return 0
                    if not settings.sepay_enabled or settings.sepay_bank != "VietinBank":
                        raise Stop("Expected enabled VietinBank configuration.")
                    if "revenue_before" not in state:
                        state["revenue_before"] = revenue_baseline()
                        save(STATE, state)
                    create_checkout(client, state, STATE)
                else:
                    if not state.get("order"):
                        raise Stop("No saved order response; use start to replay the same UUID after operator confirmation.")
                    poll(client, state, STATE)
                show_browser(client, state, settings.sepay_account_number, STATE)
    except KeyboardInterrupt:
        print("Stopped. State retained; watch resumes the same order.")
    except Exception as exc:
        print("STOP: " + (str(exc) if isinstance(exc, Stop) else type(exc).__name__ + "; sensitive details withheld. State retained."), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
