"""All payment writers lock Order first, then its attempts (PostgreSQL).

Bank receipt insertion and payment/order updates commit atomically. No network I/O.
"""
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.order import Order
from app.models.payment import BankTransaction, PaymentAttempt
from app.schemas.payment import SePayPayload

CODE = re.compile(r"(?<![A-Z0-9])SS[0-9]{24}(?![A-Z0-9])", re.ASCII)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def locked_order(db: Session, *, order_id=None, client_uuid=None) -> Order:
    condition = Order.id == order_id if order_id is not None else Order.client_order_uuid == str(client_uuid)
    order = db.scalar(select(Order).where(condition).with_for_update().execution_options(populate_existing=True))
    if order is None:
        raise HTTPException(404, "Order not found")
    return order


def expire(order: Order, db: Session) -> None:
    now = datetime.now(timezone.utc)
    for attempt in order.payments:
        if attempt.payment_status == "pending" and attempt.expires_at and utc(attempt.expires_at) <= now:
            attempt.payment_status = "expired"
            if attempt is order.current_payment and order.payment_status == "pending":
                order.payment_status = "expired"


def expire_due(db: Session) -> None:
    due = select(PaymentAttempt.order_id).where(PaymentAttempt.payment_status == "pending",
                                               PaymentAttempt.expires_at <= datetime.now(timezone.utc))
    for order in db.scalars(select(Order).where(Order.id.in_(due)).order_by(Order.id).with_for_update()
                            .execution_options(populate_existing=True)):
        expire(order, db)
    db.flush()


def checked_amount(order: Order) -> int:
    # Recompute using immutable, backend-validated price and weight snapshots.
    amounts = [int((item.weight_g * Decimal(item.price_per_kg_snapshot) / 1000)
                   .quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)) for item in order.items]
    if not amounts or any(a != i.line_total_vnd for a, i in zip(amounts, order.items)) or sum(amounts) != order.total_amount_vnd:
        raise HTTPException(409, "Order snapshot totals require reconciliation")
    return sum(amounts)


def start_payment(db: Session, order: Order, method: str, request_id: str) -> PaymentAttempt:
    previous = db.scalar(select(PaymentAttempt).where(PaymentAttempt.request_id == request_id))
    expire(order, db)
    if previous:
        if previous.order_id != order.id or previous.payment_method != method:
            raise HTTPException(409, "request_id already belongs to another payment")
        db.commit()
        return previous
    if order.status == "cancelled" or order.payment_status in ("paid", "needs_review"):
        raise HTTPException(409, "Order cannot accept a new payment")
    amount = checked_amount(order)
    settings = get_settings()
    if method == "qr":
        if not settings.sepay_enabled or not settings.sepay_account_number.strip() or not settings.sepay_bank.strip() or not settings.sepay_webhook_api_key:
            raise HTTPException(503, "SePay is disabled or incompletely configured")
        if amount <= 0:
            raise HTTPException(409, "QR requires a positive VND amount")
        if order.current_payment and order.current_payment.payment_status == "pending":
            raise HTTPException(409, "Cancel the active payment before creating another QR")
    # Explicit cash confirmation may replace a pending QR, retaining its code/history.
    for old in order.payments:
        if old.payment_status == "pending":
            old.payment_status = "cancelled"
    now = datetime.now(timezone.utc)
    attempt = PaymentAttempt(
        order_id=order.id, request_id=request_id, payment_method=method,
        payment_status="pending" if method == "qr" else "paid", payment_amount=amount,
        payment_code="SS" + f"{secrets.randbelow(10**24):024d}" if method == "qr" else None,
        bank=settings.sepay_bank.strip() if method == "qr" else None,
        account_number=settings.sepay_account_number.strip() if method == "qr" else None,
        created_at=now, expires_at=now + timedelta(seconds=settings.sepay_payment_timeout_seconds) if method == "qr" else None,
        paid_at=now if method == "cash" else None,
    )
    order.payments.append(attempt)
    order.payment_method, order.payment_status = method, attempt.payment_status
    if order.status == "recorded":
        order.status, order.completed_at = "confirmed", now
    if method == "cash":
        order.paid_at = now
    db.add(attempt)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        saved = db.scalar(select(PaymentAttempt).where(PaymentAttempt.request_id == request_id))
        if saved and saved.order_id == order.id and saved.payment_method == method:
            return saved
        raise HTTPException(409, "Payment identity conflict; retry the same request_id") from None
    return attempt


