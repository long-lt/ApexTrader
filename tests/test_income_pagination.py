from urllib.parse import parse_qs

import httpx
import pytest

from app.binance import BinanceFuturesClient
from app.config import Settings


@pytest.mark.asyncio
async def test_income_history_paginates_past_first_thousand_rows():
    calls = []

    async def handler(request):
        start = int(parse_qs(request.url.query)["startTime"][0])
        calls.append(start)
        if len(calls) == 1:
            rows = [
                {"tranId": i, "time": 100 + i, "symbol": "BTCUSDT",
                 "incomeType": "REALIZED_PNL", "income": "1"}
                for i in range(1000)
            ]
        else:
            rows = [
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
    assert calls == [100, 1100]
