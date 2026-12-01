"""Terminal Legacy write gate. Historical reads remain in the API layer."""
from typing import NoReturn
from fastapi import HTTPException
from sqlalchemy.orm import Session
from app.schemas.transaction import TransactionCreate

LEGACY_DISABLED_DETAIL = {"code": "LEGACY_TRANSACTION_DISABLED", "retryable": False}

def reject_legacy_write() -> NoReturn:
    # Unconditional: no flag, catalog lookup, replay lookup or write.
    raise HTTPException(status_code=410, detail=dict(LEGACY_DISABLED_DETAIL))

def save_transaction(body: TransactionCreate, db: Session) -> NoReturn:
    """Keep older callers' import/signature; no creation or replay is permitted."""
    reject_legacy_write()
