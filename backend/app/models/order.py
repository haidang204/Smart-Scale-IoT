from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.order_codes import order_display_code

if TYPE_CHECKING:
    from app.models.payment import PaymentAttempt


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("status IN ('recorded', 'confirmed', 'cancelled')", name="ck_orders_status"),
        CheckConstraint("payment_status IN ('unpaid', 'pending', 'paid', 'expired', 'cancelled', 'needs_review')", name="ck_orders_payment"),
        CheckConstraint("payment_method IS NULL OR payment_method IN ('cash', 'qr')", name="ck_orders_method"),
        CheckConstraint("payment_status != 'paid' OR status = 'confirmed'", name="ck_orders_paid_confirmed"),
        CheckConstraint("total_weight_g > 0 AND total_amount_vnd >= 0", name="ck_orders_totals"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    client_order_uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    device_id: Mapped[str | None] = mapped_column(String(100))
    session_id: Mapped[str] = mapped_column(String(100), index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    payment_status: Mapped[str] = mapped_column(String(20), nullable=False)
    payment_method: Mapped[str | None] = mapped_column(String(10))
    total_weight_g: Mapped[Decimal] = mapped_column(Numeric(15, 3), nullable=False)
    total_amount_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    items: Mapped[list["OrderItem"]] = relationship(cascade="all, delete-orphan", lazy="selectin", order_by="OrderItem.product_id")
    payments: Mapped[list["PaymentAttempt"]] = relationship(back_populates="order", lazy="selectin", order_by="PaymentAttempt.id")

    @property
    def current_payment(self):
        return self.payments[-1] if self.payments else None

    @property
    def payment_code(self) -> str | None:
        return self.current_payment.payment_code if self.current_payment else None

    @property
    def payment_amount(self) -> int:
        return self.current_payment.payment_amount if self.current_payment else self.total_amount_vnd

    @property
    def sepay_transaction_id(self) -> int | None:
        return self.current_payment.sepay_transaction_id if self.current_payment else None

    @property
    def expires_at(self) -> datetime | None:
        return self.current_payment.expires_at if self.current_payment else None

    @property
    def qr_url(self) -> str | None:
        return self.current_payment.qr_url if self.current_payment else None

    @property
    def display_code(self) -> str:
        return order_display_code(self.id)


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        UniqueConstraint("order_id", "product_id", name="uq_order_items_product"),
        CheckConstraint("weight_g > 0", name="ck_order_items_weight"),
        CheckConstraint("price_per_kg_snapshot >= 0 AND line_total_vnd >= 0", name="ck_order_items_amounts"),
        CheckConstraint("additions_count > 0", name="ck_order_items_additions"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), index=True)
    product_code: Mapped[str] = mapped_column(String(100), index=True)
    product_name_snapshot: Mapped[str] = mapped_column(String(200))
    ai_label_snapshot: Mapped[str | None] = mapped_column(String(100))
    weight_g: Mapped[Decimal] = mapped_column(Numeric(15, 3), nullable=False)
    price_per_kg_snapshot: Mapped[int] = mapped_column(Integer)
    line_total_vnd: Mapped[int] = mapped_column(BigInteger)
    additions_count: Mapped[int] = mapped_column(Integer)
