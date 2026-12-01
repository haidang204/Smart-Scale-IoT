from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import func, select

from app.api.deps import CurrentAdmin, DbSession
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionCreate, TransactionPage, TransactionRead
from app.services.transactions import save_transaction
from app.schemas.legacy_write import LegacyWriteDisabledResponse


router = APIRouter(prefix="/transactions", tags=["transactions"])


@router.post("", deprecated=True, status_code=410, response_model=LegacyWriteDisabledResponse,
             summary="Legacy transaction writes disabled",
             description="Historical GET endpoints remain available; valid authenticated writes are terminally rejected.")
def create_transaction(body: TransactionCreate, db: DbSession, _admin: CurrentAdmin) -> LegacyWriteDisabledResponse:
    save_transaction(body, db)


@router.get("", response_model=TransactionPage)
def list_transactions(
    db: DbSession, _admin: CurrentAdmin,
    page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
    product_code: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None,
) -> TransactionPage:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="date_from must be before date_to")
    query = select(Transaction)
    if product_code:
        query = query.where(Transaction.product_code == product_code.strip().lower())
    if date_from:
        query = query.where(Transaction.created_at >= date_from)
    if date_to:
        query = query.where(Transaction.created_at <= date_to)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    items = list(db.scalars(query.order_by(Transaction.created_at.desc(), Transaction.id.desc()).offset((page - 1) * page_size).limit(page_size)))
    return TransactionPage(items=[TransactionRead.model_validate(item) for item in items], total=total, page=page, page_size=page_size)


@router.get("/{transaction_id}", response_model=TransactionRead)
def get_transaction(transaction_id: int, db: DbSession, _admin: CurrentAdmin) -> Transaction:
    transaction = db.get(Transaction, transaction_id)
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return transaction
