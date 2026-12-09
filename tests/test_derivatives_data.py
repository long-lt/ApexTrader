from decimal import Decimal

import httpx
import pytest

from app.binance import BinanceFuturesClient
from app.config import Settings
from app.market.derivatives import build_derivatives_snapshot
from app.storage import Store


def test_build_derivatives_snapshot_calculates_basis_and_open_interest_change():
    snapshot = build_derivatives_snapshot(
        "BTCUSDT",
        {
            "symbol": "BTCUSDT",
            "markPrice": "101",
            "indexPrice": "100",
            "lastFundingRate": "0.0001",
            "nextFundingTime": 1800000000000,
            "time": 3000,
        },
        {"symbol": "BTCUSDT", "openInterest": "10", "time": 3000},
        [
            {"timestamp": 500, "sumOpenInterest": "Infinity", "sumOpenInterestValue": "800"},
            {"timestamp": 1000, "sumOpenInterest": "8", "sumOpenInterestValue": "800"},
            {"timestamp": 2000, "sumOpenInterest": "10", "sumOpenInterestValue": "1000"},
        ],
        observed_at_ms=3000,
    )
    assert Decimal(snapshot["basis_pct"]) == Decimal("1")
    assert Decimal(snapshot["last_funding_rate"]) == Decimal("0.0001")
    assert Decimal(snapshot["open_interest_notional_usdt"]) == Decimal("1010")
    assert Decimal(snapshot["open_interest_change_pct"]) == Decimal("25")
    assert snapshot["open_interest_history_available"] is True
    assert len(snapshot["open_interest_history"]) == 2


def test_build_derivatives_snapshot_allows_missing_open_interest_but_rejects_stale_mark():
    fresh = {
        "symbol": "BTCUSDT", "markPrice": "101", "indexPrice": "100",
        "lastFundingRate": "0.0001", "nextFundingTime": 0, "time": 3000,
    }
    snapshot = build_derivatives_snapshot(
        "BTCUSDT", fresh, None, [], observed_at_ms=3000
    )
    missing = build_derivatives_snapshot(
        "BTCUSDT", dict(fresh, lastFundingRate="NaN", nextFundingTime=None),
        {"openInterest": "10", "time": 1}, observed_at_ms=3000, max_mark_age_ms=1000,
    )
    assert missing["last_funding_rate"] is None and missing["next_funding_time_ms"] is None
    assert missing["open_interest"] is None
    assert snapshot["open_interest"] is None
    assert snapshot["open_interest_notional_usdt"] is None
    stale = dict(fresh, time=1)
    with pytest.raises(ValueError, match="stale"):
        build_derivatives_snapshot("BTCUSDT", stale, None, [], observed_at_ms=200000)


def test_build_derivatives_snapshot_ignores_optional_open_interest_symbol_mismatch():
    snapshot = build_derivatives_snapshot(
        "BTCUSDT",
        {
            "symbol": "BTCUSDT", "markPrice": "100", "indexPrice": "100",
            "lastFundingRate": "0", "nextFundingTime": 0, "time": 1000,
        },
        {"symbol": "ETHUSDT", "openInterest": "1"},
        [],
        observed_at_ms=1000,
    )
    assert snapshot["open_interest"] is None
    assert snapshot["open_interest_error"] == "symbol_mismatch_or_invalid_response"


def test_build_derivatives_snapshot_treats_non_finite_optional_oi_as_unavailable():
    snapshot = build_derivatives_snapshot(
        "BTCUSDT",
        {
            "symbol": "BTCUSDT", "markPrice": "100", "indexPrice": "100",
            "lastFundingRate": "0", "nextFundingTime": 0, "time": 1000,
        },
        {"symbol": "BTCUSDT", "openInterest": "Infinity"},
        [], observed_at_ms=1000,
    )
    assert snapshot["open_interest"] is None
    assert snapshot["open_interest_available"] is False
    assert snapshot["open_interest_error"] == "missing_or_invalid_open_interest"


