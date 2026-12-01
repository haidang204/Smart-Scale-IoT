from datetime import datetime, timezone

from pydantic import BaseModel, field_validator


class CatalogRevision(BaseModel):
    # An opaque decimal string avoids precision loss in JavaScript clients.
    revision: str


class CatalogProduct(BaseModel):
    product_id: int
    product_code: str
    name: str
    ai_label: str | None
    price_per_kg_vnd: int
    is_active: bool
    image_url: str | None
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class CatalogSnapshot(CatalogRevision):
    items: list[CatalogProduct]
