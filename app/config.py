from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    app_name: str = "Excel-Pine Automated Options Trading Platform"
    timezone: str = "Asia/Kolkata"

    # Safety: NEVER enable live trading by default
    live_trading_enabled: bool = False

    # PostgreSQL default
    database_url: str = "postgresql+asyncpg://trader:trader_password@localhost:5432/excel_pine_trading"

    # Fernet encryption key (base64 32-byte)
    credential_encryption_key: str = ""

    # Zebu MYNT / NorenOMS official endpoints
    zebu_rest_url: str = "https://go.mynt.in/NorenWClientTP"
    zebu_ws_url: str = "wss://go.mynt.in/NorenWSTP/"
    symbol_masters_base_url: str = "https://api.shoonya.com"

    # Optional static-IP egress proxy for Zebu REST calls (e.g., http://user:pass@static-ip:port)
    zebu_http_proxy: str = ""
    zebu_https_proxy: str = ""

    market_data_stale_seconds: int = 15
    max_order_retries: int = 3
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    @property
    def effective_zebu_proxy(self) -> str | None:
        import os
        proxy = (
            self.zebu_https_proxy
            or self.zebu_http_proxy
            or os.getenv("HTTPS_PROXY")
            or os.getenv("HTTP_PROXY")
            or ""
        ).strip()
        return proxy or None

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
