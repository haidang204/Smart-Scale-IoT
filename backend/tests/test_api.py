from tests.test_completed_transactions import seed_history
import os
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

os.environ["DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["JWT_SECRET_KEY"] = "test-secret-only-32-bytes-minimum-123"
os.environ["DEVICE_API_KEY"] = "test-device-key"

from fastapi.testclient import TestClient
from pytest import MonkeyPatch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.product_codes import product_code_from_name
from app.core.security import hash_password
from app.services import product_images
from app.api import dashboard as dashboard_api
from app.main import app
from app.models import Admin, Order, OrderItem, Product, Transaction


def test_product_code_from_vietnamese_name() -> None:
    assert product_code_from_name("Cam sành") == "cam_sanh"
    assert product_code_from_name("Bưởi da xanh") == "buoi_da_xanh"
    assert product_code_from_name("Táo Fuji") == "tao_fuji"
    assert product_code_from_name("Ớt chuông đỏ") == "ot_chuong_do"


def test_yolo11n_labels_validation_roundtrip_and_legacy_preservation() -> None:
    labels = ["banana", "carrot", "chilli", "cucumber", "mango", "tomato"]
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Admin(username="admin", password_hash=hash_password("secret")))
        legacy = Product(code="legacy_apple", name="Táo cũ", ai_label="apple", price_per_kg=12345)
        db.add(legacy)
        db.commit()
        legacy_id = legacy.id

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            token = client.post("/auth/login", json={"username": "admin", "password": "secret"}).json()["access_token"]
            admin = {"Authorization": f"Bearer {token}"}
            device = {"X-Device-Key": "test-device-key"}
            assert client.get("/products/ai-labels").status_code == 401
            response = client.get("/products/ai-labels", headers=admin)
            assert response.json() == labels
            assert response.headers["cache-control"] == "no-store"
            ids = []
            for label, name in zip(labels, ["Chuối", "Cà rốt", "Ớt", "Dưa leo", "Xoài", "Cà chua"]):
                response = client.post("/products", headers=admin, json={
                    "name": name, "ai_label": label, "price_per_kg": 27123, "is_active": True,
                })
                assert response.status_code == 201, response.text
                product = response.json()
                ids.append(product["id"])
                assert product["ai_label"] == label
                assert client.get(f"/products/{product['id']}", headers=admin).json() == product
                updated = client.patch(f"/products/{product['id']}", headers=admin, json={"ai_label": label, "price_per_kg": 31234})
                assert updated.status_code == 200, updated.text
                assert client.get(f"/products/{product['id']}", headers=admin).json()["price_per_kg"] == 31234
            for invalid in ("apple", "beetroot", "bitter_gourd", "bottle_gourd", "chili", "unknown"):
                payload = {"name": "Invalid label", "ai_label": invalid, "price_per_kg": 1000, "is_active": True}
                for response in (
                    client.post("/products", headers=admin, json=payload),
                    client.patch(f"/products/{ids[0]}", headers=admin, json={"ai_label": invalid}),
                ):
                    assert response.status_code == 422, response.text
                    assert "active YOLO11n class" in response.json()["detail"][0]["msg"]
            for index, empty in enumerate((None, "")):
                response = client.post("/products", headers=admin, json={
                    "name": f"Unassigned {index}", "ai_label": empty, "price_per_kg": 1000, "is_active": True,
                })
                assert response.status_code == 201, response.text
                assert response.json()["ai_label"] is None
            preserved = client.patch(f"/products/{legacy_id}", headers=admin, json={"price_per_kg": 54321})
            assert preserved.status_code == 200, preserved.text
            assert preserved.json()["ai_label"] == "apple"
            assert preserved.json()["code"] == "legacy_apple"
            assert client.get(f"/products/{legacy_id}", headers=admin).json()["ai_label"] == "apple"
            catalog = client.get("/device/products", headers=device).json()
            assert all(set(item) == {"code", "ai_label", "image_url", "name", "price_per_kg"} for item in catalog)
            assert [item["ai_label"] for item in catalog] == ["apple", *labels, None, None]
            assert [(item["code"], item["ai_label"]) for item in catalog if item["code"] in {"ot", "xoai"}] == [("ot", "chilli"), ("xoai", "mango")]
            for empty in (None, ""):
                cleared = client.patch(f"/products/{ids[0]}", headers=admin, json={"ai_label": empty})
                assert cleared.status_code == 200, cleared.text
                assert client.get(f"/products/{ids[0]}", headers=admin).json()["ai_label"] is None
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_create_product_generates_stable_unique_code() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Admin(username="admin", password_hash=hash_password("secret")))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            token = client.post("/auth/login", json={"username": "admin", "password": "secret"}).json()["access_token"]
            admin_headers = {"Authorization": f"Bearer {token}"}
            device_headers = {"X-Device-Key": "test-device-key"}
            for name, label, code in (
                ("Cam sành", " Cucumber ", "cam_sanh"),
                ("Cam Vinh", "cucumber", "cam_vinh"),
                ("Bưởi da xanh", "cucumber", "buoi_da_xanh"),
                ("Táo Fuji", "carrot", "tao_fuji"),
            ):
                response = client.post("/products", headers=admin_headers, json={
                    "name": name, "ai_label": label, "price_per_kg": 50000, "is_active": True,
                })
                assert response.status_code == 201, response.text
                assert response.json()["code"] == code
                assert response.json()["ai_label"] == label.strip().lower()
            duplicate = client.post("/products", headers=admin_headers, json={
                "name": "CAM SÀNH", "ai_label": "cucumber", "price_per_kg": 60000, "is_active": True,
            })
            assert duplicate.status_code == 409
            assert duplicate.json()["detail"] == "Sản phẩm với tên/mã tương ứng đã tồn tại."
            assert client.post("/products", headers=admin_headers, json={
                "name": "🍊", "ai_label": "cucumber", "price_per_kg": 50000,
            }).status_code == 422
            assert client.post("/products", headers=admin_headers, json={
                "name": "Cam", "ai_label": "cucumber", "price_per_kg": 0,
            }).status_code == 422
            assert client.post("/products", headers=admin_headers, json={
                "name": "Cam", "code": "custom", "ai_label": "cucumber", "price_per_kg": 50000,
            }).status_code == 422
            products = client.get("/products", headers=admin_headers).json()
            changed = client.patch(f"/products/{products[0]['id']}", headers=admin_headers, json={"name": "Cam sành loại 1"})
            assert changed.status_code == 200, changed.text
            assert changed.json()["code"] == "cam_sanh"
            catalog = client.get("/device/products", headers=device_headers).json()
            assert [(item["code"], item["ai_label"]) for item in catalog] == [
                ("cam_sanh", "cucumber"), ("cam_vinh", "cucumber"),
                ("buoi_da_xanh", "cucumber"), ("tao_fuji", "carrot"),
            ]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_create_restores_deleted_or_inactive_product_and_preserves_history(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(product_images, "IMAGE_DIR", tmp_path / "products")
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Admin(username="admin", password_hash=hash_password("secret")))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    payload = {"name": "Táo Phan Rang", "ai_label": "carrot", "price_per_kg": 20000, "is_active": True}
    png = b"\x89PNG\r\n\x1a\nold-image"
    jpeg = b"\xff\xd8\xffnew-image"
    try:
        with TestClient(app) as client:
            token = client.post("/auth/login", json={"username": "admin", "password": "secret"}).json()["access_token"]
            admin = {"Authorization": f"Bearer {token}"}
            device = {"X-Device-Key": "test-device-key"}
            created = client.post("/products", headers=admin, data={
                **payload, "price_per_kg": "20000", "is_active": "true",
            }, files={"image": ("old.png", png, "image/png")})
            assert created.status_code == 201, created.text
            product_id = created.json()["id"]
            code = created.json()["code"]
            old_image = created.json()["image_url"]
            assert code == "tao_phan_rang"
            for name in ("  TÁO   PHAN RANG  ", "Tao Phan Rang"):
                duplicate = client.post("/products", headers=admin, json={**payload, "name": name})
                assert duplicate.status_code == 409
            renamed = client.patch(f"/products/{product_id}", headers=admin, json={"name": "Táo Phan Rang loại 1"})
            assert renamed.status_code == 200
            assert renamed.json()["code"] == code
            assert client.post("/products", headers=admin, json={
                **payload, "name": " TÁO PHAN RANG LOẠI 1 ",
            }).status_code == 409
            assert client.patch(f"/products/{product_id}", headers=admin, json={"name": payload["name"]}).status_code == 200

            identity=seed_history(engine,{"client_transaction_id":str(uuid4()),"product_code":code,"weight_g":200,"confidence":.9,"expected_price_per_kg":20000},4000)
            history=client.get(f"/transactions/{identity}",headers=admin)
            assert history.status_code==200
            history_id = history.json()["id"]
            assert client.delete(f"/products/{product_id}", headers=admin).status_code == 200
            assert client.get("/device/products", headers=device).json() == []

            restored = client.post("/products", headers=admin, json={
                **payload, "ai_label": None, "price_per_kg": 10000,
            })
            assert restored.status_code == 201, restored.text
            assert restored.json()["id"] == product_id
            assert restored.json()["code"] == code
            assert restored.json()["is_active"] is True
            assert restored.json()["ai_label"] is None
            assert restored.json()["price_per_kg"] == 10000
            assert restored.json()["image_url"] == old_image
            assert client.get(old_image).content == png
            assert [item["code"] for item in client.get("/device/products", headers=device).json()] == [code]
            assert len(client.get("/products", headers=admin).json()) == 1

            old_transaction = client.get(f"/transactions/{history_id}", headers=admin).json()
            assert (old_transaction["product_code"], old_transaction["product_name"], old_transaction["price_per_kg"], old_transaction["total_price"]) == (
                code, "Táo Phan Rang", 20000, 4000,
            )
            with Session(engine) as db:
                assert db.get(Transaction, history_id).product_id == product_id
                assert len(list(db.scalars(select(Product)))) == 1
                assert db.get(Product, product_id).is_deleted is False

            assert client.patch(f"/products/{product_id}", headers=admin, json={"is_active": False}).status_code == 200
            assert client.get("/device/products", headers=device).json() == []
            replaced = client.post("/products", headers=admin, data={
                "name": "Tao Phan Rang", "ai_label": "", "price_per_kg": "30000", "is_active": "true",
            }, files={"image": ("new.jpeg", jpeg, "image/jpeg")})
            assert replaced.status_code == 201, replaced.text
            assert replaced.json()["id"] == product_id
            assert replaced.json()["code"] == code
            assert replaced.json()["name"] == "Tao Phan Rang"
            assert replaced.json()["image_url"] != old_image
            assert client.get(replaced.json()["image_url"]).content == jpeg
            assert client.get(old_image).status_code == 404
            assert client.get(f"/transactions/{history_id}", headers=admin).json()["total_price"] == 4000
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_main_flow() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Admin(username="admin", password_hash=hash_password("secret")))
        db.add(Product(code="banana", name="Banana", price_per_kg=30000))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            assert client.get("/health").json() == {"status": "ok"}
            assert client.get("/products").status_code == 401
            assert client.post("/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401
            login = client.post("/auth/login", json={"username": "admin", "password": "secret"})
            assert login.status_code == 200
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            products = client.get("/products", headers=headers)
            assert products.status_code == 200
            banana_id = products.json()[0]["id"]
            mango = client.post("/products", headers=headers, json={"name": " Mango ", "ai_label": "mango", "price_per_kg": 50000, "is_active": True})
            assert mango.status_code == 201, mango.text
            assert mango.json()["code"] == "mango"
            assert mango.json()["name"] == "Mango"
            assert client.get(f"/products/{mango.json()['id']}", headers=headers).json()["price_per_kg"] == 50000
            assert client.patch(f"/products/{mango.json()['id']}", headers=headers, json={"price_per_kg": 55000}).json()["price_per_kg"] == 55000
            assert client.patch(f"/products/{banana_id}", headers=headers, json={"price_per_kg": 30000}).status_code == 200
            body = {"client_transaction_id": str(uuid4()), "sale_confirmed": True, "expected_price_per_kg": 30000,
                    "product_code": "BANANA", "weight_g": 160, "confidence": 0.9287, "image_path": "images/test.jpg"}
            assert client.post("/transactions", json=body).status_code == 401
            assert client.post("/transactions",headers=headers,json=body).status_code==410
            identity=seed_history(engine,body,4800)
            created=client.get(f"/transactions/{identity}",headers=headers)
            transaction = created.json()
            assert transaction["confidence"] == body["confidence"]
            with Session(engine) as db:
                saved_transaction = db.get(Transaction, transaction["id"])
                assert saved_transaction is not None
                assert saved_transaction.confidence == body["confidence"]
            assert {key: transaction[key] for key in ("product_code", "weight_g", "price_per_kg", "total_price")} == {
                "product_code": "banana", "weight_g": 160, "price_per_kg": 30000, "total_price": 4800,
            }
            assert client.patch(f"/products/{banana_id}", headers=headers, json={"price_per_kg": 40000}).status_code == 200
            assert client.get(f"/transactions/{transaction['id']}", headers=headers).json()["price_per_kg"] == 30000
            dashboard = client.get("/dashboard/summary", headers=headers).json()
            # Legacy sale confirmation is not evidence of payment.
            assert dashboard["total_revenue"] == 0
            assert dashboard["legacy_amount_vnd"] == 4800
            assert dashboard["legacy_transactions"] == 1
            assert dashboard["top_products"] == []
            assert len(dashboard["daily_revenue"]) == 7
            assert sum(day["orders"] for day in dashboard["daily_revenue"]) == 0
            assert dashboard["daily_revenue"][-1]["revenue"] == 0
            assert client.get("/transactions?page=1&page_size=20", headers=headers).json()["total"] == 1
            assert client.post("/transactions", headers=headers, json={**body, "weight_g": 0}).status_code == 422
            assert client.post("/transactions", headers=headers, json={**body, "confidence": 1.1}).status_code == 422
            assert client.post("/products", headers=headers, json={"name": "X", "ai_label": "carrot", "price_per_kg": -1}).status_code == 422
            assert client.post("/products", headers=headers, json={"name": "Banana", "ai_label": "banana", "price_per_kg": 1, "is_active": True}).status_code == 409
            assert client.post("/products", headers=headers, json={"name": "  ", "ai_label": "carrot", "price_per_kg": 1}).status_code == 422
            assert client.patch(f"/products/{banana_id}", headers=headers, json={"name": "  "}).status_code == 422
            assert client.patch(f"/products/{banana_id}", headers=headers, json={"is_active": False}).status_code == 200
            assert client.post("/transactions", headers=headers, json={**body, "client_transaction_id": str(uuid4())}).status_code == 410
            mango_id = mango.json()["id"]
            mango_body = {"client_transaction_id": str(uuid4()), "sale_confirmed": True, "expected_price_per_kg": 55000,
                          "product_code": "mango", "weight_g": 200, "confidence": 0.9}
            identity=seed_history(engine,mango_body,11000)
            mango_transaction=client.get(f"/transactions/{identity}",headers=headers)
            assert mango_transaction.status_code==200
            preflight = client.options(
                f"/products/{mango_id}",
                headers={"Origin": "http://127.0.0.1:5173", "Access-Control-Request-Method": "DELETE"},
            )
            assert preflight.status_code == 200
            assert client.delete(f"/products/{mango_id}").status_code == 401
            assert client.delete(f"/products/{mango_id}", headers=headers).status_code == 200
            assert all(item["id"] != mango_id for item in client.get("/products", headers=headers).json())
            assert client.get(f"/products/{mango_id}", headers=headers).status_code == 404
            assert client.patch(f"/products/{mango_id}", headers=headers, json={"is_active": True}).status_code == 404
            assert client.delete(f"/products/{mango_id}", headers=headers).status_code == 404
            assert client.post("/transactions", headers=headers, json={**mango_body, "client_transaction_id": str(uuid4())}).status_code == 410
            assert client.get(f"/transactions/{mango_transaction.json()['id']}", headers=headers).json()["product_name"] == "Mango"
            with Session(engine) as db:
                deleted = db.get(Product, mango_id)
                assert deleted is not None
                assert deleted.is_deleted is True
                assert deleted.is_active is False
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_device_api_uses_key_and_server_prices() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Admin(username="admin", password_hash=hash_password("secret")),
            Product(code="banana", ai_label="banana", name="Banana", price_per_kg=32000),
            Product(code="carrot", name="Apple", price_per_kg=60000, is_active=False),
            Product(code="mango", name="Mango", price_per_kg=50000, is_active=False, is_deleted=True),
        ])
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    device_headers = {"X-Device-Key": "test-device-key"}
    body = {"client_transaction_id": str(uuid4()), "sale_confirmed": True, "expected_price_per_kg": 32000,
            "product_code": " BANANA ", "weight_g": 160, "confidence": 0.9287, "image_path": "images/test.jpg"}
    try:
        with TestClient(app) as client:
            assert client.get("/device/products").status_code == 401
            assert client.get("/device/products", headers={"X-Device-Key": "wrong"}).status_code == 401
            assert client.get("/device/products", headers=device_headers).json() == [
                {"code": "banana", "ai_label": "banana", "image_url": None, "name": "Banana", "price_per_kg": 32000}
            ]
            assert client.get("/products", headers=device_headers).status_code == 401
            assert client.post("/device/transactions", json=body).status_code == 401
            assert client.post("/device/transactions", headers={"X-Device-Key": "wrong"}, json=body).status_code == 401
            assert client.post("/device/transactions",headers=device_headers,json=body).status_code==410
            identity=seed_history(engine,body)
            from app.schemas.transaction import TransactionRead
            with Session(engine) as db:
                saved_history=TransactionRead.model_validate(db.get(Transaction,identity)).model_dump(mode='json')
            import httpx
            created=httpx.Response(200,json=saved_history)
            transaction = created.json()
            assert {key: transaction[key] for key in (
                "product_code", "product_name", "weight_g", "price_per_kg", "total_price", "confidence", "image_path"
            )} == {
                "product_code": "banana", "product_name": "Banana", "weight_g": 160,
                "price_per_kg": 32000, "total_price": 5120, "confidence": 0.9287,
                "image_path": "images/test.jpg",
            }
            assert transaction["id"] > 0
            assert transaction["created_at"]
            with Session(engine) as db:
                saved = db.get(Transaction, transaction["id"])
                assert saved is not None
                assert saved.product_code == "banana"
                assert saved.price_per_kg == 32000
                assert saved.total_price == 5120
                assert saved.confidence == 0.9287
            login = client.post("/auth/login", json={"username": "admin", "password": "secret"})
            admin_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            assert client.get("/device/products", headers=admin_headers).status_code == 401
            assert client.get(f"/transactions/{transaction['id']}", headers=admin_headers).json()["total_price"] == 5120
            banana_id = client.get("/products", headers=admin_headers).json()[0]["id"]
            assert client.patch(f"/products/{banana_id}", headers=admin_headers, json={"price_per_kg": 40000}).status_code == 200
            repriced = client.post("/device/transactions", headers=device_headers,
                                   json={**body, "client_transaction_id": str(uuid4()), "expected_price_per_kg": 40000})
            assert repriced.status_code==410
            assert client.get(f"/transactions/{transaction['id']}", headers=admin_headers).json()["total_price"] == 5120
            assert client.post("/device/transactions", headers=device_headers, json={**body, "client_transaction_id": str(uuid4()), "product_code": "unknown"}).status_code == 410
            assert client.post("/device/transactions", headers=device_headers, json={**body, "client_transaction_id": str(uuid4()), "product_code": "carrot"}).status_code == 410
            assert client.post("/device/transactions", headers=device_headers, json={**body, "client_transaction_id": str(uuid4()), "product_code": "mango"}).status_code == 410
            assert client.post("/device/transactions", headers=device_headers, json={**body, "weight_g": 0}).status_code == 422
            assert client.post("/device/transactions", headers=device_headers, json={**body, "confidence": 1.1}).status_code == 422
            assert client.post("/device/transactions", headers=device_headers, json={**body, "price_per_kg": 1}).status_code == 422
            assert client.post("/device/transactions", headers=device_headers, json={**body, "total_price": 1}).status_code == 422
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_one_ai_label_can_map_to_multiple_skus() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Admin(username="admin", password_hash=hash_password("secret")))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            token = client.post("/auth/login", json={"username": "admin", "password": "secret"}).json()["access_token"]
            admin_headers = {"Authorization": f"Bearer {token}"}
            device_headers = {"X-Device-Key": "test-device-key"}
            labels = client.get("/products/ai-labels", headers=admin_headers)
            assert labels.status_code == 200
            assert "carrot" in labels.json() and "chilli" in labels.json()
            for code, name, label, price in (
                ("tao_fuji", "Táo Fuji", " Carrot ", 85000),
                ("tao_gala", "Táo Gala", "CARROT", 72000),
                ("banana", "Banana", "banana", 32000),
            ):
                created = client.post("/products", headers=admin_headers, json={
                    "name": name, "ai_label": label, "price_per_kg": price, "is_active": True,
                })
                assert created.status_code == 201, created.text
                assert created.json()["code"] == code
                assert created.json()["ai_label"] == label.strip().lower()
            catalog = client.get("/device/products", headers=device_headers).json()
            assert [(item["code"], item["ai_label"], item["price_per_kg"]) for item in catalog] == [
                ("tao_fuji", "carrot", 85000), ("tao_gala", "carrot", 72000),
                ("banana", "banana", 32000),
            ]
            products = client.get("/products", headers=admin_headers).json()
            fuji_id = products[0]["id"]
            assert client.get(f"/products/{fuji_id}", headers=admin_headers).json()["ai_label"] == "carrot"
            changed = client.patch(f"/products/{fuji_id}", headers=admin_headers, json={"ai_label": " CHILLI "})
            assert changed.status_code == 200, changed.text
            assert changed.json()["ai_label"] == "chilli"
            assert client.patch(f"/products/{fuji_id}", headers=admin_headers, json={"ai_label": "unknown"}).status_code == 422
            cleared = client.patch(f"/products/{fuji_id}", headers=admin_headers, json={"ai_label": None})
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["ai_label"] is None
            assert client.post("/products", headers=admin_headers, json={
                "name": "Bad", "ai_label": "unknown", "price_per_kg": 1,
            }).status_code == 422
            response=client.post("/device/transactions",headers=device_headers,json={
                "client_transaction_id":str(uuid4()),"sale_confirmed":True,"expected_price_per_kg":72000,
                "product_code":"tao_gala","weight_g":200,"confidence":.9})
            assert response.status_code==410
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_optional_product_image_upload_and_replacement(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(product_images, "IMAGE_DIR", tmp_path / "products")
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Admin(username="admin", password_hash=hash_password("secret")))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    png = b"\x89PNG\r\n\x1a\n" + b"test-image"
    jpeg = b"\xff\xd8\xff" + b"new-image"
    try:
        with TestClient(app) as client:
            token = client.post("/auth/login", json={"username": "admin", "password": "secret"}).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            device_headers = {"X-Device-Key": "test-device-key"}
            no_image = client.post("/products", headers=headers, json={
                "name": "Cam Vinh", "price_per_kg": 60000, "is_active": True,
            })
            assert no_image.status_code == 201, no_image.text
            assert no_image.json()["ai_label"] is None
            assert no_image.json()["image_url"] is None
            unlabeled_class = client.post("/products", headers=headers, json={
                "name": "Banana", "ai_label": None, "price_per_kg": 30000, "is_active": False,
            })
            assert unlabeled_class.status_code == 201, unlabeled_class.text
            assert unlabeled_class.json()["code"] == "banana"
            assert unlabeled_class.json()["ai_label"] is None
            for missing in ("name", "price_per_kg", "is_active"):
                payload = {"name": "Required fields", "price_per_kg": 1000, "is_active": True}
                del payload[missing]
                assert client.post("/products", headers=headers, json=payload).status_code == 422
            created = client.post("/products", headers=headers, data={
                "name": "Cam sành", "ai_label": "", "price_per_kg": "50000", "is_active": "true",
            }, files={"image": ("../../outside.png", png, "image/png")})
            assert created.status_code == 201, created.text
            product = created.json()
            assert product["code"] == "cam_sanh"
            assert product["ai_label"] is None
            old_url = product["image_url"]
            assert old_url.startswith("/product-images/") and old_url.endswith(".png")
            assert "/outside" not in old_url
            assert client.get(old_url).content == png
            assert client.get(old_url).headers["content-type"] == "image/png"
            assert client.get("/product-images/not-an-upload.png").status_code == 404
            catalog = client.get("/device/products", headers=device_headers).json()
            assert [(item["code"], item["ai_label"], item["image_url"]) for item in catalog] == [
                ("cam_vinh", None, None), ("cam_sanh", None, old_url),
            ]
            assigned = client.patch(f"/products/{product['id']}", headers=headers, json={"ai_label": " Cucumber "})
            assert assigned.status_code == 200, assigned.text
            assert assigned.json()["ai_label"] == "cucumber"
            cleared = client.patch(f"/products/{product['id']}", headers=headers,
                data={"ai_label": ""}, files={"image": ("new.jpeg", jpeg, "image/jpeg")})
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["ai_label"] is None
            assert client.get("/device/products", headers=device_headers).json()[1]["ai_label"] is None
            old_url = cleared.json()["image_url"]
            renamed = client.patch(f"/products/{product['id']}", headers=headers, json={"name": "Cam sành loại 1"})
            assert renamed.status_code == 200
            assert renamed.json()["code"] == "cam_sanh"
            assert renamed.json()["image_url"] == old_url
            replaced = client.patch(f"/products/{product['id']}", headers=headers,
                data={"price_per_kg": "55000"}, files={"image": ("new.jpeg", jpeg, "image/jpeg")})
            assert replaced.status_code == 200, replaced.text
            new_url = replaced.json()["image_url"]
            assert new_url != old_url and new_url.endswith(".jpeg")
            assert client.get(new_url).content == jpeg
            assert client.get(old_url).status_code == 404
            assert client.get(f"/products/{product['id']}", headers=headers).json()["image_url"] == new_url
            for filename, content in (("bad.gif", png), ("fake.png", jpeg), ("huge.png", png + b"x" * (5 * 1024 * 1024))):
                invalid = client.patch(f"/products/{product['id']}", headers=headers, data={"name": "Changed"},
                    files={"image": (filename, content)})
                assert invalid.status_code == 422, invalid.text
            duplicate = client.post("/products", headers=headers, data={
                "name": "CAM SÀNH", "ai_label": "cucumber", "price_per_kg": "50000", "is_active": "true",
            }, files={"image": ("other.png", png, "image/png")})
            assert duplicate.status_code == 409
            assert len(list(product_images.IMAGE_DIR.iterdir())) == 1
            assert client.get(f"/products/{product['id']}", headers=headers).json()["image_url"] == new_url
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_dashboard_uses_vietnam_day_at_utc_boundary(monkeypatch: MonkeyPatch) -> None:
    assert dashboard_api.day_bounds_utc(date(2026, 10, 14)) == (
        datetime(2026, 10, 13, 17, tzinfo=timezone.utc),
        datetime(2026, 10, 14, 17, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(dashboard_api, "vietnam_today", lambda: date(2026, 10, 14))
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        product = Product(code="banana", name="Banana", price_per_kg=30000)
        db.add_all([Admin(username="admin", password_hash=hash_password("secret")), product])
        db.flush()
        for timestamp, total in (
            (datetime(2026, 10, 13, 16, 30, tzinfo=timezone.utc), 3000),
            (datetime(2026, 10, 13, 17, 30, tzinfo=timezone.utc), 4800),
        ):
            db.add(Transaction(
                product_id=product.id, product_code=product.code, product_name=product.name,
                weight_g=100, price_per_kg=30000, total_price=total, confidence=0.9,
                created_at=timestamp,
            ))
            db.add(Order(
                order_code="SS-" + uuid4().hex, client_order_uuid=str(uuid4()), request_fingerprint="0" * 64,
                session_id="boundary-test", status="confirmed", payment_status="paid",
                total_weight_g=100, total_amount_vnd=total, created_at=timestamp,
                completed_at=timestamp, paid_at=timestamp,
                items=[OrderItem(product_id=product.id, product_code=product.code,
                    product_name_snapshot=product.name, weight_g=100,
                    price_per_kg_snapshot=30000, line_total_vnd=total, additions_count=1)],
            ))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            login = client.post("/auth/login", json={"username": "admin", "password": "secret"})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            summary = client.get("/dashboard/summary", headers=headers).json()
            assert summary["total_orders"] == 2
            assert summary["legacy_transactions"] == 2
            assert summary["total_revenue"] == 7800
            assert summary["today_paid_orders"] == 1
            assert summary["today_revenue"] == 4800
            assert summary["daily_revenue"][-2] == {"date": "2026-10-13", "revenue": 3000, "orders": 1}
            assert summary["daily_revenue"][-1] == {"date": "2026-10-14", "revenue": 4800, "orders": 1}
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
