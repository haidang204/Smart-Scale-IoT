"""Durable replay evidence; deliberately independent of the deleted Order."""
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class RetiredOrder(Base):
    __tablename__ = "retired_orders"

    client_order_uuid: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint_version: Mapped[str] = mapped_column(String(40), nullable=False)
    common_item_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    common_item_fingerprint_version: Mapped[str] = mapped_column(String(40), nullable=False)
    original_order_id: Mapped[int] = mapped_column(Integer, nullable=False)
    original_order_code: Mapped[str] = mapped_column(String(100), nullable=False)
    manifest_identity: Mapped[str] = mapped_column(String(64), nullable=False)
    original_record_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    reason: Mapped[str] = mapped_column(String(100), nullable=False)
