import hashlib
import hmac
from urllib.parse import parse_qs, urlparse, urlencode

import httpx
import pytest

from app.binance import BinanceFuturesClient, OrderOutcomeUnknown
from app.config import Settings


@pytest.mark.asyncio
async def test_signed_request_uses_hmac_and_api_key_header():
    seen = {}

    async def handler(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("X-MBX-APIKEY")
        return httpx.Response(200, json={"ok": True})

    settings = Settings(_env_file=None, binance_api_key="demo-key", binance_api_secret="demo-secret")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings, http=http)
    try:
        result = await client.request("GET", "/fapi/v3/account", signed=True)
    finally:
        await client.close()
    parsed = parse_qs(urlparse(seen["url"]).query)
    unsigned = [(key, value[0]) for key, value in parsed.items() if key != "signature"]
    expected = hmac.new(b"demo-secret", urlencode(unsigned).encode(), hashlib.sha256).hexdigest()
    assert result == {"ok": True}
    assert seen["key"] == "demo-key"
    assert parsed["signature"][0] == expected


@pytest.mark.asyncio
async def test_order_timeout_is_not_retried_or_reported_as_rejected():
    async def handler(_request):
        raise httpx.ReadTimeout("network timeout")

    settings = Settings(_env_file=None, binance_api_key="demo-key", binance_api_secret="demo-secret")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings, http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.request("POST", "/fapi/v1/order", {"symbol": "BTCUSDT"}, signed=True)
    finally:
        await client.close()
