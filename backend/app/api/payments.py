import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentAdmin, DbSession, require_device_key
from app.core.config import get_settings
from app.models.payment import BankTransaction
from app.schemas.payment import CashConfirmation, PaymentRead, PaymentRequest, SePayPayload
from app.services.payments import cancel_payment, expire, locked_order, receive_webhook, start_payment, utc

device_router = APIRouter(prefix="/device/orders/{client_order_uuid}", tags=["device payments"], dependencies=[Depends(require_device_key)])
admin_router = APIRouter(prefix="/payments", tags=["payments"])
webhook_router = APIRouter(tags=["sepay webhook"])


@device_router.post("/payments/qr", response_model=PaymentRead)
def qr(client_order_uuid: UUID, body: PaymentRequest, db: DbSession):
    return start_payment(db, locked_order(db, client_uuid=client_order_uuid), "qr", str(body.request_id))


@device_router.post("/payments/cash/confirm", response_model=PaymentRead)
def cash(client_order_uuid: UUID, body: CashConfirmation, db: DbSession):
    return start_payment(db, locked_order(db, client_uuid=client_order_uuid), "cash", str(body.request_id))


@device_router.get("/payments", response_model=list[PaymentRead])
def history(client_order_uuid: UUID, db: DbSession, response: Response):
    response.headers["Cache-Control"] = "no-store"
    order = locked_order(db, client_uuid=client_order_uuid)
    expire(order, db)
    db.commit()
    return order.payments


@device_router.post("/payments/{payment_id}/cancel", response_model=PaymentRead)
def cancel(client_order_uuid: UUID, payment_id: int, db: DbSession):
    return cancel_payment(db, locked_order(db, client_uuid=client_order_uuid), payment_id)


@admin_router.get("/reconciliation")
def reconciliation(db: DbSession, _admin: CurrentAdmin, page: int = 1, page_size: int = 20):
    from fastapi import HTTPException
    if page < 1 or not 1 <= page_size <= 100:
        raise HTTPException(422, "Invalid pagination")
    query = select(BankTransaction).where(BankTransaction.outcome.notin_(["matched", "outgoing"]))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(BankTransaction.id.desc()).offset((page - 1) * page_size).limit(page_size))
    from app.models.payment import PaymentAttempt
    return {"items": [{"id": r.id, "sepay_transaction_id": r.sepay_transaction_id,
                       "order_id": db.get(PaymentAttempt, r.payment_attempt_id).order_id if r.payment_attempt_id else None,
                       "payment_attempt_id": r.payment_attempt_id, "payment_code": r.code,
                       "transfer_amount": r.transfer_amount, "content": r.content,
                       "reference_code": r.reference_code, "transaction_date": utc(r.transaction_date),
                       "received_at": utc(r.received_at), "outcome": r.outcome} for r in rows],
            "total": total, "page": page, "page_size": page_size}


@admin_router.get("/orders/{order_id}/history", response_model=list[PaymentRead])
def admin_history(order_id: int, db: DbSession, _admin: CurrentAdmin):
    order = locked_order(db, order_id=order_id)
    expire(order, db)
    db.commit()
    return order.payments


@webhook_router.post("/api/webhooks/sepay")
async def sepay(request: Request, db: DbSession, authorization: str | None = Header(None)):
    settings = get_settings()
    if not settings.sepay_enabled or not settings.sepay_webhook_api_key or not settings.sepay_account_number.strip():
        return JSONResponse({"success": False, "message": "SePay unavailable"}, status_code=503)
    expected = "Apikey " + settings.sepay_webhook_api_key
    if not secrets.compare_digest((authorization or "").encode(), expected.encode()):
        return JSONResponse({"success": False, "message": "Unauthorized"}, status_code=401)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"success": False, "message": "Use application/json"}, status_code=415)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 65536:
            return JSONResponse({"success": False, "message": "Payload too large"}, status_code=413)
    try:
        body = SePayPayload.model_validate_json(bytes(raw))
        decoded = bytes(raw).decode("utf-8")
    except (ValidationError, UnicodeDecodeError):
        return JSONResponse({"success": False, "message": "Invalid payload"}, status_code=422)
    await run_in_threadpool(receive_webhook, db, body, decoded)
    return {"success": True}
