from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.ai_labels import AI_LABELS, AI_LABEL_SET, normalize_ai_label
from app.core.product_codes import product_code_from_name


def normalize_code(value: str) -> str:
    return value.strip().lower()


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ai_label: str | None = None
    name: str = Field(min_length=1, max_length=200)
    price_per_kg: int = Field(gt=0, strict=True)
    is_active: bool

    @field_validator("ai_label", mode="before")
    @classmethod
    def validate_ai_label(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            return value
        label = normalize_ai_label(value)
        if label not in AI_LABEL_SET:
            raise ValueError(f"AI label must match an active YOLO11n class: {', '.join(AI_LABELS)}")
        return label

    @model_validator(mode="after")
    def validate_generated_code(self) -> "ProductCreate":
        code = product_code_from_name(self.name)
        if not code or len(code) > 100:
            raise ValueError("Product name must produce a nonempty code of at most 100 characters")
        return self

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Product name cannot be empty")
        return value


class ProductUpdate(BaseModel):
    ai_label: str | None = None
    name: str | None = Field(default=None, min_length=1, max_length=200)
    price_per_kg: int | None = Field(default=None, gt=0, strict=True)
    is_active: bool | None = None

    @field_validator("ai_label", mode="before")
    @classmethod
    def validate_ai_label(cls, value: object) -> object:
        return ProductCreate.validate_ai_label(value)

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Product name cannot be empty")
        return value


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    ai_label: str | None
    image_url: str | None
    name: str
    price_per_kg: int
    is_active: bool
    created_at: datetime
    updated_at: datetime
