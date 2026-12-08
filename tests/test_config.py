import pytest
from pydantic import ValidationError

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
