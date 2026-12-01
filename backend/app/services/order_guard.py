"""Transaction-scoped UUID serialization shared by create/replay and clone retirement."""
import hashlib
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.retired_order import RetiredOrder


def lock_order_uuid(db: Session, client_uuid: str | UUID) -> str:
    key = str(UUID(str(client_uuid)))
    if db.get_bind().dialect.name == "postgresql":
        # A repeatable-read snapshot can predate a wait on the advisory lock and
        # hide the just-committed tombstone. Reject unsupported isolation safely.
        if db.connection().get_isolation_level() != "READ COMMITTED":
            raise HTTPException(503, {"code": "ORDER_GUARD_UNAVAILABLE", "client_order_uuid": key, "retryable": True},
                                headers={"Cache-Control": "no-store"})
        # Stable across processes/restarts. Hash collisions only serialize extra work.
        lock_id = int.from_bytes(hashlib.sha256(b"smart-scale/order-uuid/v1\0" + key.encode("ascii")).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
    # SQLite functional tests use its single writer. PostgreSQL is the supported
    # target for concurrent retirement, tested with independent real connections.
    return key


def check_order_uuid(db: Session, client_uuid: str | UUID) -> Order | None:
    key = lock_order_uuid(db, client_uuid)
    saved = db.scalar(select(Order).where(Order.client_order_uuid == key).execution_options(populate_existing=True))
    retired = db.get(RetiredOrder, key, populate_existing=True)
    if retired is not None:
        code = "ORDER_IDENTITY_CONFLICT" if saved is not None else "ORDER_RETIRED"
        raise HTTPException(
            409 if saved is not None else 410,
            {"code": code, "client_order_uuid": key, "retryable": False},
            headers={"Cache-Control": "no-store"},
        )
    return saved