def cancel_payment(db: Session, order: Order, payment_id: int) -> PaymentAttempt:
    expire(order, db)
    attempt = next((p for p in order.payments if p.id == payment_id), None)
    if attempt is None:
        raise HTTPException(404, "Payment not found for this order")
    if attempt.payment_method != "qr" or attempt.payment_status in ("paid", "needs_review"):
        raise HTTPException(409, "Payment cannot be cancelled")
    if attempt.payment_status == "pending":
        attempt.payment_status = "cancelled"
        if attempt is order.current_payment:
            order.payment_status = "cancelled"
    db.commit()
    return attempt


def receive_webhook(db: Session, body: SePayPayload, raw: str) -> None:
    if db.scalar(select(BankTransaction.id).where(BankTransaction.sepay_transaction_id == body.id)):
        return
    content_codes = set(CODE.findall(body.content.upper()))
    provided = body.code.upper() if body.code else None
    candidates = content_codes | ({provided} if provided else set())
    attempt = None
    if len(candidates) == 1:
        attempt = db.scalar(select(PaymentAttempt).where(PaymentAttempt.payment_code == next(iter(candidates))))
    order = locked_order(db, order_id=attempt.order_id) if attempt else None
    if order:
        # Reload attempts after the order lock: another worker may have just paid/cancelled.
        attempt = next(p for p in order.payments if p.id == attempt.id)
        expire(order, db)
    outcome = "unknown_code" if len(candidates) <= 1 else "ambiguous_code"
    if attempt:
        now = datetime.now(timezone.utc)
        if body.transferType != "in":
            outcome = "outgoing"
        elif body.accountNumber != attempt.account_number:
            outcome = "wrong_account"
        elif body.transferAmount != attempt.payment_amount:
            outcome = "underpaid" if body.transferAmount < attempt.payment_amount else "overpaid"
        elif order.payment_status == "paid" or attempt.payment_status == "paid":
            outcome = "double_payment"
        elif order.status == "cancelled" or attempt.payment_status == "cancelled":
            outcome = "after_cancellation"
        elif attempt.payment_status == "expired" or (attempt.expires_at and body.transactionDate >= utc(attempt.expires_at)):
            outcome = "after_expiry"
        elif body.transactionDate < utc(attempt.created_at).replace(microsecond=0) or body.transactionDate > now + timedelta(minutes=5):
            outcome = "invalid_bank_date"
        elif order.status != "confirmed" or order.current_payment.id != attempt.id or order.payment_status != "pending" or attempt.payment_status != "pending":
            outcome = "invalid_state"
        else:
            try:
                amount = checked_amount(order)
            except HTTPException:
                amount = -1
            outcome = "matched" if amount == body.transferAmount else "snapshot_mismatch"
        if outcome == "matched":
            order.payment_status, order.paid_at = "paid", body.transactionDate
            attempt.payment_status, attempt.paid_at = "paid", body.transactionDate
            attempt.sepay_transaction_id = body.id
        elif outcome != "outgoing":
            # Never undo a proven payment; discrepancies remain visible in the ledger.
            if attempt.payment_status not in ("paid", "cancelled", "expired"):
                attempt.payment_status = "needs_review"
            if order.payment_status != "paid":
                order.payment_status = "needs_review"
    elif body.transferType == "out":
        outcome = "outgoing"
    receipt = BankTransaction(
        sepay_transaction_id=body.id, payment_attempt_id=attempt.id if attempt else None,
        account_number=body.accountNumber, transfer_type=body.transferType,
        transfer_amount=body.transferAmount, content=body.content, code=body.code,
        reference_code=body.referenceCode, transaction_date=body.transactionDate,
        outcome=outcome, raw_payload=raw,
    )
    db.add(receipt)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.scalar(select(BankTransaction.id).where(BankTransaction.sepay_transaction_id == body.id)):
            return
        raise
