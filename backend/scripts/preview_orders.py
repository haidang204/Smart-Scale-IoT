"""Disposable loopback-only UI test fixture; no production configuration/data."""
import os
from pathlib import Path
import tempfile
from uuid import uuid4


def main():
    with tempfile.TemporaryDirectory(prefix="smart-scale-order-ui-") as directory:
        os.environ["DATABASE_URL"] = "sqlite+pysqlite:///" + (Path(directory) / "ui.sqlite3").as_posix()
        os.environ["JWT_SECRET_KEY"] = "ui-test-secret-only-at-least-32-characters"
        os.environ["DEVICE_API_KEY"] = "ui-test-device-key"
        os.environ["CORS_ORIGINS"] = "http://127.0.0.1:5174"
        import uvicorn
        from sqlalchemy.orm import Session
        from app.core.database import Base, engine
        from app.core.security import hash_password
        from app.main import app
        from app.models import Admin, Product, Transaction
        from app.schemas.order import OrderCreate
        from app.services.orders import save_order, transition_order
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            db.add(Admin(username="ui-order-test", password_hash=hash_password("ui-order-test")))
            banana = Product(code="chuoi_test", name="Chuối", ai_label="banana", price_per_kg=30000)
            carrot = Product(code="ca_rot_test", name="Cà rốt", ai_label="carrot", price_per_kg=20000)
            db.add_all([banana, carrot]); db.commit()
            for index in range(25):
                order, _ = save_order(OrderCreate(client_order_uuid=uuid4(), session_id=f"session-ui-{index:02d}", device_id="scale-ui-test", items=[
                    {"product_id": banana.id, "weight_g": 1500, "expected_price_per_kg_vnd": 30000, "additions_count": 2},
                    {"product_id": carrot.id, "weight_g": 1000, "expected_price_per_kg_vnd": 20000},
                ]), db)
                if index % 3 == 0:
                    transition_order(order.id, "confirm", db); transition_order(order.id, "pay", db)
                elif index % 3 == 1:
                    transition_order(order.id, "cancel", db)
            db.add(Transaction(product_id=banana.id, product_code=banana.code, product_name="Chuối lịch sử", weight_g=100,
                               price_per_kg=30000, total_price=3000, confidence=.9))
            db.commit()
        try:
            uvicorn.run(app, host="127.0.0.1", port=18006, log_level="error")
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
