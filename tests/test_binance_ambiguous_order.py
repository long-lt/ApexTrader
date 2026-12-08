from decimal import Decimal

import httpx
import pytest

from app.binance import BinanceAPIError, BinanceFuturesClient, OrderOutcomeUnknown
from app.config import Settings


@pytest.mark.asyncio
async def test_http_503_unknown_order_outcome_is_not_treated_as_rejection():
    async def handler(_request):
        return httpx.Response(
            503,
            json={"code": -1006, "msg": "Unknown error, please check your request or try again later."},
        )

    settings = Settings(
        _env_file=None, binance_api_key="demo-key", binance_api_secret="demo-secret"
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings, http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-unknown")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_http_503_service_unavailable_is_a_definite_failure():
    async def handler(_request):
        return httpx.Response(503, json={"code": -1008, "msg": "Service Unavailable."})

    settings = Settings(
        _env_file=None, binance_api_key="demo-key", binance_api_secret="demo-secret"
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings, http=http)
    try:
        with pytest.raises(BinanceAPIError) as caught:
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-failed")
        assert not isinstance(caught.value, OrderOutcomeUnknown)
    finally:
        await client.close()
