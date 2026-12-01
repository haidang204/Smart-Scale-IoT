from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str
    jwt_secret_key: str
    device_api_key: str = Field(min_length=1)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    catalog_event_poll_seconds: float = Field(default=1.0, ge=0.2, le=5)
    catalog_sse_max_seconds: int = Field(default=300, ge=5, le=3600)
    sepay_enabled: bool = False
    sepay_bank: str = "VietinBank"
    sepay_account_number: str = ""
    sepay_webhook_api_key: str = ""
    sepay_payment_timeout_seconds: int = Field(default=300, ge=1, le=86400)
    cors_origins: str = "http://localhost:3000,http://localhost:5173,http://127.0.0.1:3000,http://127.0.0.1:5173"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
