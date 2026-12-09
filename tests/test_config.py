import pytest
from pydantic import ValidationError

_ENV_KEYS = (
    "APP_ENV", "BINANCE_REST_URL", "BINANCE_WS_URL", "BINANCE_API_KEY",
    "BINANCE_API_SECRET", "SYMBOLS", "POLL_SECONDS", "LEVERAGE",
    "TRADING_ENABLED", "DEMO_ORDER_ACKNOWLEDGED", "RISK_PER_TRADE",
    "MAX_TOTAL_RISK", "MAX_DAILY_LOSS", "MAX_WEEKLY_LOSS", "MAX_DRAWDOWN",
    "MAX_OPEN_POSITIONS", "MAX_SYMBOL_NOTIONAL_EQUITY",
    "MAX_TOTAL_NOTIONAL_EQUITY", "MAX_SPREAD_BPS", "MAX_STOP_DISTANCE_PCT",
    "DATABASE_PATH", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_IDS",
)


@pytest.fixture(autouse=True)
def clear_settings_environment(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

from app.config import DEMO_REST_URL, DEMO_WS_URL, Settings


def test_defaults_are_demo_only_and_trading_disabled():
    settings = Settings(_env_file=None)
    assert settings.binance_rest_url == DEMO_REST_URL
    assert settings.binance_ws_url == DEMO_WS_URL
    assert settings.orders_allowed is False


def test_live_endpoint_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, binance_rest_url="https://fapi.binance.com")


def test_trading_requires_explicit_ack_and_credentials():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trading_enabled=True)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trading_enabled=True, demo_order_acknowledged=True)


def test_symbol_allowlist():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, symbols="BTCUSDT,DOGEUSDT")
