from urllib.parse import parse_qs

import httpx
import pytest

from app.binance import BinanceAPIError, BinanceFuturesClient
from app.config import Settings


@pytest.mark.asyncio
async def test_income_history_paginates_past_first_thousand_rows():
    calls = []

    async def handler(request):
        start = int(request.url.params["startTime"])
        calls.append(start)
        if len(calls) == 1:
            rows = [
                {"tranId": i, "time": 100 + i, "symbol": "BTCUSDT",
                 "incomeType": "REALIZED_PNL", "income": "1"}
                for i in range(1000)
            ]
        else:
            rows = [
                {"tranId": 999, "time": 1099, "symbol": "BTCUSDT",
                 "incomeType": "REALIZED_PNL", "income": "1"},
                {"tranId": 1000, "time": 1100, "symbol": "BTCUSDT",
                 "incomeType": "FUNDING_FEE", "income": "-0.1"}
            ]
        return httpx.Response(200, json=rows)

    settings = Settings(
        _env_file=None, binance_api_key="demo-key", binance_api_secret="demo-secret"
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings, http=http)
    try:
        rows = await client.income_history(100)
    finally:
        await client.close()

    assert len(rows) == 1001
    assert sum(1 for row in rows if row["tranId"] == 999) == 1
    assert calls == [100, 1099]


@pytest.mark.asyncio
async def test_income_history_refuses_repeated_full_page_without_progress():
    calls = 0
    first_page = [
        {"tranId": i, "time": 100 + i, "symbol": "BTCUSDT",
         "incomeType": "REALIZED_PNL", "income": "1"}
        for i in range(1000)
    ]

    async def handler(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=first_page)

    settings = Settings(
        _env_file=None, binance_api_key="demo-key", binance_api_secret="demo-secret"
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(settings, http=http)
    try:
        with pytest.raises(BinanceAPIError, match="cannot advance"):
            await client.income_history(100)
    finally:
        await client.close()

    assert calls == 2
