from __future__ import annotations

from decimal import Decimal
from typing import Any


ZERO = Decimal("0")


def build_derivatives_snapshot(
    symbol: str,
    premium_index: dict[str, Any],
    open_interest: dict[str, Any],
    open_interest_history: list[dict[str, Any]] | None = None,
    *,
    observed_at_ms: int,
) -> dict[str, Any]:
    """Normalize public Binance USD-M market data; metrics never alter strategy signals."""
    if str(premium_index.get("symbol", symbol)) != symbol:
        raise ValueError("Premium-index symbol does not match requested symbol")
    if str(open_interest.get("symbol", symbol)) != symbol:
        raise ValueError("Open-interest symbol does not match requested symbol")

    mark = Decimal(str(premium_index["markPrice"]))
    index = Decimal(str(premium_index["indexPrice"]))
    interest = Decimal(str(open_interest["openInterest"]))
    funding_rate = Decimal(str(premium_index["lastFundingRate"]))
    if mark <= ZERO or index <= ZERO or interest < ZERO:
        raise ValueError("Binance returned non-positive mark/index or negative open interest")

    basis_pct = (mark - index) / index * Decimal("100")
    history_rows = sorted(
        open_interest_history or [],
        key=lambda row: int(row.get("timestamp", 0)),
    )
    normalized_history = [
        {
            "timestamp_ms": int(row["timestamp"]),
            "open_interest": str(Decimal(str(row["sumOpenInterest"]))),
            "notional_usdt": str(Decimal(str(row.get("sumOpenInterestValue", "0")))),
        }
        for row in history_rows
    ]
    oi_change_pct: Decimal | None = None
    if len(history_rows) >= 2:
        first = Decimal(str(history_rows[0]["sumOpenInterest"]))
        last = Decimal(str(history_rows[-1]["sumOpenInterest"]))
        if first > ZERO:
            oi_change_pct = (last - first) / first * Decimal("100")

    open_interest_value = Decimal(str(open_interest.get("openInterestValue", "0")))
    if open_interest_value <= ZERO:
        open_interest_value = interest * mark

    return {
        "symbol": symbol,
        "observed_at_ms": int(observed_at_ms),
        "mark_price": str(mark),
        "index_price": str(index),
        "basis_pct": str(basis_pct),
        "last_funding_rate": str(funding_rate),
        "next_funding_time_ms": int(premium_index.get("nextFundingTime", 0)),
        "open_interest": str(interest),
        "open_interest_notional_usdt": str(open_interest_value),
        "open_interest_change_pct": str(oi_change_pct) if oi_change_pct is not None else None,
        "open_interest_history": normalized_history,
        "open_interest_history_available": bool(normalized_history),
        "data_source": "Binance USD-M public market data",
    }
