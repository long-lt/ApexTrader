from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEMO_REST_URL = "https://demo-fapi.binance.com"
DEMO_WS_URL = "wss://demo-fstream.binance.com"
ALLOWED_SYMBOLS = {"BTCUSDT", "ETHUSDT", "SOLUSDT"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    app_env: Literal["demo"] = "demo"
    binance_rest_url: str = DEMO_REST_URL
    binance_ws_url: str = DEMO_WS_URL
    binance_api_key: SecretStr = SecretStr("")
    binance_api_secret: SecretStr = SecretStr("")
    symbols: str = "BTCUSDT,ETHUSDT,SOLUSDT"
    poll_seconds: int = Field(default=30, ge=10, le=300)
    leverage: int = Field(default=2, ge=1, le=2)

    trading_enabled: bool = False
    demo_order_acknowledged: bool = False

    risk_per_trade: float = Field(default=0.0025, gt=0, le=0.01)
    max_total_risk: float = Field(default=0.005, gt=0, le=0.02)
    max_daily_loss: float = Field(default=0.015, gt=0, le=0.05)
    max_weekly_loss: float = Field(default=0.03, gt=0, le=0.10)
    max_drawdown: float = Field(default=0.08, gt=0, le=0.20)
    max_open_positions: int = Field(default=2, ge=1, le=3)
    max_symbol_notional_equity: float = Field(default=0.20, gt=0, le=0.5)
    max_total_notional_equity: float = Field(default=0.40, gt=0, le=1.0)
    max_spread_bps: float = Field(default=8, gt=0, le=50)
    max_stop_distance_pct: float = Field(default=0.025, gt=0, le=0.05)

    database_path: str = "./data/apextrader.sqlite3"
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_allowed_user_ids: str = ""

    @model_validator(mode="after")
    def enforce_demo_only(self) -> "Settings":
        # Endpoint allow-list is deliberate: no environment variable can redirect orders to Live.
        if self.binance_rest_url.rstrip("/") != DEMO_REST_URL:
            raise ValueError(f"Only Binance Demo REST endpoint is allowed: {DEMO_REST_URL}")
        if self.binance_ws_url.rstrip("/") != DEMO_WS_URL:
            raise ValueError(f"Only Binance Demo WebSocket endpoint is allowed: {DEMO_WS_URL}")
        requested = {item.strip().upper() for item in self.symbols.split(",") if item.strip()}
        if not requested or not requested.issubset(ALLOWED_SYMBOLS):
            raise ValueError(f"symbols must be selected from {sorted(ALLOWED_SYMBOLS)}")
        if self.trading_enabled and not self.demo_order_acknowledged:
            raise ValueError("Set DEMO_ORDER_ACKNOWLEDGED=true to acknowledge Demo order execution")
        if self.trading_enabled and (not self.binance_api_key.get_secret_value() or not self.binance_api_secret.get_secret_value()):
            raise ValueError("Demo API key and secret are required when trading is enabled")
        return self

    @property
    def symbol_list(self) -> list[str]:
        return [item.strip().upper() for item in self.symbols.split(",") if item.strip()]

    @property
    def orders_allowed(self) -> bool:
        return self.app_env == "demo" and self.trading_enabled and self.demo_order_acknowledged

    @property
    def telegram_user_ids(self) -> set[int]:
        result: set[int] = set()
        for item in self.telegram_allowed_user_ids.split(","):
            if item.strip().isdigit():
                result.add(int(item.strip()))
        return result


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
