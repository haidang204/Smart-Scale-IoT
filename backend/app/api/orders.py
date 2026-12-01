from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from app.api.deps import CurrentAdmin, DbSession
from app.core.order_codes import order_id_from_display_code
from app.models.order import Order, OrderItem
from app.schemas.order import OrderAction, OrderPage, OrderRead, OrderStatus, PaymentStatus
from app.services.orders import transition_order
from app.services.payments import expire, expire_due, locked_order

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("", response_model=OrderPage)
def list_orders(
    db: DbSession, _admin: CurrentAdmin,
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    order_code: str | None = Query(None, max_length=40),
    display_code: str | None = Query(None, max_length=40, description="Exact short code, e.g. DH-000077 (case-insensitive)"),
    status: OrderStatus | None = None, payment_status: PaymentStatus | None = None,
    payment_method: Literal["cash", "qr"] | None = None,
    product_id: int | None = Query(None, gt=0),
    date_from: datetime | None = None, date_to: datetime | None = None,
) -> OrderPage:
    if any(value is not None and value.tzinfo is None for value in (date_from, date_to)):
        raise HTTPException(422, "Dates must include a timezone")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(400, "date_from must be before date_to")
    expire_due(db)
    query = select(Order)
    if order_code:
        query = query.where(Order.order_code.contains(order_code.strip().upper(), autoescape=True))
    if display_code and display_code.strip():
        # Query by the existing PK index; no new sequence, stored code or backfill.
        order_id = order_id_from_display_code(display_code)
        query = query.where(Order.id == (order_id if order_id is not None else -1))
    if status:
        query = query.where(Order.status == status)
    if payment_status:
        query = query.where(Order.payment_status == payment_status)
    if payment_method:
        query = query.where(Order.payment_method == payment_method)
    if product_id:
        query = query.where(Order.items.any(OrderItem.product_id == product_id))
    if date_from:
        query = query.where(Order.created_at >= date_from)
    if date_to:
        query = query.where(Order.created_at <= date_to)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    items = list(db.scalars(query.order_by(Order.created_at.desc(), Order.id.desc()).offset((page - 1) * page_size).limit(page_size)))
    db.commit()
    return OrderPage(items=[OrderRead.model_validate(item) for item in items], total=total, page=page, page_size=page_size)


@router.get("/{order_id}", response_model=OrderRead)
def get_order(order_id: int, db: DbSession, _admin: CurrentAdmin) -> Order:
    order = locked_order(db, order_id=order_id)
    expire(order, db)
    db.commit()
    return order


@router.patch("/{order_id}", response_model=OrderRead)
def update_order(order_id: int, body: OrderAction, db: DbSession, _admin: CurrentAdmin) -> Order:
    return transition_order(order_id, body.action, db)
