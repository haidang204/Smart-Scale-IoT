from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


class CashConfirmation(PaymentRequest):
    confirmed: bool = Field(strict=True)

    @field_validator("confirmed")
    @classmethod
    def require_confirmation(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Explicit cash receipt confirmation is required")
        return value


class PaymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    order_id: int
    order_code: str
    display_code: str
    client_order_uuid: UUID
    total_amount_vnd: int
    request_id: UUID
    payment_method: str
    payment_status: str
    payment_code: str | None
    payment_amount: int
    sepay_transaction_id: int | None
    created_at: datetime
    paid_at: datetime | None
    expires_at: datetime | None
    qr_url: str | None = Field(description="Server-generated https://vietqr.app/img URL. VietinBank des starts with SEVQR + space; payment_code stays SS + 24 digits. Pi must display this URL unchanged.")

    @field_validator("created_at", "paid_at", "expires_at")
    @classmethod
    def utc(cls, value):
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


class SePayPayload(BaseModel):
    # Additional official fields (gateway, subAccount, accumulated...) remain in raw_payload.
    id: int = Field(strict=True, gt=0, le=9223372036854775807)
    accountNumber: str = Field(min_length=1, max_length=100)
    transferType: Literal["in", "out"]
    transferAmount: int = Field(strict=True, gt=0, le=9007199254740991)
    content: str = Field(max_length=10000)
    code: str | None = Field(default=None, max_length=200)
    referenceCode: str = Field(max_length=200)
    transactionDate: datetime

    @field_validator("transactionDate", mode="before")
    @classmethod
    def bank_date(cls, value):
        # SePay documents a local Vietnam wall-clock value, not Unix time.
        if not isinstance(value, str):
            raise ValueError("Expected YYYY-MM-DD HH:mm:ss in Vietnam time")
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        return parsed.replace(tzinfo=timezone(timedelta(hours=7))).astimezone(timezone.utc)
