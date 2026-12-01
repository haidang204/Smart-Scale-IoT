import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.order import Order, OrderItem
from app.models.product import Product
from app.schemas.order import OrderCreate
from app.services.order_guard import check_order_uuid


def canonical_items(body: OrderCreate) -> list[dict]:
    grouped = {}
    for item in body.items:
        saved = grouped.setdefault(item.product_id, {
            "product_id": item.product_id, "weight_g": Decimal(0),
            "expected_price_per_kg_vnd": item.expected_price_per_kg_vnd, "additions_count": 0,
        })
        if saved["expected_price_per_kg_vnd"] != item.expected_price_per_kg_vnd:
            raise HTTPException(422, "Duplicate product has inconsistent expected prices")
        saved["weight_g"] += item.weight_g
        saved["additions_count"] += item.additions_count
        if saved["weight_g"] > 1000000000 or saved["additions_count"] > 1000000:
            raise HTTPException(422, "Aggregated product exceeds supported limits")
    return [grouped[key] for key in sorted(grouped)]


def save_order(body: OrderCreate, db: Session) -> tuple[Order, bool]:
    # Check before payload canonicalization: a retired valid UUID stays retired
    # even if a retry changes product/price/weight fields within the schema.
    check_order_uuid(db, body.client_order_uuid)
    items = canonical_items(body)
    canonical = {
        "session_id": body.session_id, "device_id": body.device_id,
        "items": [{**item, "weight_g": format(item["weight_g"].normalize(), "f")} for item in items],
    }
    fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def existing() -> Order | None:
        order = db.scalar(select(Order).where(Order.client_order_uuid == str(body.client_order_uuid)))
        if order is not None and order.request_fingerprint != fingerprint:
            raise HTTPException(409, "client_order_uuid already belongs to a different order")
        return order

    saved = existing()
    if saved is not None:
        return saved, False
    # Lock catalog rows in a stable order so a price/availability update cannot
    # interleave with taking the order snapshots on PostgreSQL.
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_([i["product_id"] for i in items])).order_by(Product.id).with_for_update(read=True))}
    lines = []
    for item in items:
        product = products.get(item["product_id"])
        if product is None:
            raise HTTPException(404, f"Product {item['product_id']} not found")
        if product.is_deleted or not product.is_active:
            raise HTTPException(400, f"Product {product.id} is not available for sale")
        if product.price_per_kg != item["expected_price_per_kg_vnd"]:
            raise HTTPException(409, f"Product {product.id} price changed; refresh catalog and reconcile before retrying")
        amount = item["weight_g"] * Decimal(product.price_per_kg) / Decimal(1000)
        lines.append(OrderItem(
            product_id=product.id, product_code=product.code, product_name_snapshot=product.name,
            ai_label_snapshot=product.ai_label, weight_g=item["weight_g"],
            price_per_kg_snapshot=product.price_per_kg,
            line_total_vnd=int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)),
            additions_count=item["additions_count"],
        ))
    total_amount = sum(line.line_total_vnd for line in lines)
    if total_amount > 9007199254740991:
        raise HTTPException(422, "Order total exceeds the exact integer VND range")
    order = Order(
        order_code="SS-" + uuid4().hex.upper(), client_order_uuid=str(body.client_order_uuid),
        request_fingerprint=fingerprint, session_id=body.session_id, device_id=body.device_id,
        status="recorded", payment_status="unpaid",
        total_weight_g=sum((line.weight_g for line in lines), Decimal(0)),
        total_amount_vnd=total_amount, items=lines,
    )
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Rollback releases the advisory lock. Reacquire and recheck the ledger
        # before the existing-order retry path in this fresh transaction.
        check_order_uuid(db, body.client_order_uuid)
        saved = existing()
        if saved is not None:
            return saved, False
        raise HTTPException(409, "Order could not be created") from None
    db.refresh(order)
    return order, True


def transition_order(order_id: int, action: str, db: Session) -> Order:
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if order is None:
        raise HTTPException(404, "Order not found")
    now = datetime.now(timezone.utc)
    if action == "confirm":
        if order.status == "cancelled":
            raise HTTPException(409, "Cancelled order cannot be confirmed")
        if order.status == "recorded":
            order.status, order.completed_at = "confirmed", now
    elif action == "pay":
        if order.status != "confirmed":
            raise HTTPException(409, "Confirm sale before recording payment")
        if order.payment_status != "paid":
            if order.payment_method == "qr" or order.payment_status == "needs_review":
                raise HTTPException(409, "QR payment requires a verified bank transaction; use explicit cash confirmation to switch")
            from app.services.payments import start_payment
            start_payment(db, order, "cash", str(uuid4()))
    elif action == "cancel":
        if order.payment_status == "paid":
            raise HTTPException(409, "Paid orders require a refund workflow and cannot be cancelled")
        if order.status != "cancelled":
            order.status, order.cancelled_at = "cancelled", now
            for attempt in order.payments:
                if attempt.payment_status == "pending":
                    attempt.payment_status = "cancelled"
            if order.payment_status == "pending":
                order.payment_status = "cancelled"
    db.commit()
    db.refresh(order)
    return order
