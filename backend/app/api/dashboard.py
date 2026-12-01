from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter
from sqlalchemy import func, select

from app.api.deps import CurrentAdmin, DbSession
from app.models.product import Product
from app.models.transaction import Transaction
from app.models.order import Order, OrderItem


router = APIRouter(prefix="/dashboard", tags=["dashboard"])
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))


def vietnam_today() -> date:
    return datetime.now(VIETNAM_TIMEZONE).date()


def day_bounds_utc(day: date) -> tuple[datetime, datetime]:
    start_local = datetime.combine(day, time.min, tzinfo=VIETNAM_TIMEZONE)
    return start_local.astimezone(timezone.utc), (start_local + timedelta(days=1)).astimezone(timezone.utc)


@router.get("/summary")
def summary(db: DbSession, _admin: CurrentAdmin) -> dict[str, object]:
    today = vietnam_today()
    start, end = day_bounds_utc(today)
    eligible = (Order.status == "confirmed", Order.payment_status == "paid")
    total_count = db.scalar(select(func.count(Order.id))) or 0
    paid_count, total_revenue, sold_weight = db.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total_amount_vnd), 0), func.coalesce(func.sum(Order.total_weight_g), 0)).where(*eligible)
    ).one()
    unpaid_count, unpaid_amount = db.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total_amount_vnd), 0))
        .where(Order.status != "cancelled", Order.payment_status != "paid")
    ).one()
    legacy_count, legacy_amount = db.execute(
        select(func.count(Transaction.id), func.coalesce(func.sum(Transaction.total_price), 0))
    ).one()
    legacy_unverified = db.scalar(select(func.count(Transaction.id)).where(Transaction.sale_confirmed.is_(None))) or 0
    today_count, today_revenue = db.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total_amount_vnd), 0))
        .where(*eligible, Order.paid_at >= start, Order.paid_at < end)
    ).one()
    top_products = db.execute(
        select(
            Product.code, Product.name,
            func.count(OrderItem.id).label("orders"),
            func.coalesce(func.sum(OrderItem.line_total_vnd), 0).label("revenue"),
            func.coalesce(func.sum(OrderItem.weight_g), 0).label("weight"),
        )
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id).where(*eligible)
        .group_by(Product.id, Product.code, Product.name)
        .order_by(func.sum(OrderItem.weight_g).desc(), func.sum(OrderItem.line_total_vnd).desc(), Product.id)
        .limit(5)
    ).all()
    daily_revenue = []
    for days_ago in range(6, -1, -1):
        day = today - timedelta(days=days_ago)
        day_start, day_end = day_bounds_utc(day)
        count, revenue = db.execute(
            select(func.count(Order.id), func.coalesce(func.sum(Order.total_amount_vnd), 0))
            .where(*eligible, Order.paid_at >= day_start, Order.paid_at < day_end)
        ).one()
        daily_revenue.append({"date": day.isoformat(), "revenue": int(revenue), "orders": count})
    return {
        "total_orders": total_count, "paid_orders": paid_count, "total_revenue": int(total_revenue),
        "revenue_by_method": {method: int(db.scalar(select(func.coalesce(func.sum(Order.total_amount_vnd), 0))
                              .where(*eligible, Order.payment_method == method)) or 0) for method in ("cash", "qr")},
        "unclassified_paid_revenue": int(db.scalar(select(func.coalesce(func.sum(Order.total_amount_vnd), 0))
                                          .where(*eligible, Order.payment_method.is_(None))) or 0),
        "today_paid_orders": today_count, "today_revenue": int(today_revenue),
        "sold_weight_g": float(sold_weight), "unpaid_orders": unpaid_count, "unpaid_amount_vnd": int(unpaid_amount),
        "legacy_transactions": legacy_count, "legacy_amount_vnd": int(legacy_amount), "legacy_unverified": legacy_unverified,
        "order_statuses": {state: db.scalar(select(func.count(Order.id)).where(Order.status == state)) or 0
                           for state in ("recorded", "confirmed", "cancelled")},
        "top_products": [
            {"product_code": code, "product_name": name, "orders": count, "revenue": int(revenue), "weight_g": float(weight)}
            for code, name, count, revenue, weight in top_products
        ],
        "daily_revenue": daily_revenue,
    }
