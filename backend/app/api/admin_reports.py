"""Authenticated, read-only sales reporting. Never expires or transitions payments."""
import csv
import io
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import func, select

from app.api.deps import CurrentAdmin, DbSession
from app.api.dashboard import VIETNAM_TIMEZONE, day_bounds_utc, vietnam_today
from app.models.order import Order, OrderItem
from app.models.payment import BankTransaction, PaymentAttempt
from app.schemas.order import OrderPage, OrderRead, OrderStatus, PaymentStatus

router = APIRouter(prefix="/admin-reports", tags=["admin reports"])
Period = Literal["today", "yesterday", "7days", "30days", "month", "all", "custom"]
PAYMENT_LABELS = {"unpaid": "Chưa thanh toán", "pending": "Chờ chuyển khoản", "paid": "Đã thanh toán", "expired": "Hết hạn thanh toán", "cancelled": "Đã hủy thanh toán", "needs_review": "Cần đối soát"}
SALE_LABELS = {"recorded": "Đã ghi nhận", "confirmed": "Đã xác nhận bán", "cancelled": "Đã hủy đơn"}


def report_bounds(period: Period, date_from: date | None, date_to: date | None):
    today = vietnam_today()
    if period == "custom":
        if date_from is None or date_to is None:
            raise HTTPException(422, "Custom range requires both dates")
        first, last = date_from, date_to
    else:
        if date_from is not None or date_to is not None:
            raise HTTPException(422, "Dates require custom period")
        first, last = {
            "today": (today, today), "yesterday": (today - timedelta(days=1), today - timedelta(days=1)),
            "7days": (today - timedelta(days=6), today), "30days": (today - timedelta(days=29), today),
            "month": (today.replace(day=1), today), "all": (None, None),
        }[period]
    if first and (first == date.min or first > last or (last - first).days > 36600 or last == date.max):
        raise HTTPException(422, "Invalid date range")
    return first, last


@router.get("/sales-summary")
def sales_summary(db: DbSession, _admin: CurrentAdmin, period: Period = "today", date_from: date | None = None, date_to: date | None = None):
    first, last = report_bounds(period, date_from, date_to)
    eligible = [Order.status == "confirmed", Order.payment_status == "paid"]
    if first:
        eligible += [Order.paid_at >= day_bounds_utc(first)[0], Order.paid_at < day_bounds_utc(last)[1]]
    count, revenue, weight = db.execute(select(func.count(Order.id), func.coalesce(func.sum(Order.total_amount_vnd), 0), func.coalesce(func.sum(Order.total_weight_g), 0)).where(*eligible)).one()
    methods = {method or "unknown": int(amount) for method, amount in db.execute(select(Order.payment_method, func.sum(Order.total_amount_vnd)).where(*eligible).group_by(Order.payment_method))}
    # Aggregate paid timestamps in SQL to avoid loading whole Order/items/payment objects.
    daily = defaultdict(lambda: {"revenue": 0, "orders": 0})
    undated = 0
    for paid_at, amount, orders in db.execute(select(Order.paid_at, func.sum(Order.total_amount_vnd), func.count(Order.id)).where(*eligible).group_by(Order.paid_at)):
        if paid_at is None:
            undated += int(amount)
            continue
        local_day = (paid_at.replace(tzinfo=timezone.utc) if paid_at.tzinfo is None else paid_at).astimezone(VIETNAM_TIMEZONE).date()
        daily[local_day]["revenue"] += int(amount)
        daily[local_day]["orders"] += orders
    chart_first, chart_last = first or min(daily, default=vietnam_today()), last or max(daily, default=vietnam_today())
    monthly = (chart_last - chart_first).days > 93
    points = defaultdict(lambda: {"revenue": 0, "orders": 0})
    for day, values in daily.items():
        key = day.replace(day=1) if monthly else day
        points[key]["revenue"] += values["revenue"]
        points[key]["orders"] += values["orders"]
    cursor, end = (chart_first.replace(day=1), chart_last.replace(day=1)) if monthly else (chart_first, chart_last)
    chart = []
    while cursor <= end:
        chart.append({"date": cursor.isoformat(), **points[cursor]})
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1) if monthly else cursor + timedelta(days=1)
    top = db.execute(select(OrderItem.product_id, OrderItem.product_code, func.max(OrderItem.product_name_snapshot), func.sum(OrderItem.weight_g), func.sum(OrderItem.line_total_vnd), func.count(OrderItem.id)).join(Order, Order.id == OrderItem.order_id).where(*eligible).group_by(OrderItem.product_id, OrderItem.product_code).order_by(func.sum(OrderItem.weight_g).desc(), func.sum(OrderItem.line_total_vnd).desc(), OrderItem.product_id).limit(5)).all()
    recent = list(db.scalars(select(Order).order_by(Order.created_at.desc(), Order.id.desc()).limit(5)))
    return {"period": period, "date_from": first, "date_to": last, "timezone": "Asia/Ho_Chi_Minh", "bucket": "month" if monthly else "day",
            "paid_orders": count, "total_revenue": int(revenue), "sold_weight_g": float(weight), "average_order_vnd": int(revenue) / count if count else 0,
            "revenue_by_method": {"cash": methods.get("cash", 0), "qr": methods.get("qr", 0)}, "unclassified_paid_revenue": methods.get("unknown", 0), "undated_paid_revenue": undated,
            "daily_revenue": chart, "top_products": [{"product_id": p, "product_code": code, "product_name": name, "weight_g": float(g), "revenue": int(v), "orders": n} for p, code, name, g, v, n in top],
            "recent_orders": [OrderRead.model_validate(o) for o in recent],
            "attention": {"needs_review": db.scalar(select(func.count(Order.id)).where(Order.payment_status == "needs_review")) or 0,
                          "pending": db.scalar(select(func.count(Order.id)).where(Order.payment_status == "pending", Order.status != "cancelled")) or 0,
                          "reconciliation": db.scalar(select(func.count(BankTransaction.id)).where(BankTransaction.outcome.notin_(["matched", "outgoing"]))) or 0},
            "recent_scope": "current", "attention_scope": "current"}


