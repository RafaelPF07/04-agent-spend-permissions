"""Settings from environment / .env. PLUMBING."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="AGENTSPEND_", extra="ignore", env_file_encoding="utf-8"
    )

    database_url: str = "sqlite:///data/db/agentspend.db"
    # "fake" uses the in-memory provider (default, offline). "stripe" uses Stripe TEST mode.
    payment_provider: Literal["fake", "stripe"] = "fake"
    stripe_secret_key: str = Field(default="", validation_alias="STRIPE_SECRET_KEY")
    stripe_webhook_secret: str = Field(default="", validation_alias="STRIPE_WEBHOOK_SECRET")
    default_currency: str = "GBP"
    # Deny payments the owner's wallet cannot cover. Off means the owner is billed later.
    require_funded_wallet: bool = True
    log_level: str = "INFO"

    @field_validator("stripe_secret_key")
    @classmethod
    def _test_keys_only(cls, v: str) -> str:
        if v and not (v.startswith("sk_test_") or v.startswith("rk_test_")):
            raise ValueError(
                "STRIPE_SECRET_KEY must be a TEST key (sk_test_ or rk_test_). "
                "This project never uses live keys."
            )
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
