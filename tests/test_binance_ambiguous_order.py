from decimal import Decimal

import httpx
import pytest

from app.binance import BinanceAPIError, BinanceFuturesClient, OrderOutcomeUnknown
from app.config import Settings


def settings():
    return Settings(
        _env_file=None,
        trading_enabled=True,
        demo_order_acknowledged=True,
        binance_api_key="demo-key",
        binance_api_secret="demo-secret",
    )


@pytest.mark.asyncio
async def test_remote_protocol_error_is_unknown_and_not_retried():
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        raise httpx.RemoteProtocolError("connection dropped after request")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings(), http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-protocol")
        assert calls == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_invalid_json_after_order_mutation_is_unknown():
    async def handler(_request):
        return httpx.Response(200, content=b"{malformed")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings(), http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-json")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_http_503_unknown_order_outcome_is_not_treated_as_rejection():
    async def handler(_request):
        return httpx.Response(
            503,
            json={"code": -1006, "msg": "Unknown error, please check your request or try again later."},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings(), http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-unknown")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_http_503_service_unavailable_is_a_definite_failure():
    async def handler(_request):
        return httpx.Response(503, json={"code": -1008, "msg": "Service Unavailable."})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings(), http=http)
    try:
        with pytest.raises(BinanceAPIError) as caught:
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-failed")
        assert not isinstance(caught.value, OrderOutcomeUnknown)
    finally:
        await client.close()



@pytest.mark.asyncio
async def test_http_503_plain_text_service_unavailable_is_ambiguous():
    async def handler(_request):
        return httpx.Response(503, text="503 Service Unavailable")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings(), http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-503-text")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_http_500_internal_error_is_treated_as_ambiguous_order_outcome():
    async def handler(_request):
        return httpx.Response(500, json={"code": -1000, "msg": "Internal server error."})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings(), http=http)
    try:
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("0.01"), "apx-500")
    finally:
        await client.close()


@pytest.mark.parametrize("payload", [[], None, {}, {"status": "FILLED", "orderId": 1, "clientOrderId": "other"}])
async def test_invalid_order_ack_requires_lookup_without_retry(payload):
    calls = []

    async def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BinanceFuturesClient(settings(), http=http)
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("1"), "apx-test")
    assert calls == ["POST"]


async def test_decoding_failure_depends_on_request_kind():
    async def handler(request):
        raise httpx.DecodingError("bad encoding")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = BinanceFuturesClient(settings(), http=http)
        with pytest.raises(OrderOutcomeUnknown):
            await client.place_market_order("BTCUSDT", "BUY", Decimal("1"), "apx-test")
        with pytest.raises(BinanceAPIError) as exc:
            await client.positions()
        assert not isinstance(exc.value, OrderOutcomeUnknown)