def test_build_derivatives_snapshot_rejects_symbol_mismatch_and_invalid_prices():
    with pytest.raises(ValueError, match="symbol does not match"):
        build_derivatives_snapshot(
            "BTCUSDT",
            {"symbol": "ETHUSDT", "markPrice": "100", "indexPrice": "100", "lastFundingRate": "0", "nextFundingTime": 0},
            {"symbol": "BTCUSDT", "openInterest": "1"},
            [],
            observed_at_ms=1,
        )

    with pytest.raises(ValueError, match="non-positive"):
        build_derivatives_snapshot(
            "BTCUSDT",
            {"symbol": "BTCUSDT", "markPrice": "100", "indexPrice": "0", "lastFundingRate": "0", "nextFundingTime": 0},
            {"symbol": "BTCUSDT", "openInterest": "1"},
            [],
            observed_at_ms=1,
        )


def test_derivatives_snapshot_persists_and_updates_by_symbol(tmp_path):
    store = Store(str(tmp_path / "bot.sqlite3"))
    store.save_derivatives_snapshot({"symbol": "BTCUSDT", "observed_at_ms": 1, "mark_price": "100"})
    store.save_derivatives_snapshot({"symbol": "BTCUSDT", "observed_at_ms": 2, "mark_price": "101"})
    store.save_derivatives_snapshot({"symbol": "ETHUSDT", "observed_at_ms": 2, "mark_price": "200"})

    rows = store.latest_derivatives_snapshots()
    assert [row["symbol"] for row in rows] == ["BTCUSDT", "ETHUSDT"]
    assert rows[0]["observed_at_ms"] == 2
    assert rows[0]["mark_price"] == "101"


@pytest.mark.asyncio
async def test_binance_derivatives_market_data_fetches_mark_funding_and_open_interest():
    async def handler(request):
        if request.url.path.endswith("/premiumIndex"):
            return httpx.Response(200, json={
                "symbol": "BTCUSDT", "markPrice": "101", "indexPrice": "100",
                "lastFundingRate": "0.0001", "nextFundingTime": 1800000000000, "time": 3000,
            })
        if request.url.path.endswith("/openInterest") and "/futures/data/" not in request.url.path:
            return httpx.Response(200, json={"symbol": "BTCUSDT", "openInterest": "10", "time": 3000})
        if request.url.path.endswith("/openInterestHist"):
            return httpx.Response(200, json=[
                {"symbol": "BTCUSDT", "timestamp": 1000, "sumOpenInterest": "9", "sumOpenInterestValue": "909"}
            ])
        return httpx.Response(404, json={"code": -1, "msg": "Unexpected path"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(Settings(_env_file=None), http=http)
    try:
        data = await client.derivatives_market_data("BTCUSDT")
    finally:
        await client.close()

    assert data["premium_index"]["markPrice"] == "101"
    assert data["open_interest"]["openInterest"] == "10"
    assert data["open_interest_history"][0]["sumOpenInterest"] == "9"


@pytest.mark.asyncio
async def test_funding_history_paginates_without_dropping_records():
    calls = []

    async def handler(request):
        start = int(request.url.params["startTime"])
        calls.append(start)
        if len(calls) == 1:
            rows = [
                {"symbol": "BTCUSDT", "fundingTime": 100 + i, "fundingRate": "0.0001"}
                for i in range(1000)
            ]
        else:
            rows = [
                {"symbol": "BTCUSDT", "fundingTime": 1099, "fundingRate": "0.0001"},
                {"symbol": "BTCUSDT", "fundingTime": 1100, "fundingRate": "-0.0001"},
            ]
        return httpx.Response(200, json=rows)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BinanceFuturesClient(Settings(_env_file=None), http=http)
    try:
        rows = await client.funding_history("BTCUSDT", 100)
    finally:
        await client.close()

    assert len(rows) == 1001
    assert sum(1 for row in rows if row["fundingTime"] == 1099) == 1
    assert calls == [100, 1099]
    assert rows[-1]["fundingRate"] == "-0.0001"
