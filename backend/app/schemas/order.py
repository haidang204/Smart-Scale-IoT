from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

OrderStatus = Literal["recorded", "confirmed", "cancelled"]
PaymentStatus = Literal["unpaid", "pending", "paid", "expired", "cancelled", "needs_review"]


class OrderProductRead(BaseModel):
    product_id: int
    product_code: str
    ai_label: str | None
    name: str
    price_per_kg_vnd: int
    image_url: str | None


class OrderItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: int = Field(gt=0, le=2147483647, strict=True)
    weight_g: Decimal = Field(gt=0, le=1000000000, max_digits=13, decimal_places=3, allow_inf_nan=False)
    expected_price_per_kg_vnd: int = Field(ge=0, le=2147483647, strict=True)
    additions_count: int = Field(default=1, ge=1, le=1000000, strict=True)


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_order_uuid: UUID
    session_id: str = Field(min_length=1, max_length=100)
    device_id: str | None = Field(default=None, min_length=1, max_length=100)
    items: list[OrderItemCreate] = Field(min_length=1, max_length=100)

    @field_validator("session_id", "device_id")
    @classmethod
    def nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Must not be blank")
        return value


class OrderItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    product_id: int
    product_code: str
    product_name_snapshot: str
    ai_label_snapshot: str | None
    weight_g: Decimal
    price_per_kg_snapshot: int
    line_total_vnd: int
    additions_count: int

    @field_serializer("weight_g")
    def serialize_weight(self, value: Decimal) -> float:
        return float(value)


class OrderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    order_code: str
    display_code: str = Field(description="Stable short code derived from Order ID, e.g. DH-000077; at least six digits")
    client_order_uuid: UUID
    session_id: str
    device_id: str | None
    status: OrderStatus
    payment_status: PaymentStatus
    payment_method: Literal["cash", "qr"] | None
    payment_code: str | None
    payment_amount: int
    sepay_transaction_id: int | None
    expires_at: datetime | None
    qr_url: str | None = Field(description="Server-generated https://vietqr.app/img URL; VietinBank des is SEVQR + space + payment_code. Display unchanged; do not reconstruct on Pi.")
    total_weight_g: Decimal
    total_amount_vnd: int
    created_at: datetime
    completed_at: datetime | None
    paid_at: datetime | None
    cancelled_at: datetime | None
    items: list[OrderItemRead]

    @field_serializer("total_weight_g")
    def serialize_weight(self, value: Decimal) -> float:
        return float(value)

    @field_validator("created_at", "completed_at", "paid_at", "cancelled_at", "expires_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


class OrderPage(BaseModel):
    items: list[OrderRead]
    total: int
    page: int
    page_size: int


class OrderAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["confirm", "pay", "cancel"]
