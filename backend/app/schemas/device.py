from pydantic import BaseModel, ConfigDict


class DeviceProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    ai_label: str | None
    image_url: str | None
    name: str
    price_per_kg: int
