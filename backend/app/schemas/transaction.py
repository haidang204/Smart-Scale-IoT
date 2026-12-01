from datetime import datetime, timezone
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.product import normalize_code


class TransactionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_transaction_id: UUID
    sale_confirmed: bool = Field(strict=True)
    expected_price_per_kg: int = Field(ge=0, le=2147483647, strict=True)
    product_code: str = Field(min_length=1, max_length=100)
    weight_g: float = Field(gt=0, allow_inf_nan=False)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    image_path: str | None = Field(default=None, max_length=500)

    @field_validator("sale_confirmed")
    @classmethod
    def require_completed_sale(cls, value: bool) -> bool:
        if not value:
            raise ValueError("An explicit checkout confirmation is required; STABLE is not a sale")
        return value

    @field_validator("product_code", mode="before")
    @classmethod
    def lower_code(cls, value: object) -> object:
        return normalize_code(value) if isinstance(value, str) else value


class TransactionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    client_transaction_id: UUID | None
    sale_confirmed: bool | None
    product_id: int
    product_code: str
    product_name: str
    weight_g: float
    price_per_kg: int
    total_price: int
    confidence: float
    image_path: str | None
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def explicit_utc_timestamp(cls, value: datetime) -> datetime:
        # SQLite returns naive UTC values; PostgreSQL retains its timezone.
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class TransactionPage(BaseModel):
    items: list[TransactionRead]
    total: int
    page: int
    page_size: int
