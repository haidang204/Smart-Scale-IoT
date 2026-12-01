"""Database-backed SSE invalidation, with no per-worker event queues."""
import asyncio
import json
from time import monotonic

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.models.catalog import CatalogState
from app.models.product import Product
from app.schemas.catalog import CatalogProduct, CatalogSnapshot


def catalog_revision(db: Session) -> str:
    try:
        value = db.scalar(select(CatalogState.revision).where(CatalogState.id == 1))
    except SQLAlchemyError:
        raise HTTPException(503, "Catalog revision unavailable; check migration 0007") from None
    if value is None:
        raise HTTPException(503, "Catalog revision unavailable; check migration 0007")
    return str(value)


def catalog_snapshot(db: Session) -> CatalogSnapshot:
    # One SQL statement yields a coherent revision + rows under PostgreSQL MVCC,
    # including the empty-catalog case. Do not label rows from a later SELECT.
    try:
        rows = db.execute(
            select(CatalogState.revision, Product).select_from(CatalogState)
            .outerjoin(Product, Product.is_deleted.is_(False))
            .where(CatalogState.id == 1).order_by(Product.id)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(503, "Catalog revision unavailable; check migration 0007") from None
    if not rows:
        raise HTTPException(503, "Catalog revision unavailable; check migration 0007")
    return CatalogSnapshot(revision=str(rows[0][0]), items=[
        CatalogProduct(product_id=p.id, product_code=p.code, name=p.name, ai_label=p.ai_label,
                       price_per_kg_vnd=p.price_per_kg, is_active=p.is_active,
                       image_url=p.image_url, updated_at=p.updated_at)
        for _, p in rows if p is not None
    ])


def catalog_etag(revision: str) -> str:
    return f'"catalog-{revision}"'


def etag_matches(header: str | None, etag: str) -> bool:
    return header is not None and any(
        tag.strip().removeprefix("W/") in ("*", etag) for tag in header.split(",")
    )


def fresh_revision(bind: Engine) -> str:
    # Release the connection and transaction on every tick. Independent worker
    # processes see the same committed cursor without a long-running snapshot.
    with Session(bind) as db:
        return catalog_revision(db)


async def catalog_events(bind: Engine, request: Request, *, poll_seconds: float, max_seconds: int):
    last_revision = None
    started = heartbeat = monotonic()
    while monotonic() - started < max_seconds:
        if await request.is_disconnected():
            return
        try:
            current = await run_in_threadpool(fresh_revision, bind)
        except HTTPException:
            yield 'retry: 3000\nevent: catalog.unavailable\ndata: {"retry_after_seconds":3}\n\n'
            return
        # Always resync on connect/reconnect, even if Last-Event-ID matches.
        # Events invalidate a cache; they do not replay individual row changes.
        if current != last_revision:
            yield f"id: {current}\nevent: catalog.updated\nretry: 2000\ndata: {json.dumps({'revision': current})}\n\n"
            last_revision = current
            heartbeat = monotonic()
        elif monotonic() - heartbeat >= 15:
            yield ": heartbeat\n\n"
            heartbeat = monotonic()
        await asyncio.sleep(poll_seconds)
