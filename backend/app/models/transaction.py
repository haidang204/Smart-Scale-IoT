from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("weight_g > 0", name="ck_transactions_weight_positive"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_transactions_confidence_range"),
        CheckConstraint("price_per_kg >= 0", name="ck_transactions_price_nonnegative"),
        CheckConstraint("total_price >= 0", name="ck_transactions_total_nonnegative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # NULL identifies legacy rows whose checkout confirmation is unknown.
    client_transaction_id: Mapped[str | None] = mapped_column(String(36), unique=True, index=True, nullable=True)
    sale_confirmed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), index=True, nullable=False)
    product_code: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    product_name: Mapped[str] = mapped_column(String(200), nullable=False)
    weight_g: Mapped[float] = mapped_column(Float, nullable=False)
    price_per_kg: Mapped[int] = mapped_column(Integer, nullable=False)
    total_price: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    image_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False)
