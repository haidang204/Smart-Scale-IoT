from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.payment_qr import build_qr_url

if TYPE_CHECKING:
    from app.models.order import Order


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint("request_id", name="uq_payment_request"),
        UniqueConstraint("payment_code", name="uq_payment_code"),
        UniqueConstraint("sepay_transaction_id", name="uq_payment_sepay"),
        CheckConstraint("payment_method IN ('cash', 'qr')", name="ck_attempt_method"),
        CheckConstraint("payment_status IN ('pending', 'paid', 'expired', 'cancelled', 'needs_review')", name="ck_attempt_status"),
        CheckConstraint("payment_amount >= 0", name="ck_attempt_amount"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    request_id: Mapped[str] = mapped_column(String(36))
    payment_method: Mapped[str] = mapped_column(String(10))
    payment_status: Mapped[str] = mapped_column(String(20))
    payment_code: Mapped[str | None] = mapped_column(String(40))
    payment_amount: Mapped[int] = mapped_column(BigInteger)
    bank: Mapped[str | None] = mapped_column(String(50))
    account_number: Mapped[str | None] = mapped_column(String(100))
    sepay_transaction_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    order: Mapped["Order"] = relationship(back_populates="payments")

    @property
    def order_code(self) -> str:
        return self.order.order_code

    @property
    def display_code(self) -> str:
        return self.order.display_code

    @property
    def client_order_uuid(self) -> str:
        return self.order.client_order_uuid

    @property
    def total_amount_vnd(self) -> int:
        return self.order.total_amount_vnd

    @property
    def qr_url(self) -> str | None:
        if self.payment_method != "qr":
            return None
        return build_qr_url(bank=self.bank, account_number=self.account_number,
                            amount=self.payment_amount, payment_code=self.payment_code)


class BankTransaction(Base):
    __tablename__ = "sepay_bank_transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sepay_transaction_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    payment_attempt_id: Mapped[int | None] = mapped_column(ForeignKey("payment_attempts.id", ondelete="RESTRICT"), index=True)
    account_number: Mapped[str] = mapped_column(String(100))
    transfer_type: Mapped[str] = mapped_column(String(10))
    transfer_amount: Mapped[int] = mapped_column(BigInteger)
    content: Mapped[str] = mapped_column(Text)
    code: Mapped[str | None] = mapped_column(String(200))
    reference_code: Mapped[str] = mapped_column(String(200))
    transaction_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    outcome: Mapped[str] = mapped_column(String(40), index=True)
    raw_payload: Mapped[str] = mapped_column(Text)