def order_query(display_code=None, status=None, payment_status=None, payment_method=None, product_id=None, date_from=None, date_to=None, payment_group=None):
    from app.core.order_codes import order_id_from_display_code
    if any(v is not None and v.tzinfo is None for v in (date_from, date_to)):
        raise HTTPException(422, "Dates must include timezone")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Invalid date range")
    try:
        date_from = date_from.astimezone(timezone.utc) if date_from else None
        date_to = date_to.astimezone(timezone.utc) if date_to else None
    except (ValueError, OverflowError):
        raise HTTPException(422, "Date outside supported range") from None
    query = select(Order)
    if display_code and display_code.strip():
        identity = order_id_from_display_code(display_code)
        query = query.where(Order.id == (identity if identity is not None else -1))
    for column, value in ((Order.status, status), (Order.payment_status, payment_status), (Order.payment_method, payment_method)):
        if value:
            query = query.where(column == value)
    if payment_group == "waiting":
        query = query.where(Order.payment_status.in_(["unpaid", "pending"]), Order.status != "cancelled")
    if product_id:
        query = query.where(Order.items.any(OrderItem.product_id == product_id))
    if date_from:
        query = query.where(Order.created_at >= date_from)
    if date_to:
        query = query.where(Order.created_at <= date_to)
    return query


class OrderReportFilters:
    def __init__(self, display_code: str | None = Query(None, max_length=40), status: OrderStatus | None = None, payment_status: PaymentStatus | None = None,
                 payment_method: Literal["cash", "qr"] | None = None, product_id: int | None = Query(None, gt=0), date_from: datetime | None = None, date_to: datetime | None = None,
                 payment_group: Literal["waiting"] | None = None):
        self.query = order_query(display_code, status, payment_status, payment_method, product_id, date_from, date_to, payment_group)


from typing import Annotated
from fastapi import Depends
Filters = Annotated[OrderReportFilters, Depends()]


@router.get("/orders", response_model=OrderPage)
def report_orders(db: DbSession, _admin: CurrentAdmin, filters: Filters, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    total = db.scalar(select(func.count()).select_from(filters.query.subquery())) or 0
    items = db.scalars(filters.query.order_by(Order.created_at.desc(), Order.id.desc()).offset((page - 1) * page_size).limit(page_size))
    return OrderPage(items=[OrderRead.model_validate(o) for o in items], total=total, page=page, page_size=page_size)


def safe_csv_text(value):
    value = str(value or "")
    # Formula prefixes can be hidden behind whitespace/control characters in Excel.
    if value.lstrip(" \t\r\n\v\f\ufeff").startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


@router.get("/orders.csv")
def export_orders(db: DbSession, _admin: CurrentAdmin, filters: Filters):
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(["Mã đơn", "Thời gian Việt Nam", "Số loại sản phẩm", "Khối lượng (g)", "Giá trị đơn (VND)", "Phương thức", "Thanh toán", "Trạng thái bán", "Doanh thu đã thanh toán (VND)", "Giá trị chưa thanh toán (VND)"])
    # Scalar rows, not eager ORM collections; the export has no page limit.
    q = filters.query.with_only_columns(Order.id, Order.created_at, Order.total_weight_g, Order.total_amount_vnd, Order.payment_method, Order.payment_status, Order.status,
        select(func.count(OrderItem.id)).where(OrderItem.order_id == Order.id).correlate(Order).scalar_subquery()).order_by(Order.created_at.desc(), Order.id.desc())
    for identity, created, weight, amount, method, payment, sale, item_count in db.execute(q).yield_per(500):
        created = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created
        paid = sale == "confirmed" and payment == "paid"
        writer.writerow([safe_csv_text(f"DH-{identity:06d}"), safe_csv_text(created.astimezone(VIETNAM_TIMEZONE).strftime("%d/%m/%Y %H:%M:%S")), item_count, str(weight), amount,
                         safe_csv_text({"cash": "Tiền mặt", "qr": "QR"}.get(method, "Chưa xác định")), safe_csv_text(PAYMENT_LABELS[payment]), safe_csv_text(SALE_LABELS[sale]), amount if paid else 0, amount if payment != "paid" else 0])
    return Response(content=output.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="smart-scale-orders.csv"', "Cache-Control": "no-store"})


@router.get("/orders/{order_id}/receipts")
def order_receipts(order_id: int, db: DbSession, _admin: CurrentAdmin):
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    rows = db.execute(select(BankTransaction, PaymentAttempt.id).join(PaymentAttempt, PaymentAttempt.id == BankTransaction.payment_attempt_id).where(PaymentAttempt.order_id == order_id).order_by(BankTransaction.id)).all()
    return {"order_id": order_id, "received_amount_vnd": sum(b.transfer_amount for b, _ in rows if b.transfer_type == "in" and b.outcome != "wrong_account"),
            "items": [{"id": b.id, "payment_attempt_id": p, "transfer_type": b.transfer_type, "transfer_amount": b.transfer_amount, "outcome": b.outcome, "transaction_date": b.transaction_date,
                       "received_at": b.received_at, "sepay_transaction_id": b.sepay_transaction_id, "reference_code": b.reference_code} for b, p in rows], "source": "linked_bank_ledger"}
