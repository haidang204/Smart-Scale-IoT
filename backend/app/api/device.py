from fastapi import APIRouter, Depends, Response
from uuid import UUID
from sqlalchemy import select

from app.api.deps import DbSession, require_device_key
from app.models.product import Product
from app.schemas.device import DeviceProductRead
from app.schemas.transaction import TransactionCreate
from app.services.transactions import reject_legacy_write
from app.schemas.legacy_write import LegacyWriteDisabledResponse
from app.models.order import Order
from app.schemas.order import OrderCreate, OrderProductRead, OrderRead
from app.services.orders import save_order
from app.services.order_guard import check_order_uuid


router = APIRouter(prefix="/device", tags=["device"], dependencies=[Depends(require_device_key)])


@router.post("/orders", response_model=OrderRead, status_code=201, responses={
    200: {"model": OrderRead, "description": "Idempotent replay; current saved order"},
    400: {"description": "Product unavailable"}, 401: {"description": "Missing or invalid device key"},
    404: {"description": "Product not found"}, 409: {"description": "UUID conflict or catalog price changed"},
    410: {"description": "ORDER_RETIRED; terminal replay rejection"},
})
def create_device_order(body: OrderCreate, db: DbSession, response: Response) -> Order:
    order, created = save_order(body, db)
    response.status_code = 201 if created else 200
    return order


@router.get("/orders/{client_order_uuid}", response_model=OrderRead, responses={
    409: {"description": "ORDER_IDENTITY_CONFLICT; reconciliation required"},
    410: {"description": "ORDER_RETIRED; terminal replay rejection"},
})
def get_device_order(client_order_uuid: UUID, db: DbSession, response: Response) -> Order:
    response.headers["Cache-Control"] = "no-store"
    from app.services.payments import expire, locked_order
    check_order_uuid(db, client_order_uuid)
    order = locked_order(db, client_uuid=client_order_uuid)
    expire(order, db)
    db.commit()
    return order


@router.get("/order-products", response_model=list[OrderProductRead])
def order_products(db: DbSession) -> list[OrderProductRead]:
    """Versioned order catalog: explicit numeric IDs, SKU and AI label are separate."""
    return [OrderProductRead(product_id=p.id, product_code=p.code, ai_label=p.ai_label,
             name=p.name, price_per_kg_vnd=p.price_per_kg, image_url=p.image_url)
            for p in list_device_products(db)]


@router.get("/products", response_model=list[DeviceProductRead])
def list_device_products(db: DbSession) -> list[Product]:
    return list(db.scalars(
        select(Product)
        .where(Product.is_active.is_(True), Product.is_deleted.is_(False))
        .order_by(Product.id)
    ))


@router.post("/transactions", deprecated=True, status_code=410,
             response_model=LegacyWriteDisabledResponse,
             summary="Legacy transaction writes disabled",
             description="Valid authenticated requests return LEGACY_TRANSACTION_DISABLED. Use Order + Payment; requests are never converted.",
             responses={401: {"description": "Missing or invalid device key"}})
def create_device_transaction(body: TransactionCreate) -> LegacyWriteDisabledResponse:
    reject_legacy_write()
