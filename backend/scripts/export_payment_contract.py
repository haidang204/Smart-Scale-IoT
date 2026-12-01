"""Export real TestClient request/responses and OpenAPI using isolated synthetic data.

No network calls, no existing database, no bank transfers. Run from backend.
"""
import json
import os
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

os.environ.update({"DATABASE_URL": "sqlite+pysqlite:///:memory:", "JWT_SECRET_KEY": "contract-export-synthetic-secret-123456789",
                   "DEVICE_API_KEY": "synthetic-device-key", "SEPAY_ENABLED": "true", "SEPAY_BANK": "VietinBank",
                   "SEPAY_ACCOUNT_NUMBER": "0000123456789", "SEPAY_WEBHOOK_API_KEY": "synthetic-webhook-key",
                   "SEPAY_PAYMENT_TIMEOUT_SECONDS": "300"})

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.main import app
from app.models import Admin, Product


def main():
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        product = Product(code="synthetic_banana", name="Chuối minh họa", price_per_kg=30000, ai_label="banana")
        admin = Admin(username="synthetic-admin", password_hash="unused")
        db.add_all([product, admin]); db.commit()
        product_id, admin_id = product.id, admin.id
    def session():
        with Session(engine) as db:
            yield db
    app.dependency_overrides[get_db] = session
    examples = {"notice": "Synthetic account and local HTTP tests only; generated QR URLs were not fetched.", "calls": []}
    device = {"X-Device-Key": "synthetic-device-key"}
    admin_headers = {"Authorization": "Bearer " + create_access_token(admin_id)}
    with TestClient(app) as client:
        def call(label, method, path, body=None, headers=None):
            response = client.request(method, path, json=body, headers=headers or device)
            assert response.status_code in (200, 201), response.text
            examples["calls"].append({"label": label, "method": method, "path": path, "request": body,
                                      "status": response.status_code, "response": response.json()})
            return response.json()
        def order(label):
            body = {"client_order_uuid": str(uuid4()), "session_id": "synthetic-session", "device_id": "synthetic-scale",
                    "items": [{"product_id": product_id, "weight_g": 500, "expected_price_per_kg_vnd": 30000}]}
            result = call(label, "POST", "/device/orders", body)
            return result, "/device/orders/" + body["client_order_uuid"]
        saved, base = order("create_order")
        qr = call("create_qr", "POST", base + "/payments/qr", {"request_id": str(uuid4())})
        call("poll_pending", "GET", base)
        qr_params = parse_qs(urlparse(qr["qr_url"]).query)
        body = {"id": 92704, "gateway": qr_params["bank"][0], "transactionDate": datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S"),
                "accountNumber": "0000123456789", "subAccount": "", "code": qr["payment_code"], "content": qr_params["des"][0],
                "transferType": "in", "description": "synthetic", "transferAmount": 15000, "accumulated": 15000, "referenceCode": "SYNTHETIC-92704"}
        call("valid_webhook", "POST", "/api/webhooks/sepay", body, {"Authorization": "Apikey synthetic-webhook-key"})
        call("poll_paid", "GET", base)
        call("payment_history", "GET", base + "/payments")
        _, cash_base = order("create_cash_order")
        call("confirm_cash", "POST", cash_base + "/payments/cash/confirm", {"request_id": str(uuid4()), "confirmed": True})
        _, cancel_base = order("create_cancel_order")
        cancelled = call("create_cancel_qr", "POST", cancel_base + "/payments/qr", {"request_id": str(uuid4())})
        call("cancel_qr", "POST", cancel_base + f"/payments/{cancelled['id']}/cancel")
        body.update(id=92705, code=cancelled["payment_code"], content=parse_qs(urlparse(cancelled["qr_url"]).query)["des"][0])
        call("late_cancelled_webhook", "POST", "/api/webhooks/sepay", body, {"Authorization": "Apikey synthetic-webhook-key"})
        call("reconciliation", "GET", "/payments/reconciliation", headers=admin_headers)
        call("dashboard", "GET", "/dashboard/summary", headers=admin_headers)
    output = Path(__file__).resolve().parents[2] / "docs"
    (output / "SEPAY_API_EXAMPLES.json").write_text(json.dumps(examples, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "SEPAY_API.openapi.json").write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    app.dependency_overrides.clear()
    engine.dispose()
    print("Exported synthetic real HTTP examples and OpenAPI to docs/SEPAY_API_*.json")


if __name__ == "__main__":
    main()
