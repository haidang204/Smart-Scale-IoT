"""Read-only operating HTTP checks and isolated synthetic QR decoding.

Never prints credentials, full account numbers, QR URLs or decoded QR payloads.
"""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import engine
from app.core.security import create_access_token
from app.models import Admin, Order
from scripts.operate_sepay_windows import ROOT, save, snapshot

RUNTIME = ROOT / "backend/.runtime"


def service_checks(manifest_path, lan_base_url):
    settings = get_settings()
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    columns = {table: data["columns"] for table, data in manifest["after"]["tables"].items()}
    before = snapshot(engine, columns)
    with Session(engine) as db:
        admin = db.scalar(select(Admin).order_by(Admin.id))
        order = db.scalar(select(Order).order_by(Order.id))
        assert admin is not None and order is not None
        admin_headers = {"Authorization": "Bearer " + create_access_token(admin.id)}
        order_uuid = order.client_order_uuid
    device = {"X-Device-Key": settings.device_api_key}
    checks = {}
    with httpx.Client(timeout=10, trust_env=False) as client:
        def check(label, method, url, status, **kwargs):
            response = client.request(method, url, **kwargs)
            checks[label] = response.status_code == status
            if not checks[label]:
                raise RuntimeError(label + " unexpected HTTP status " + str(response.status_code))
            return response
        main = "http://127.0.0.1:8000"
        receiver = "http://127.0.0.1:8001"
        check("health", "GET", main + "/health", 200)
        check("lan_health_same_pc", "GET", lan_base_url.rstrip("/") + "/health", 200)
        catalog = check("catalog", "GET", main + "/device/catalog", 200, headers=device).json()
        check("order_catalog_compatibility", "GET", main + "/device/order-products", 200, headers=device)
        check("legacy_catalog_compatibility", "GET", main + "/device/products", 200, headers=device)
        check("device_auth_missing", "GET", main + "/device/catalog", 401)
        check("device_auth_wrong", "GET", main + "/device/catalog", 401, headers={"X-Device-Key": "invalid-operational-check"})
        check("legacy_order_create_auth", "POST", main + "/device/orders", 401, json={})
        check("legacy_order_create_validation", "POST", main + "/device/orders", 422, headers=device, json={})
        check("existing_order_lookup", "GET", main + "/device/orders/" + order_uuid, 200, headers=device)
        check("payment_history", "GET", main + "/device/orders/" + order_uuid + "/payments", 200, headers=device)
        missing = main + "/device/orders/" + str(uuid4())
        check("qr_endpoint_no_write", "POST", missing + "/payments/qr", 404, headers=device, json={"request_id": str(uuid4())})
        check("cash_endpoint_no_write", "POST", missing + "/payments/cash/confirm", 404, headers=device, json={"request_id": str(uuid4()), "confirmed": True})
        check("cancel_endpoint_no_write", "POST", missing + "/payments/2147483647/cancel", 404, headers=device)
        orders = check("admin_orders", "GET", main + "/orders", 200, headers=admin_headers).json()
        summary = check("admin_revenue", "GET", main + "/dashboard/summary", 200, headers=admin_headers).json()
        review = check("admin_reconciliation", "GET", main + "/payments/reconciliation", 200, headers=admin_headers).json()
        check("device_cannot_access_admin", "GET", main + "/orders", 401, headers=device)
        check("receiver_missing_key", "POST", receiver + "/api/webhooks/sepay", 401, json={})
        check("receiver_wrong_key", "POST", receiver + "/api/webhooks/sepay", 401, headers={"Authorization": "Apikey invalid-operational-check"}, json={})
        check("receiver_valid_key_invalid_body_no_write", "POST", receiver + "/api/webhooks/sepay", 422,
              headers={"Authorization": "Apikey " + settings.sepay_webhook_api_key}, json={})
        for path in ("/docs", "/redoc", "/openapi.json", "/orders", "/products", "/device/catalog", "/dashboard/summary", "/auth/login"):
            check("receiver_hidden_" + path, "GET", receiver + path, 404)
        check("admin_web_http", "GET", "http://127.0.0.1:5173/", 200)
    after = snapshot(engine, columns)
    checks["operating_rows_unchanged_by_checks"] = before == after == manifest["after"]
    with engine.connect() as connection:
        from sqlalchemy import text
        checks["payment_tables_still_empty"] = all(connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one() == 0 for table in ("payment_attempts", "sepay_bank_transactions"))
    result = {"checks": checks, "all_passed": all(checks.values()), "catalog_products": len(catalog["items"]),
              "orders": orders["total"], "reconciliation_count": review["total"],
              "revenue_by_method": summary["revenue_by_method"], "total_revenue": summary["total_revenue"],
              "unclassified_paid_revenue": summary["unclassified_paid_revenue"], "checked_at_utc": datetime.now(timezone.utc).isoformat()}
    save(RUNTIME / "service_checks.json", result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if not result["all_passed"]:
        raise RuntimeError("Read-only service verification failed")


def parse_tlv(payload):
    result = {}
    offset = 0
    while offset < len(payload):
        tag = payload[offset:offset + 2]
        length = int(payload[offset + 2:offset + 4])
        value = payload[offset + 4:offset + 4 + length]
        if len(value) != length or tag in result:
            raise RuntimeError("Invalid/duplicate EMV field")
        result[tag] = value
        offset += 4 + length
    return result


def qr_check():
    from PIL import Image
    import zxingcpp
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool
    from app.core.database import Base
    from app.models import Product
    from app.schemas.order import OrderCreate
    from app.services.orders import save_order
    from app.services.payments import start_payment
    settings = get_settings()
    test_engine = create_engine("sqlite+pysqlite:///:memory:", poolclass=StaticPool)
    Base.metadata.create_all(test_engine)
    with Session(test_engine, expire_on_commit=False) as db:
        product = Product(code="isolated_qr_test", name="Isolated QR test", price_per_kg=30000)
        db.add(product); db.commit()
        order, _ = save_order(OrderCreate(client_order_uuid=uuid4(), session_id="isolated-qr-test", items=[{
            "product_id": product.id, "weight_g": 500, "expected_price_per_kg_vnd": 30000}]), db)
        payment = start_payment(db, order, "qr", str(uuid4()))
        url = payment.qr_url
        code = payment.payment_code
        amount = payment.payment_amount
    test_engine.dispose()
    from urllib.parse import urlparse, parse_qs
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    checks = {"https_official_host": parsed.scheme == "https" and parsed.netloc == "vietqr.app" and parsed.path == "/img",
              "bank_vietinbank": query["bank"] == ["VietinBank"],
              "account_matches_private_configuration": query["acc"] == [settings.sepay_account_number],
              "amount_matches_test_order": query["amount"] == [str(amount)],
              "description_exact": query["des"] == ["SEVQR " + code],
              "payment_code_valid": bool(re.fullmatch(r"SS[0-9]{24}", code))}
    if not all(checks.values()):
        raise RuntimeError("Synthetic QR URL validation failed before download")
    with httpx.Client(timeout=30, trust_env=False, follow_redirects=True) as client:
        response = client.get(url)
        if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/"):
            raise RuntimeError("QR image download failed; details withheld")
        image_data = response.content
    image = Image.open(BytesIO(image_data))
    barcodes = zxingcpp.read_barcodes(image)
    if len(barcodes) != 1:
        raise RuntimeError("QR image could not be decoded uniquely")
    payload = barcodes[0].text
    fields = parse_tlv(payload)
    merchant = parse_tlv(fields["38"])
    account = parse_tlv(merchant["01"])
    memo = parse_tlv(fields["62"])
    crc = 0xFFFF
    for byte in payload[:-4].encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    checks.update({"image_downloaded_and_decoded": True, "decoded_bank_bin_970415": account["00"] == "970415",
                   "decoded_account_matches": account["01"] == settings.sepay_account_number,
                   "decoded_amount_matches": Decimal(fields["54"]) == Decimal(amount),
                   "decoded_description_matches": memo["08"] == "SEVQR " + code,
                   "currency_vnd": fields["53"] == "704", "crc16_valid": fields["63"].upper() == f"{crc:04X}"})
    (RUNTIME / "qr_vietinbank_test.png").write_bytes(image_data)
    result = {"checks": checks, "all_passed": all(checks.values()), "test_amount_vnd": amount,
              "image_size": image.size, "image_bytes": len(image_data), "database": "isolated_sqlite_memory",
              "actual_configured_account_used_without_disclosure": True, "bank_transfer_performed": False}
    save(RUNTIME / "qr_check.json", result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if not result["all_passed"]:
        raise RuntimeError("Decoded QR payment fields did not match")


def admin_bootstrap():
    import jwt
    settings = get_settings()
    with Session(engine) as db:
        admin_id = db.scalar(select(Admin.id).order_by(Admin.id))
    now = datetime.now(timezone.utc)
    token = jwt.encode({"sub": str(admin_id), "exp": now + timedelta(minutes=5)}, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    directory = ROOT / "admin-web/.runtime"
    directory.mkdir(exist_ok=True)
    filename = "admin-check-" + uuid4().hex + ".html"
    html = "<!doctype html><meta charset=utf-8><title>Local Admin verification</title><script>localStorage.setItem('smart_scale_admin_token'," + json.dumps(token) + ");location.replace('/dashboard');</script>"
    (directory / filename).write_text(html, encoding="utf-8")
    print(json.dumps({"bootstrap_url": "http://127.0.0.1:5173/.runtime/" + filename,
                      "temporary_file": str(directory / filename), "token_expires_minutes": 5}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["services", "qr", "admin-bootstrap"])
    parser.add_argument("--manifest")
    parser.add_argument("--lan-base-url")
    args = parser.parse_args()
    RUNTIME.mkdir(exist_ok=True)
    try:
        if args.phase == "services":
            if not args.manifest or not args.lan_base_url:
                raise RuntimeError("Service checks require a verified migration manifest and --lan-base-url")
            service_checks(args.manifest, args.lan_base_url)
        elif args.phase == "qr":
            qr_check()
        else:
            admin_bootstrap()
    except Exception as exc:
        safe = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__ + "; sensitive details withheld"
        print("STOP: " + safe, file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
